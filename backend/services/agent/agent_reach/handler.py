"""Bridge the existing trusted ToolExecutor context to the new adapters."""
import asyncio
from functools import partial
import hashlib
import json
import httpx

from pydantic import ValidationError

from core.db_scope import DatabaseAccessKind, DatabaseScope
from services.agent.agent_result import AgentResult
from services.tools.dispatcher import current_dispatch_call_id
from .connections import Connections
from .contracts import ReachError, ReachRequest, WRITE_ACTIONS, ReachResult, YouTubeChannelMismatch
from .locks import account_lock
from .media import media_snapshot
from .network import PublicHTTP
from .runner import ToolRunner
from .video_upload import verify_upload_result
from .read_admission import reserve_read
from .service import _execute_resolved as execute, platform_enabled, resolve
from .write_adapters import check_write, verify_comment_receipt, write


def _verify_write_receipt(request, receipt, connection, *, status='success'):
    if request.action == 'create_comment':
        verify_comment_receipt(request, receipt, connection['account_id'], status)
        return
    # Some platforms attest only the action and target. Never synthesize a state.
    if request.action == 'set_like' and (
        not isinstance(receipt, dict) or receipt.get('action') != request.action
        or receipt.get('target') != request.url
        or ('liked' in receipt and receipt['liked'] is not request.liked)
    ):
        raise ReachError('WRITE_UNCERTAIN', '点赞回执与原请求不一致，请核对原操作')


def execution_timeout(settings, executor, args):
    timeout = settings.agent_reach_timeout_seconds
    if args.get('platform') == 'xiaohongshu' and args.get('action') == 'create_post':
        timeout = getattr(settings, 'agent_reach_xhs_publish_timeout_seconds', timeout)
    elif args.get('action') not in WRITE_ACTIONS:
        # Identity checks/account admission precede the platform query.
        timeout += 15.0
    if executor.execution_budget is not None:
        timeout = min(timeout, executor.execution_budget.remaining)
    return timeout


async def execute_reach(executor, args):
    from core.config import get_settings
    settings = get_settings()
    if not settings.agent_reach_enabled:
        return AgentResult(summary='Agent Reach尚未启用', status='error',
                           error_message='CONFIG_REQUIRED', metadata={'retryable': False})
    timeout = execution_timeout(settings, executor, args)
    writing = args.get('action') in WRITE_ACTIONS
    deadline = asyncio.get_running_loop().time() + max(0, timeout)

    submission_state = None
    is_replay = False
    receipt_action = args.get('action') in {'create_comment', 'upload_video'}

    def failure_metadata(code=None):
        facts = {"retryable": False}
        if submission_state:
            facts["submission_state"] = submission_state
        if code:
            facts["public_error_code"] = code
        return facts

    async def operation():
        nonlocal submission_state, is_replay
        from .web_links import resolve_link_args
        request = ReachRequest.model_validate(resolve_link_args(
            args, getattr(executor, 'web_link_refs', None)))
        if request.action == 'list_connections':
            store = Connections(executor.db.pool, DatabaseScope(actor_user_id=executor.user_id,
                org_id=executor.org_id, access_kind=DatabaseAccessKind.RUNTIME))
            rows = await asyncio.to_thread(store.list)
            safe = [
                {key: str(row[key]) for key in ('id', 'platform', 'account_id', 'display_name')}
                for row in rows if request.platform == 'auto' or row['platform'] == request.platform
            ]
            return AgentResult(summary='当前组织可用账号：' + json.dumps(safe, ensure_ascii=False),
                               source='agent_reach', status='success' if safe else 'empty')
        writing = request.action in WRITE_ACTIONS
        request = request if writing else resolve(request)
        if writing:
            check_write(request)
            allowed_writes = {p.strip() for p in settings.agent_reach_write_actions.split(',')}
            if request.platform + ':' + request.action not in allowed_writes:
                raise ReachError('CONFIG_REQUIRED', '该平台写入操作尚未启用或完成账号验证')
        if not platform_enabled(settings.agent_reach_platforms, request.platform):
            raise ReachError('CONFIG_REQUIRED', '渠道尚未启用')
        connection, store = None, None
        if not request.connection_id and not writing:
            if request.platform in {'twitter', 'reddit', 'xiaohongshu'}:
                raise ReachError('AUTH_REQUIRED', '此站点读取需要明确指定本组织的 connection_id')
            if request.platform == 'bilibili' and request.action == 'read_comments' and request.page > 1:
                raise ReachError('AUTH_REQUIRED', 'B站评论翻页需要明确指定本组织的 connection_id')
            if executor.org_id and request.platform in {'bilibili', 'youtube'}:
                # Retain the membership check formerly provided by list(), without enumerating accounts.
                def check_membership():
                    scope = DatabaseScope(actor_user_id=executor.user_id, org_id=executor.org_id,
                                          access_kind=DatabaseAccessKind.RUNTIME)
                    access = Connections(executor.db.pool, scope)
                    if request.platform == 'youtube' and request.action == 'read_comments':
                        return access.check_youtube_comment_key_scope()
                    with access.cursor():
                        pass
                await asyncio.to_thread(check_membership)
        if request.connection_id:
            store = Connections(executor.db.pool, DatabaseScope(actor_user_id=executor.user_id,
                org_id=executor.org_id, access_kind=DatabaseAccessKind.RUNTIME))
        elif writing:
            raise ReachError('AUTH_REQUIRED', '请先由管理员在账号连接页面连接该平台账号；写操作需指定 connection_id')
        if store:
            connection = await asyncio.to_thread(store.load, request.connection_id, request.platform, write=writing)
        lock = ('account:' + request.platform + ':' + connection['account_id']) if store else ('public:' + request.platform)
        async with account_lock(lock):
            if store:
                connection = await asyncio.to_thread(store.load, request.connection_id, request.platform, write=writing)
            if connection and request.platform == 'youtube':
                from .login_providers import youtube_credentials
                if request.action == 'read_comments':
                    from .public_adapters import youtube_comment_token
                    try:
                        connection = await youtube_credentials(connection, settings)
                        youtube_comment_token(connection)
                    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
                        raise ReachError('AUTH_EXPIRED', '频道授权不可用，请核对所选连接') from exc
                else:
                    connection = await youtube_credentials(connection, settings)
            if not writing:
                exa_key = None
                if request.platform == 'exa' and executor.org_id:
                    key_store = Connections(executor.db.pool, DatabaseScope(actor_user_id=executor.user_id,
                        org_id=executor.org_id, access_kind=DatabaseAccessKind.RUNTIME))
                    exa_key = await asyncio.to_thread(key_store.exa_key, settings.agent_reach_exa_api_key)
                if connection and getattr(settings, "social_ops_enabled", False):
                    from .access_budget import AccessBudgetService, estimated_access_units
                    budget = AccessBudgetService(executor.db.pool, store.scope)
                    attempt = await reserve_read(budget, connection, request, executor, deadline=deadline)
                    units = estimated_access_units(request)
                    try:
                        result = await execute(request, settings, timeout=max(0, deadline - asyncio.get_running_loop().time()), connection=connection, exa_api_key=exa_key)
                    except BaseException as error:
                        if request.platform == 'xiaohongshu' and getattr(error, 'code', '') == 'CONFIG_REQUIRED':
                            await asyncio.shield(asyncio.to_thread(budget.release_not_sent, attempt))
                        else:
                            await asyncio.shield(asyncio.to_thread(budget.settle, connection, attempt,
                                getattr(error, 'code', 'dispatched_or_unknown')))
                        raise
                    await asyncio.to_thread(budget.settle, connection, attempt)
                    result.metadata['access_cost'] = {'estimated_units': units, 'basis': '保守估计，浏览器内部请求不可观测'}
                    return result
                return await execute(request, settings, timeout=max(0, deadline - asyncio.get_running_loop().time()), connection=connection, exa_api_key=exa_key)
            call_id = current_dispatch_call_id()
            if not call_id:
                raise ReachError('ACCESS_DENIED', '写入只能通过已授权的公共工具执行入口')
            async with media_snapshot(executor, request.media, settings.agent_reach_media_staging_dir) as media:
                material = request.model_dump()
                material['media_digests'] = [item['sha256'] for item in media]
                material['credential_version'] = connection['credential_version']
                digest = hashlib.sha256(json.dumps(material, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                grant = getattr(executor, 'scheduled_publish_grant', None)
                scheduled_budget = None
                scheduled_attempt = None
                if grant is not None:
                    from services.social_ops.publish_worker import ScheduledPublishGrant
                    if not isinstance(grant, ScheduledPublishGrant):
                        raise ReachError('ACCESS_DENIED', '定时发布授权无效')
                    from .access_budget import AccessBudgetService
                    scheduled_budget = AccessBudgetService(executor.db.pool, store.scope)
                    scheduled_attempt = await asyncio.to_thread(scheduled_budget.reserve, connection, request)
                    try:
                        await asyncio.to_thread(grant.begin_send, connection, request, media)
                    except BaseException:
                        await asyncio.shield(asyncio.to_thread(scheduled_budget.release_not_sent, scheduled_attempt))
                        raise
                from services.task_execution.contracts import TaskState
                managed=getattr(executor,'_task_execution_state',None)
                native_options={}
                if isinstance(managed,TaskState) and managed.image_binding_version>=3:
                    native_options={'native_owner':{'task_id':executor._task_id,
                        'execution_token':executor.image_execution_token}}
                operation_id, previous = await asyncio.to_thread(store.reserve, call_id, connection, digest,**native_options)
                if previous:
                    is_replay = True
                    if previous['state'] == 'succeeded':
                        try:
                            if request.action == 'upload_video':
                                replay = ReachResult(request.platform, 'receipt-replay', receipt=previous.get('receipt'))
                                verify_upload_result(replay, request, connection['account_id'])
                                return replay.to_agent_result()
                            _verify_write_receipt(request, previous.get('receipt'), connection)
                        except ReachError:
                            submission_state = 'uncertain'
                            raise
                        return ReachResult(request.platform, 'receipt-replay', receipt=previous['receipt']).to_agent_result(request)
                    if previous['state'] == 'failed' and previous['receipt'].get('stage') == 'not_dispatched':
                        submission_state = 'not_dispatched'
                        raise ReachError(previous['receipt']['code'], '此调用此前已被拦截，未派发平台写入')
                    submission_state = 'uncertain'
                    raise ReachError('WRITE_UNCERTAIN', '同一操作已执行或结果不确定，不能自动再次提交')
                write_budget = scheduled_budget
                access_attempt = scheduled_attempt
                if grant is None and getattr(settings, "social_ops_enabled", False):
                    from .access_budget import AccessBudgetService
                    write_budget = AccessBudgetService(executor.db.pool, store.scope)
                blocked = None
                identity_checked = False
                recheck = None

                async def before_managed_send(*, after_identity=False):
                    nonlocal blocked, identity_checked, recheck
                    from services.task_execution.requirement_changes import check_submission
                    from services.tools.feedback import classify
                    identity_checked = after_identity
                    try:
                        if recheck is None:
                            recheck = await check_submission(executor)
                        else:
                            recheck()
                    except asyncio.CancelledError:
                        blocked = 'TASK_CANCELLED'
                        raise
                    except Exception as error:
                        # Failure inside this callback proves the write was never
                        # submitted. A database refusal alone does not say why.
                        blocked = 'TASK_SUBMISSION_BLOCKED'
                        message = '未通过任务执行检查，本次未派发平台写入'
                        cause = classify(error)
                        if cause == 'TASK_USER_INPUT_CHANGED':
                            blocked = 'TASK_USER_CHANGE_REVIEW_REQUIRED'
                            message = '追加要求尚待核验，本次未派发平台写入'
                        elif cause in {'TASK_LEASE_EXPIRED', 'BUDGET_EXHAUSTED'}:
                            blocked = cause
                            message = '执行时限已到，本次未派发平台写入'
                        raise ReachError(blocked, message) from error

                guards = {
                    'before_dispatch': before_managed_send,
                    'after_identity': partial(before_managed_send, after_identity=True),
                } if native_options else {}
                try:
                    access_attempt = access_attempt or (await asyncio.to_thread(write_budget.reserve, connection, request) if write_budget else None)
                    result = await write(request, connection, ToolRunner(settings.agent_reach_bin_dir), PublicHTTP(), settings, media=media, **guards)
                    _verify_write_receipt(request, result.receipt, connection, status=result.status)
                    if request.action == 'upload_video':
                        verify_upload_result(result, request, connection['account_id'])
                    if write_budget:
                        await asyncio.to_thread(write_budget.settle, connection, access_attempt)
                    await asyncio.to_thread(store.settle, operation_id, 'succeeded', result.receipt)
                    return result.to_agent_result(request)
                except BaseException as error:
                    channel_mismatch = (receipt_action and request.platform == 'youtube'
                                        and isinstance(error, YouTubeChannelMismatch))
                    if blocked or channel_mismatch or (write_budget and access_attempt and request.platform == 'xiaohongshu'
                                   and getattr(error, 'code', '') == 'CONFIG_REQUIRED'):
                        submission_state = 'not_dispatched'
                        code = blocked or error.code
                        if write_budget and access_attempt:
                            # Identity traffic counts as access even when the write never started.
                            if identity_checked or channel_mismatch:
                                await asyncio.shield(asyncio.to_thread(write_budget.settle, connection, access_attempt, code))
                            else:
                                await asyncio.shield(asyncio.to_thread(write_budget.release_not_sent, access_attempt))
                        await asyncio.shield(asyncio.to_thread(store.settle, operation_id, 'failed',
                                                            {'stage': 'not_dispatched', 'code': code}))
                        raise
                    if write_budget and access_attempt:
                        await asyncio.shield(asyncio.to_thread(write_budget.settle, connection, access_attempt, getattr(error, 'code', 'dispatched_or_unknown')))
                    if write_budget and access_attempt is None and isinstance(error, ReachError):
                        submission_state = 'not_dispatched'
                        await asyncio.shield(asyncio.to_thread(store.settle, operation_id, 'failed',
                            {'stage': 'not_dispatched', 'code': error.code}))
                        raise
                    submission_state = 'uncertain'
                    # Keep a durable uncertain state even when cancellation arrives.
                    # An executing row also prevents replay if this update fails.
                    try:
                        await asyncio.shield(asyncio.to_thread(store.settle, operation_id, 'uncertain', {}))
                    except Exception:
                        pass
                    raise

    try:
        from .web_links import bind_result_reference
        result = await asyncio.wait_for(operation(), timeout=max(0, timeout))
        return bind_result_reference(result, args.get('url_ref'))
    except asyncio.TimeoutError:
        return AgentResult(summary=('Agent Reach写入等待超时；若已开始提交，请先核对账号回执，不要重复发送。'
                                    if writing else 'Agent Reach查询等待超时，未取得可核验结果；不能据此判断没有相关资料。'),
                           status='timeout', error_message='TOOL_TIMEOUT', metadata=failure_metadata('TOOL_TIMEOUT'))
    except ValidationError:
        return AgentResult(summary='工具参数不完整或不合法，请补齐目标和操作。', status='error',
                           error_message='INVALID_ARGUMENTS', metadata={'retryable': False})
    except ReachError as error:
        if submission_state == 'not_dispatched':
            from services.tools.feedback import FEEDBACK
            code = 'TASK_USER_INPUT_CHANGED' if error.code == 'TASK_USER_CHANGE_REVIEW_REQUIRED' else error.code
            if receipt_action and code == 'ACCOUNT_MISMATCH':
                return AgentResult(summary=str(error), status='error', error_message=error.code,
                                   metadata=failure_metadata())
            if code in FEEDBACK:
                return AgentResult(summary=str(error), status='error', error_message=error.code,
                                   metadata=failure_metadata(code))
        if submission_state == 'uncertain':
            from services.tools.feedback import feedback
            prior = is_replay if receipt_action or args.get('action') == 'set_like' else error.code == 'WRITE_UNCERTAIN'
            code = 'TOOL_PREVIOUS_UNCERTAIN' if prior else 'TOOL_OUTCOME_UNKNOWN'
            return AgentResult(summary=feedback(code, submission_state), status='error',
                               error_message=error.code, metadata=failure_metadata(code))
        if error.code == 'ACCESS_BUDGET_WAIT':
            next_at = getattr(error, 'next_eligible_at', None)
            reason = getattr(error, 'wait_reason', '')
            label = {'interval': '账号访问间隔尚未恢复', 'daily_limit': '账号当日访问额度已用完',
                     'access_window': '当前不在账号允许访问时段'}.get(reason, '账号访问额度或间隔尚未恢复')
            summary = label + '；本次未向平台发送请求。'
            if next_at:
                summary += '最早可再次尝试时间：' + next_at + '。'
            summary += '不要在此时间前立即重试或批量重复调用；请先使用已取得的资料并说明缺口。'
            from .xhs_commerce import shop_resume_request
            from .web_links import resolve_link_args
            resume = shop_resume_request(resolve_link_args(args, getattr(executor, 'web_link_refs', None)))
            if resume and args.get('url_ref'):
                resume.pop('url', None)
                resume['url_ref'] = args['url_ref']
            metadata = {'retryable': True, 'next_eligible_at': next_at, 'wait_reason': reason}
            if resume:
                metadata['resume_request'] = resume
                metadata['catalog_complete'] = False
                summary += '全店读取尚未完成；只可报告已读取的范围，不能把目录总数当作已读数量。到可再次尝试时间后保留原task，用以下参数续读未发送的这一页：' + json.dumps(resume, ensure_ascii=False)
            return AgentResult(summary=summary, status='error', error_message=error.code, metadata=metadata)
        return AgentResult(summary=f'操作未完成：{error}。不能据此判断资料不存在。',
                           status='error', error_message=error.code, metadata={'retryable': error.retryable, 'next_eligible_at': getattr(error, 'next_eligible_at', None)})

    except (httpx.HTTPError, OSError):
        return AgentResult(summary=('平台网络或执行环境不可用；已开始的写入请先核对回执，不要重复发送。'
                       if writing else '平台网络或执行环境不可用，未取得查询结果；不能据此判断没有相关资料。'),
            status='error', error_message='NETWORK_ERROR', metadata=failure_metadata())
    except (ValueError, KeyError, TypeError):
        return AgentResult(summary=('平台返回格式无法核验；请检查执行回执，不要重复写入。'
                       if writing else '平台返回格式无法核验，未取得可靠查询结果；不能据此判断没有相关资料。'),
            status='error', error_message='UPSTREAM_CHANGED', metadata=failure_metadata())
