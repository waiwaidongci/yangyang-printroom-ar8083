from datetime import date
import logging

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm.exc import StaleDataError

from src.constants.workflow import Decision, Role, TrialStatus
from src.domain.inputs import normalize_late_rows, readings_by_day
from src.domain.sessions import (
    Claim,
    Interval,
    claim_value,
    normalize_trial_settings,
    parse_day,
    parse_sessions,
)
from src.domain.trial import build_trial
from src.models.trial import Trial, TrialReview
from src.services.catalog import get_dataset
from src.utils.time import utc_stamp

MAX_RETRIES = 4


def iso_day(ordinal: int) -> str:
    return date.fromordinal(ordinal).isoformat()


def day_ordinal(text: str) -> int:
    return date.fromisoformat(text).toordinal()


def review_info(record):
    return {'trial_id': record.trial_id, 'decision': record.decision,
            'note': record.note, 'created_at': record.created_at}


def trial_info(trial, review):
    return {
        'id': trial.id,
        'label': trial.label,
        'dataset_id': trial.dataset_id,
        'created_at': trial.created_at,
        'status': trial.status,
        'settings': trial.settings,
        'sessions': trial.sessions,
        'late_record_count': len(trial.late_rows),
        'claimed_dates': sorted(trial.claims),
        'decision': review.decision if review else None,
        'eligible': trial.result.get('eligible') if trial.result else None,
        'overall_mae': trial.result.get('overall_mae') if trial.result else None,
        'error': trial.error,
    }


def build_detail(trial, review):
    return {**trial_info(trial, review), 'result': trial.result,
            'review': review_info(review) if review else None}


def _sessions(trial) -> list[Interval]:
    return [Interval(day_ordinal(item['start']), day_ordinal(item['end'])) for item in trial.sessions]


def _claims(trial) -> dict[int, Claim]:
    return {
        day_ordinal(day): Claim(item['humidity'], item['action'], item['by'], item['at'])
        for day, item in trial.claims.items()
    }


def _late_days(trial) -> set[int]:
    return {day_ordinal(row['date']) for row in trial.late_rows}


def _combined_rows(trial, session) -> list[dict]:
    return [*get_dataset(session, trial.dataset_id).rows, *trial.late_rows]


def _evaluate(trial, session):
    readings = readings_by_day(_combined_rows(trial, session))
    derived, assessment, checks = build_trial(
        readings, _sessions(trial), _late_days(trial),
        trial.settings['lag_order'], trial.settings['forecast_days'], trial.settings['wet_threshold'],
        _claims(trial),
    )
    return derived, assessment, checks


def _render(trial, session) -> None:
    """用当前台账、晚到记录、场次与领用记录重算整份试用报表。"""
    derived, _, _ = _evaluate(trial, session)
    trial.result = derived
    trial.error = None


def _invalidate_review(trial, session, status=TrialStatus.PENDING) -> None:
    """结果一变，原有复核结论即失效，须按新清单重新复核。"""
    review = session.get(TrialReview, trial.id)
    if review is not None:
        session.delete(review)
    trial.status = status


def _mutate(session, trial_id, action):
    """领用与重算同时提交时，后办者按先办成的状态重试。

    试用表带版本号：提交时若版本已被并发请求改动，本次事务回滚后重读最新
    状态再执行一次。因此先办成的领用会被随后的重算按「已领原值」保留，先办成的
    重算会让随后的领用改取前一日实测。
    """
    for _ in range(MAX_RETRIES):
        trial = session.get(Trial, trial_id)
        if trial is None:
            raise LookupError('找不到该巡检试用')
        try:
            action(trial)
            session.commit()
            return trial
        except StaleDataError:
            session.rollback()
    raise HTTPException(409, '领用与重算并发冲突，请刷新后按最新状态重试')


def create_trial(session, payload, actor):
    dataset = get_dataset(session, payload.dataset_id)
    sessions = parse_sessions([item.model_dump() for item in payload.sessions])
    settings = normalize_trial_settings(payload.settings)
    trial = Trial(
        label=payload.label, dataset_id=dataset.id, created_by=actor.id, created_at=utc_stamp(),
        status=TrialStatus.PENDING, settings=settings,
        sessions=[{'start': iso_day(item.start), 'end': iso_day(item.end)} for item in sessions],
        late_rows=[], claims={},
    )
    try:
        _render(trial, session)
    except ValueError as error:
        trial.status = TrialStatus.FAILED
        trial.error = str(error)
        trial.result = None
    except Exception:
        logging.getLogger(__name__).exception('巡检试用计算失败')
        trial.status = TrialStatus.FAILED
        trial.error = '计算遇到内部错误，请检查台账后重试。'
        trial.result = None
    session.add(trial)
    session.commit()
    return trial_info(trial, None)


def get_trial(session, trial_id, actor):
    trial = session.get(Trial, trial_id)
    review = session.get(TrialReview, trial_id)
    if trial is None or (actor.role == Role.VIEWER
                         and (review is None or review.decision != Decision.APPROVED)):
        raise LookupError('找不到可查看的巡检试用')
    return trial, review


def list_trials(session, actor):
    statement = select(Trial, TrialReview).outerjoin(TrialReview, Trial.id == TrialReview.trial_id)
    if actor.role == Role.VIEWER:
        statement = statement.where(TrialReview.decision == Decision.APPROVED)
    statement = statement.order_by(Trial.id.desc()).limit(100)
    return [trial_info(trial, review) for trial, review in session.execute(statement)]


def add_late_records(session, trial_id, payload, actor):
    def action(trial):
        combined = _combined_rows(trial, session)
        incoming = [record.model_dump() for record in payload.rows]
        trial.late_rows = [*trial.late_rows, *normalize_late_rows(incoming, combined)]
        _invalidate_review(trial, session)
        _render(trial, session)

    return trial_info(_mutate(session, trial_id, action), None)


def recompute(session, trial_id, payload, actor):
    def action(trial):
        if payload.settings:
            trial.settings = normalize_trial_settings({**trial.settings, **payload.settings})
        _invalidate_review(trial, session)
        _render(trial, session)

    return trial_info(_mutate(session, trial_id, action), None)


def claim(session, trial_id, payload, actor):
    day = parse_day(payload.date)

    def action(trial):
        _, assessment, checks = _evaluate(trial, session)
        check = next((item for item in checks if item.day == day), None)
        if check is None:
            raise LookupError('晨检清单上找不到该日期。')
        if check.claim is not None:
            return
        value = claim_value(check, assessment.exceeded)
        trial.claims = {
            **trial.claims,
            iso_day(day): {'humidity': value, 'action': check.action,
                           'by': actor.email, 'at': utc_stamp()},
        }
        # 领用是交班动作，不撤销已登记的复核结论，只刷新清单中的领用状态。
        _render(trial, session)

    trial = _mutate(session, trial_id, action)
    return trial_info(trial, session.get(TrialReview, trial_id))


def review(session, trial_id, payload, actor):
    trial = session.get(Trial, trial_id)
    if trial is None:
        raise LookupError('找不到该巡检试用')
    if trial.status == TrialStatus.FAILED or trial.result is None or trial.error:
        raise HTTPException(409, '试用未成功计算，不能复核')
    if session.get(TrialReview, trial_id) is not None:
        raise HTTPException(409, '该试用已复核，仅可复核一次')
    if payload.decision == Decision.APPROVED and not trial.result['eligible']:
        raise HTTPException(409, '各场等权平均绝对误差超过 2 个百分点，不能复核放行')
    record = TrialReview(trial_id=trial_id, reviewer_id=actor.id, decision=payload.decision,
                         note=payload.note, created_at=utc_stamp())
    trial.status = TrialStatus.APPROVED if payload.decision == Decision.APPROVED else TrialStatus.REJECTED
    session.add(record)
    session.commit()
    return review_info(record)


def export_table(session, trial_id, key, actor):
    trial, review = get_trial(session, trial_id, actor)
    if review is None or review.decision != Decision.APPROVED:
        raise HTTPException(409, '复核放行后可下载正式 CSV')
    for table in trial.result['tables']:
        if table['key'] == key:
            return table
    raise LookupError('找不到结果表')
