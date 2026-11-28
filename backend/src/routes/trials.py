from fastapi import APIRouter
from fastapi.responses import Response

from src.controllers.dependencies import Actor, Admin, Db, Writer
from src.schemas.reviews import ReviewCreate
from src.schemas.trials import (
    ClaimRequest, LateRecords, RecomputeRequest, TrialCreate, TrialInfo, TrialReviewInfo,
)
from src.services import trials
from src.utils.csv_files import write_rows

router = APIRouter(prefix='/trials')


@router.get('', response_model=list[TrialInfo])
def list_all(session: Db, actor: Actor):
    return trials.list_trials(session, actor)


@router.post('', response_model=TrialInfo, status_code=201)
def create(payload: TrialCreate, session: Db, actor: Writer):
    return trials.create_trial(session, payload, actor)


@router.get('/{trial_id}')
def detail(trial_id: int, session: Db, actor: Actor):
    trial, review = trials.get_trial(session, trial_id, actor)
    return trials.build_detail(trial, review)


@router.post('/{trial_id}/late-records', response_model=TrialInfo)
def late_records(trial_id: int, payload: LateRecords, session: Db, actor: Writer):
    return trials.add_late_records(session, trial_id, payload, actor)


@router.post('/{trial_id}/recompute', response_model=TrialInfo)
def recompute(trial_id: int, payload: RecomputeRequest, session: Db, actor: Writer):
    return trials.recompute(session, trial_id, payload, actor)


@router.post('/{trial_id}/claims', response_model=TrialInfo)
def claim(trial_id: int, payload: ClaimRequest, session: Db, actor: Writer):
    return trials.claim(session, trial_id, payload, actor)


@router.post('/{trial_id}/review', response_model=TrialReviewInfo, status_code=201)
def review(trial_id: int, payload: ReviewCreate, session: Db, actor: Admin):
    return trials.review(session, trial_id, payload, actor)


@router.get('/{trial_id}/export/{key}')
def export(trial_id: int, key: str, session: Db, actor: Actor):
    table = trials.export_table(session, trial_id, key, actor)
    return Response(write_rows(table['columns'], table['rows']), media_type='text/csv',
                    headers={'Content-Disposition': f'attachment; filename="trial-{trial_id}-{table["key"]}.csv"'})
