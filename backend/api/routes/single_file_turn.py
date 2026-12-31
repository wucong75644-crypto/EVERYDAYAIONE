"""Versioned endpoints. Older Web handlers cannot consume a restricted request."""
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.deps import OrgCtx, ScopedDB, TaskLimitSvc
from core.limiter import RATE_LIMITS, limiter
from schemas.message import GenerateRequest, GenerationType, MessageOperation
from services.single_file_turn import access_result, enabled, select


router = APIRouter(prefix='/single-file/v1')


class Selection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: str = Field(min_length=1, max_length=500)


class SingleFileRequest(GenerateRequest):
    model_config = ConfigDict(extra='forbid')
    single_file_ref: str = Field(min_length=8, max_length=16384, pattern=r'^fref1_')

    @model_validator(mode='after')
    def one_turn(self):
        if (self.operation != MessageOperation.SEND or self.generation_type != GenerationType.CHAT
                or not all((self.client_request_id, self.client_task_id, self.assistant_message_id))
                or self.original_message_id or self.params or self.knowledge_refs or self.selected_skill
                or self.skill_task_mode or len(self.content) != 1 or self.content[0].type != 'text'
                or not self.content[0].text.strip() or getattr(self.content[0], 'quote', None)):
            raise ValueError('仅支持新会话、一个原件及一段文字提问')
        return self


@router.get('/capabilities')
def capabilities(conversation_id: str, ctx: OrgCtx, db: ScopedDB, response: Response):
    response.headers['Cache-Control'] = 'private, no-store'
    restricted = False
    if conversation_id != 'new':
        row = (db.table('tasks').select('org_id').eq('conversation_id', conversation_id)
               .eq('user_id', ctx.user_id).eq('workspace_mode', 'single_file_v1')
               .maybe_single().execute())
        restricted = bool(row and row.data and row.data.get('org_id') == ctx.org_id)
    return {'enabled': enabled(), 'restricted': restricted}


@router.post('/select')
def select_file(body: Selection, ctx: OrgCtx, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    return {'single_file_ref': select(ctx, body.path)}


@router.post('/generate')
@limiter.limit(RATE_LIMITS['message_stream'])
async def generate(request: Request, conversation_id: str, body: SingleFileRequest, ctx: OrgCtx,
                   db: ScopedDB, task_limit_service: TaskLimitSvc):
    from api.routes.message import _submit_generation
    return await _submit_generation(request, conversation_id, body, ctx, db, task_limit_service)


@router.get('/result')
def result(conversation_id: str, ctx: OrgCtx, db: ScopedDB, response: Response):
    response.headers['Cache-Control'] = 'private, no-store'
    return access_result(db, ctx, conversation_id)


@router.post('/revoke')
def revoke(conversation_id: str, ctx: OrgCtx, db: ScopedDB):
    return access_result(db, ctx, conversation_id, revoke=True)
