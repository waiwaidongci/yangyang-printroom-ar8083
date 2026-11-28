"""开门巡检划场：合并重叠场次、接通晚到记录并逐场递推评分。"""

import re
from dataclasses import dataclass
from datetime import date
from math import isfinite
from statistics import mean

from .evaluation import ForecastDay, forecast_future
from .model import (
    DifferenceAR,
    Prediction,
    fit_difference_ar,
    minimum_pairs,
    predict_level,
    training_pairs,
    trailing_differences,
)
from .spec import SPEC


MAE_LIMIT = 2.0
ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
TRIAL_SETTINGS = ("lag_order", "forecast_days", "wet_threshold")


@dataclass(frozen=True)
class Interval:
    """闭区间的巡检场次，日期用公历序数表示。"""

    start: int
    end: int

    @property
    def days(self) -> int:
        return self.end - self.start + 1


@dataclass(frozen=True)
class Bridge:
    """晚到记录填满缺口后接通的两场。"""

    left: Interval
    right: Interval


@dataclass(frozen=True)
class SessionDay:
    day: int
    position: int
    actual: float | None
    prediction: Prediction | None
    status: str
    error: float | None


@dataclass(frozen=True)
class SessionResult:
    start: int
    end: int
    training_pairs: int
    scored_days: int
    mae: float | None
    status: str
    daily: tuple[SessionDay, ...]


@dataclass(frozen=True)
class Assessment:
    sessions: tuple[SessionResult, ...]
    bridges: tuple[Bridge, ...]
    overall: float | None

    @property
    def complete(self) -> bool:
        return bool(self.sessions) and all(result.mae is not None for result in self.sessions)

    @property
    def eligible(self) -> bool:
        # 各场等权且每场都必须有场内误差，才有依据判断平均误差不超过阈值。
        return self.complete and self.overall is not None and self.overall <= MAE_LIMIT + 1e-9

    @property
    def exceeded(self) -> bool:
        return self.complete and self.overall is not None and self.overall > MAE_LIMIT + 1e-9


@dataclass(frozen=True)
class Claim:
    humidity: float
    action: str
    by: str
    at: str


@dataclass(frozen=True)
class MorningCheck:
    day: int
    horizon: int | None
    anchor: float | None
    prediction: Prediction | None
    displayed: float | None
    source: str
    action: str
    claim: Claim | None
    fallback: float | None
    fallback_day: int | None
    actual: float | None = None


def parse_day(text: str) -> int:
    if not isinstance(text, str) or not ISO_DAY.fullmatch(text.strip()):
        raise ValueError("巡检场次的起止日须为有效的 YYYY-MM-DD。")
    try:
        return date.fromisoformat(text.strip()).toordinal()
    except ValueError:
        raise ValueError("巡检场次的起止日须为有效的 YYYY-MM-DD。") from None


def merge_overlapping(intervals) -> list[Interval]:
    """按起止日划场，只把日期真正重叠的场次并成一场。"""
    merged: list[Interval] = []
    for interval in sorted(intervals, key=lambda item: (item.start, item.end)):
        if merged and interval.start <= merged[-1].end:
            previous = merged[-1]
            merged[-1] = Interval(previous.start, max(previous.end, interval.end))
        else:
            merged.append(interval)
    return merged


def parse_sessions(items) -> list[Interval]:
    """校验并按起止日划场；日期重叠的场次并成一场。"""
    if not isinstance(items, list) or not items:
        raise ValueError("至少需要一场开门巡检。")
    if len(items) > 60:
        raise ValueError("一次试用最多登记 60 场开门巡检。")

    intervals = []
    for position, item in enumerate(items, start=1):
        prefix = f"第 {position} 场巡检"
        if not isinstance(item, dict) or set(item) != {"start", "end"}:
            raise ValueError(f"{prefix}须且仅须包含起日和止日。")
        start = parse_day(item["start"])
        end = parse_day(item["end"])
        if end < start:
            raise ValueError(f"{prefix}止日不得早于起日。")
        intervals.append(Interval(start, end))
    return merge_overlapping(intervals)


def bridge_sessions(
    sessions: list[Interval], readings: dict[int, float], late_days: set[int],
) -> tuple[list[Interval], list[Bridge]]:
    """缺口被晚到记录逐日填满时接通两场，从合并场的起点重算。

    场次之间没有缺口、缺口尚未填满或缺口内没有晚到记录时，两场保持分开。
    """
    merged: list[Interval] = []
    bridges: list[Bridge] = []
    for interval in sessions:
        if merged:
            previous = merged[-1]
            gap = range(previous.end + 1, interval.start)
            if (previous.end + 1 < interval.start
                    and all(day in readings for day in gap)
                    and any(day in late_days for day in gap)):
                merged[-1] = Interval(previous.start, interval.end)
                bridges.append(Bridge(previous, interval))
                continue
        merged.append(interval)
    return merged, bridges


def normalize_trial_settings(settings: dict) -> dict[str, int]:
    allowed = {item["key"]: item for item in SPEC["settings"] if item["key"] in TRIAL_SETTINGS}
    unknown = settings.keys() - allowed.keys()
    if unknown:
        raise ValueError(f"未知试用参数：{', '.join(sorted(map(str, unknown)))}。")
    values = {}
    for key, parameter in allowed.items():
        value = settings.get(key, parameter["default"])
        if type(value) not in (int, float) or not isfinite(value):
            raise ValueError(f"{parameter['label']}须为数值。")
        if not parameter["min"] <= value <= parameter["max"]:
            raise ValueError(f"{parameter['label']}须在 {parameter['min']} 至 {parameter['max']} 之间。")
        if (value - parameter["min"]) % parameter["step"] != 0:
            raise ValueError(f"{parameter['label']}须按步长 {parameter['step']} 设置。")
        values[key] = int(value)
    return values


def evaluate_sessions(
    readings: dict[int, float], sessions: list[Interval], order: int,
) -> list[SessionResult]:
    """每场用开场前的实测拟合一次，再递推整场并逐日计误差。"""
    minimum = minimum_pairs(order)
    results = []
    for session in sessions:
        history = {day: value for day, value in readings.items() if day < session.start}
        pairs = training_pairs(history, order)
        lags = trailing_differences(readings, session.start - 1, order)
        days = range(session.start, session.end + 1)

        if lags is None or len(pairs) < minimum:
            reason = "开场前滞后链中断" if lags is None else "开场前训练样本不足"
            daily = tuple(
                SessionDay(day, position, readings.get(day), None, reason, None)
                for position, day in enumerate(days, start=1)
            )
            results.append(SessionResult(session.start, session.end, len(pairs), 0, None,
                                         reason, daily))
            continue

        model = fit_difference_ar(pairs, order)
        anchor = readings[session.start - 1]
        daily = []
        errors = []
        for position, day in enumerate(days, start=1):
            prediction = predict_level(model, anchor, lags)
            actual = readings.get(day)
            error = abs(prediction.humidity - actual) if actual is not None else None
            if error is not None:
                errors.append(error)
            daily.append(SessionDay(day, position, actual, prediction,
                                    "已评分" if error is not None else "场内无实测", error))
            anchor = prediction.humidity
            lags = (prediction.applied_change, *lags[:-1])

        results.append(SessionResult(
            session.start, session.end, len(pairs), len(errors),
            mean(errors) if errors else None,
            "已评分" if errors else "场内无实测", tuple(daily),
        ))
    return results


def assess(
    readings: dict[int, float], sessions: list[Interval], late_days: set[int], order: int,
) -> Assessment:
    bridged, bridges = bridge_sessions(sessions, readings, late_days)
    results = evaluate_sessions(readings, bridged, order)
    scored = [result.mae for result in results if result.mae is not None]
    overall = mean(scored) if scored else None
    return Assessment(tuple(results), tuple(bridges), overall)


def last_actual_before(readings: dict[int, float], day: int) -> tuple[int, float] | None:
    earlier = [candidate for candidate in readings if candidate < day]
    if not earlier:
        return None
    recent = max(earlier)
    return recent, readings[recent]


def check_action(displayed: float | None, boundary: str | None, threshold: int) -> str:
    if displayed is None:
        return "先核对近期台账或补齐连续晨检"
    if boundary is not None and boundary != "未触发":
        return "优先实测，核查预测越界原因"
    return "优先晨检" if displayed >= threshold else "常规晨检"


def build_morning_checks(
    readings: dict[int, float],
    model: DifferenceAR | None,
    last: int,
    order: int,
    horizon: int,
    threshold: int,
    exceeded: bool,
    claims: dict[int, Claim],
) -> list[MorningCheck]:
    """生成晨检清单；重算超标后未领预报用前一日实测，已领的照原值交班。"""
    if model is None:
        forecasts = [ForecastDay(last + step, None, None) for step in range(1, horizon + 1)]
    else:
        forecasts = forecast_future(readings, model, last, order, horizon)

    checks = []
    for position, result in enumerate(forecasts, start=1):
        claim = claims.get(result.day)
        prediction = result.prediction
        fallback = last_actual_before(readings, result.day)
        fallback_day, fallback_value = fallback if fallback is not None else (None, None)
        if claim is not None:
            displayed, source, action = claim.humidity, "已领原值", claim.action
        elif exceeded:
            displayed, source = fallback_value, "前一日实测沿用"
            action = check_action(displayed, None, threshold)
        elif prediction is not None:
            displayed, source = prediction.humidity, "模型预报"
            action = check_action(displayed, prediction.boundary, threshold)
        else:
            displayed, source = None, "待补连续台账"
            action = check_action(None, None, threshold)
        checks.append(MorningCheck(result.day, position, result.anchor, prediction,
                                   displayed, source, action, claim,
                                   fallback_value, fallback_day, readings.get(result.day)))

    listed = {check.day for check in checks}
    for day, claim in claims.items():
        if day not in listed:
            checks.append(MorningCheck(day, None, None, None, claim.humidity, "已领原值",
                                       claim.action, claim, None, None, readings.get(day)))
    checks.sort(key=lambda check: check.day)
    return checks


def claim_value(check: MorningCheck, exceeded: bool) -> float:
    """领用当前清单上的交班值；超标后未领的按前一日实测。"""
    if check.claim is not None:
        return check.claim.humidity
    if exceeded:
        if check.fallback is None:
            raise ValueError("该日没有可沿用的前一日实测，暂不能领用。")
        return check.fallback
    if check.prediction is not None:
        return check.prediction.humidity
    raise ValueError("该日预报尚未生成，暂不能领用。")
