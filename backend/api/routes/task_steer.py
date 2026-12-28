"""Recovery and conditional withdrawal of a user's own pending additions."""
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from api.deps import OrgCtx, ScopedDB
from core.limiter import limiter
from services.task_execution.steer_receipts import receipts

router = APIRouter(prefix='/steer')


class WithdrawSteer(BaseModel):
    model_config = {'extra': 'forbid'}
    conversation_id: UUID
    task_id: str = Field(min_length=1, max_length=100)
    request_id: UUID
    event_id: UUID


@router.get('/receipts')
@limiter.limit('120/minute')
def read_steers(request: Request, response: Response, conversation_id: UUID, ctx: OrgCtx,
                db: ScopedDB, request_id: UUID | None = None):
    response.headers['Cache-Control'] = 'no-store'
    return receipts(db, user_id=ctx.user_id, org_id=ctx.org_id, conversation_id=conversation_id,
                    request_id=request_id)


@router.post('/withdraw')
@limiter.limit('40/minute')
def withdraw_steer(request: Request, response: Response, body: WithdrawSteer, ctx: OrgCtx, db: ScopedDB):
    response.headers['Cache-Control'] = 'no-store'
    return receipts(db, user_id=ctx.user_id, org_id=ctx.org_id, conversation_id=body.conversation_id,
                    request_id=body.request_id, withdraw=body)
