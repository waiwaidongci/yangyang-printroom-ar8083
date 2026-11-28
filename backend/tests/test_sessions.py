"""巡检试用：划场、接通、等权放行与领用并发的领域用例。"""

from datetime import date

from src.domain.fixtures import demo_rows
from src.domain.inputs import normalize_rows, readings_by_day
from src.domain.sessions import (
    Claim,
    Interval,
    assess,
    bridge_sessions,
    build_morning_checks,
    claim_value,
    merge_overlapping,
    parse_sessions,
)
from src.domain.trial import trial_model


def ordinal(text):
    return date.fromisoformat(text).toordinal()


def ledger():
    return readings_by_day(normalize_rows(demo_rows()))


def test_overlapping_sessions_merge_and_touching_stay_apart():
    merged = merge_overlapping([
        Interval(ordinal("2026-11-01"), ordinal("2026-11-05")),
        Interval(ordinal("2026-11-04"), ordinal("2026-11-08")),
        Interval(ordinal("2026-11-09"), ordinal("2026-11-10")),
    ])
    assert [(date.fromordinal(i.start).isoformat(), date.fromordinal(i.end).isoformat()) for i in merged] == [
        ("2026-11-01", "2026-11-08"),
        ("2026-11-09", "2026-11-10"),
    ]


def test_each_session_fits_before_opening_and_scores_whole_session():
    readings = ledger()
    sessions = parse_sessions([
        {"start": "2026-11-10", "end": "2026-11-10"},
        {"start": "2026-11-20", "end": "2026-11-20"},
    ])
    assessment = assess(readings, sessions, set(), 2)
    assert [result.scored_days for result in assessment.sessions] == [1, 1]
    assert all(result.training_pairs > 12 for result in assessment.sessions)
    assert assessment.overall == sum(result.mae for result in assessment.sessions) / 2
    assert assessment.eligible and not assessment.exceeded


def test_session_gap_blocks_scoring_until_late_record_bridges():
    readings = ledger()
    sessions = parse_sessions([
        {"start": "2026-11-05", "end": "2026-11-09"},
        {"start": "2026-11-14", "end": "2026-11-18"},
    ])
    before = assess(readings, sessions, set(), 2)
    assert before.sessions[1].mae is None
    assert not before.complete and not before.eligible
    assert before.exceeded is False

    filled = dict(readings)
    filled[ordinal("2026-11-12")] = 72.0
    after = assess(filled, sessions, {ordinal("2026-11-12")}, 2)
    assert len(after.sessions) == 1
    assert after.sessions[0].start == ordinal("2026-11-05")
    assert after.sessions[0].end == ordinal("2026-11-18")
    assert after.sessions[0].scored_days == 14


def test_partial_gap_does_not_bridge():
    readings = ledger()
    sessions = parse_sessions([
        {"start": "2026-11-05", "end": "2026-11-09"},
        {"start": "2026-11-14", "end": "2026-11-18"},
    ])
    late = {ordinal("2026-11-11")}
    _, bridges = bridge_sessions(sessions, readings, late)
    assert bridges == []


def test_exceeded_sessions_switch_unclaimed_checks_to_previous_actual():
    readings = ledger()
    sessions = parse_sessions([
        {"start": "2026-11-05", "end": "2026-11-09"},
        {"start": "2026-11-14", "end": "2026-11-18"},
    ])
    filled = dict(readings)
    filled[ordinal("2026-11-12")] = 72.0
    assessment = assess(filled, sessions, {ordinal("2026-11-12")}, 2)
    assert assessment.exceeded and not assessment.eligible

    checks = build_morning_checks(filled, _model(filled), max(filled), 2, 5, 65,
                                  assessment.exceeded, {})
    assert all(check.source == "前一日实测沿用" for check in checks)
    assert all(check.displayed == filled[max(filled)] for check in checks)


def _model(readings):
    return trial_model(readings, 2)


def test_claimed_value_survives_recompute_and_new_claims_use_fallback():
    readings = ledger()
    sessions = parse_sessions([
        {"start": "2026-11-05", "end": "2026-11-09"},
        {"start": "2026-11-14", "end": "2026-11-18"},
    ])
    model = _model(readings)
    last = max(readings)
    target = last + 2
    predicted = next(c for c in build_morning_checks(readings, model, last, 2, 5, 65, False, {})
                     if c.day == target)
    frozen = Claim(predicted.prediction.humidity, predicted.action, "analyst@demo.local", "2026-11-28T00:00:00+00:00")

    filled = dict(readings)
    filled[ordinal("2026-11-12")] = 72.0
    checks = build_morning_checks(filled, _model(filled), max(filled), 2, 5, 65, True, {target: frozen})
    claimed = next(c for c in checks if c.day == target)
    assert claimed.displayed == frozen.humidity
    assert claimed.source == "已领原值"
    for check in checks:
        if check.day != target and check.fallback is not None:
            assert check.displayed == check.fallback


def test_claim_value_prefers_frozen_claim():
    readings = ledger()
    last = max(readings)
    check = next(c for c in build_morning_checks(readings, _model(readings), last, 2, 5, 65, True, {})
                 if c.day == last + 1)
    frozen = Claim(88.0, "优先晨检", "u", "t")
    assert claim_value(check, exceeded=True) == check.fallback
    from dataclasses import replace
    assert claim_value(replace(check, claim=frozen), exceeded=True) == 88.0
