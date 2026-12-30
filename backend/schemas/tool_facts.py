"""Public projection. Identifiers correlate evidence and never grant access."""
from typing import Literal

from pydantic import BaseModel, Field


BusinessStatus = Literal['success', 'empty', 'partial', 'waiting', 'error', 'timeout', 'plan',
                         'unknown', 'not_started', 'cancelled']
SubmissionState = Literal['not_dispatched', 'not_started', 'not_accepted', 'accepted',
                          'acceptance_unknown', 'outcome_unknown', 'uncertain', 'failed',
                          'confirmation_required', 'partial', 'completed', 'submitted', 'not_submitted']


class BusinessFacts(BaseModel):
    business_status: BusinessStatus
    dispatch: Literal['started', 'not_started', 'unknown', 'cached', 'replayed']
    coverage: Literal['complete', 'partial', 'unknown']
    submission_state: SubmissionState | None = None
    restricted: bool | None = None
    has_more: bool | None = None
    truncated: bool | None = None
    source_ref: str | None = Field(default=None, pattern='^[a-f0-9]{32}$')
    artifact_ref: str | None = Field(default=None, pattern='^[a-f0-9]{32}$')
