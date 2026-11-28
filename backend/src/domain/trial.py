"""巡检试用：拼接场次评分、晨检清单与可导出的交班报表。"""

from .inputs import missing_ranges
from .model import DifferenceAR, fit_difference_ar, minimum_pairs, training_pairs
from .reporting import iso_day, measurement, report_table
from .sessions import (
    MAE_LIMIT,
    Assessment,
    Claim,
    Interval,
    MorningCheck,
    SessionResult,
    assess,
    build_morning_checks,
)


def reportable(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


def session_rows(result: SessionResult) -> dict:
    return {
        "from_date": iso_day(result.start),
        "through_date": iso_day(result.end),
        "days": result.end - result.start + 1,
        "training_pairs": result.training_pairs,
        "scored_days": result.scored_days,
        "mae": reportable(result.mae),
        "status": result.status,
    }


def session_day_rows(result: SessionResult) -> list[dict]:
    rows = []
    for item in result.daily:
        prediction = item.prediction
        rows.append({
            "date": iso_day(item.day),
            "session_from": iso_day(result.start),
            "position": item.position,
            "actual_humidity": measurement(item.actual),
            "raw_humidity": None if prediction is None else measurement(prediction.raw_humidity),
            "predicted_humidity": None if prediction is None else measurement(prediction.humidity),
            "boundary": None if prediction is None else prediction.boundary,
            "absolute_error": reportable(item.error),
            "status": item.status,
        })
    return rows


def morning_rows(checks: list[MorningCheck]) -> list[dict]:
    rows = []
    for check in checks:
        prediction = check.prediction
        claim = check.claim
        rows.append({
            "date": iso_day(check.day),
            "horizon": check.horizon,
            "anchor_humidity": measurement(check.anchor),
            "raw_humidity": None if prediction is None else measurement(prediction.raw_humidity),
            "predicted_humidity": None if prediction is None else measurement(prediction.humidity),
            "boundary": None if prediction is None else prediction.boundary,
            "displayed_humidity": measurement(check.displayed),
            "source": check.source,
            "fallback_date": None if check.fallback_day is None else iso_day(check.fallback_day),
            "claim_status": "已领" if claim is not None else "未领",
            "claimed_by": None if claim is None else claim.by,
            "claimed_at": None if claim is None else claim.at,
            "actual_humidity": measurement(check.actual),
            "action": check.action,
        })
    return rows


def bridge_rows(bridges) -> list[dict]:
    return [{
        "left_from": iso_day(bridge.left.start),
        "left_through": iso_day(bridge.left.end),
        "right_from": iso_day(bridge.right.start),
        "right_through": iso_day(bridge.right.end),
        "gap_from": iso_day(bridge.left.end + 1),
        "gap_through": iso_day(bridge.right.start - 1),
    } for bridge in bridges]


def trial_model(readings: dict[int, float], order: int) -> DifferenceAR | None:
    pairs = training_pairs(readings, order)
    if len(pairs) < minimum_pairs(order):
        return None
    return fit_difference_ar(pairs, order)


def build_trial(
    readings: dict[int, float],
    sessions: list[Interval],
    late_days: set[int],
    order: int,
    horizon: int,
    threshold: int,
    claims: dict[int, Claim],
) -> tuple[dict, Assessment, list[MorningCheck]]:
    """从当前台账、场次与领用记录重算整份巡检试用报表。"""
    assessment = assess(readings, sessions, late_days, order)
    last = max(readings)
    model = trial_model(readings, order)
    checks = build_morning_checks(
        readings, model, last, order, horizon, threshold, assessment.exceeded, claims,
    )

    scored_sessions = [result for result in assessment.sessions if result.mae is not None]
    missing = missing_ranges(readings)
    metrics = {
        "场次数": len(assessment.sessions),
        "参与评分的场次": len(scored_sessions),
        "各场等权平均 MAE（百分点）": reportable(assessment.overall),
        "复核放行阈值（百分点）": MAE_LIMIT,
        "是否达到放行标准": assessment.eligible,
        "接通的场次数": len(assessment.bridges),
        "晨检清单天数": len([check for check in checks if check.horizon is not None]),
        "已领预报数": sum(1 for check in checks if check.claim is not None),
        "台账缺测天数": sum(gap.days for gap in missing),
    }

    summary = (
        f"开门巡检共 {len(assessment.sessions)} 场，其中 {len(scored_sessions)} 场参与评分；"
        f"各场等权平均绝对误差为 "
        f"{'留空' if assessment.overall is None else f'{assessment.overall:.3f}'} 个百分点，"
        f"复核放行阈值 {MAE_LIMIT:.0f} 个百分点，"
        f"当前{'达到' if assessment.eligible else '未达到'}放行标准。"
    )
    if assessment.bridges:
        summary += f"晚到记录接通 {len(assessment.bridges)} 处场次缺口，已从合并场起点重算。"
    if assessment.exceeded:
        summary += "重算后平均误差超标：晨检清单上未领预报改用前一日实测，已领预报照原值交班。"
    elif not assessment.complete:
        summary += "存在未评分场次，各场等权平均尚不成立，补齐开场前连续实测后再复核。"

    warnings = []
    unscored = [result for result in assessment.sessions if result.mae is None]
    if unscored:
        warnings.append(
            f"有 {len(unscored)} 场因开场前滞后链中断或训练样本不足而未能评分，"
            "每场都必须有场内误差才能判断放行。"
        )
    if assessment.exceeded:
        warnings.append(
            f"各场等权平均 MAE 为 {assessment.overall:.3f} 个百分点，超过 {MAE_LIMIT:.0f} 个百分点，暂不能复核放行。"
        )
    if not assessment.eligible and assessment.overall is None:
        warnings.append("没有可评分场次，无法达到放行标准，请补齐开场前连续实测。")
    if any(check.source == "待补连续台账" for check in checks):
        warnings.append("末段缺少连续实测，部分未来晨检日暂不能生成模型预报。")

    tables = [
        report_table("inspection_sessions", "开门巡检场次评分", {
            "from_date": "场次起日", "through_date": "场次止日", "days": "日历天数",
            "training_pairs": "开场前训练样本", "scored_days": "场内评分天数",
            "mae": "场平均绝对误差（百分点）", "status": "评分状态",
        }, [session_rows(result) for result in assessment.sessions]),
        report_table("inspection_days", "巡检逐日递推明细", {
            "date": "巡检日期", "session_from": "所属场次起日", "position": "场内序号",
            "actual_humidity": "巡检实测（%RH）", "raw_humidity": "还原原值（%RH）",
            "predicted_humidity": "递推预测（%RH）", "boundary": "物理边界",
            "absolute_error": "绝对误差（百分点）", "status": "评分状态",
        }, [row for result in assessment.sessions for row in session_day_rows(result)]),
        report_table("morning_checks", "未来晨检清单", {
            "date": "晨检日期", "horizon": "距末次实测（日）", "anchor_humidity": "前一日锚值（%RH）",
            "raw_humidity": "还原原值（%RH）", "predicted_humidity": "限幅预报（%RH）",
            "boundary": "物理边界", "displayed_humidity": "交班值（%RH）", "source": "交班值来源",
            "fallback_date": "沿用实测日期", "claim_status": "领用状态",
            "claimed_by": "领用人", "claimed_at": "领用时间",
            "actual_humidity": "已回填实测（%RH）", "action": "交班安排",
        }, morning_rows(checks)),
        report_table("session_bridges", "晚到记录接通的场次", {
            "left_from": "前场起日", "left_through": "前场止日",
            "right_from": "后场起日", "right_through": "后场止日",
            "gap_from": "接通缺口起日", "gap_through": "接通缺口止日",
        }, bridge_rows(assessment.bridges)),
    ]

    derived = {
        "summary": summary,
        "metrics": metrics,
        "tables": tables,
        "warnings": warnings,
        "eligible": assessment.eligible,
        "overall_mae": reportable(assessment.overall),
        "last_actual_date": iso_day(last),
        "sessions": [
            {"start": iso_day(result.start), "end": iso_day(result.end)}
            for result in assessment.sessions
        ],
        "bridges": len(assessment.bridges),
    }
    return derived, assessment, checks
