from pydantic import BaseModel, ConfigDict, Field

from src.constants.workflow import TrialStatus

from src.schemas.reviews import ReviewCreate


class SessionIn(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    start: str = Field(min_length=10, max_length=10)
    end: str = Field(min_length=10, max_length=10)


class TrialCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    label: str = Field(min_length=2, max_length=140)
    dataset_id: int = Field(gt=0)
    sessions: list[SessionIn] = Field(min_length=1, max_length=60)
    settings: dict[str, float] = Field(default_factory=dict, max_length=20)


class LateRecord(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str
    date: str
    humidity_pct: float | int | str
    reading_type: str


class LateRecords(BaseModel):
    model_config = ConfigDict(extra='forbid')
    rows: list[LateRecord] = Field(min_length=1, max_length=400)


class RecomputeRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    settings: dict[str, float] = Field(default_factory=dict, max_length=20)


class ClaimRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    date: str = Field(min_length=10, max_length=10)


class TrialInfo(BaseModel):
    id: int
    label: str
    dataset_id: int
    created_at: str
    status: TrialStatus
    settings: dict
    sessions: list
    late_record_count: int
    claimed_dates: list[str]
    decision: str | None
    eligible: bool | None
    overall_mae: float | None
    error: str | None


class TrialReviewInfo(ReviewCreate):
    trial_id: int
    created_at: str
