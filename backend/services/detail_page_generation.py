"""Durable page entry and bounded worker over the shared ecommerce planner/media lifecycle."""
import asyncio
import time
from datetime import datetime, timezone
from contextlib import AsyncExitStack, suppress
from types import SimpleNamespace
from uuid import uuid4

from core.config import get_settings
from core.db_scope import DatabaseAccessKind, DatabaseScope, ScopedDatabaseClient, SET_DATABASE_SCOPE_SQL
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from core.local_db import _serialize_row
from core.exceptions import AppException
from services.agent.image.ecommerce_planner.contracts import source_id
from services.agent.image.ecommerce_planner.inputs import FixedSettings, source_bindings
from services.agent.image.ecommerce_planner.page_profile import profile
from services.agent.image.ecommerce_planner.prompt_resources import MAIN_LAYOUT_VERSION, resource_versions, plan_resources
from services.agent.image.ecommerce_planner.position_delivery import POSITION_VERSION, POSITION_PROFILE
from services.agent.image.ecommerce_planner.service import EcommerceImagePlanner, PlannerStreamBudget, _digest
from services.detail_project_service import DetailProjectService
from services.detail_page_maintenance import MaintenanceRound, latest_run_tasks
from services.detail_project_tasks import PLAN_PROJECTION, execution_state
from services.detail_page_recovery import POLICY, DetailDeliveryRecovery, execution_active, recovery_projection, latest_tasks
from services.handlers.chat_image_request import freeze_image_request, chat_image_acceptance_allowed, validate_single_image_request


def page_error(error):
    """Translate expected database guards without exposing SQL or private inputs."""
    if isinstance(error, AppException):
        return error
    guards = {
        'DETAIL_PROJECT_VERSION_CONFLICT': ('草稿已更新，请刷新后重试', 409),
        'DETAIL_RUN_ACTIVE': ('已有任务正在运行，请等待完成', 409),
        'ECOM_PLAN_EXECUTION_UNCERTAIN': ('正在核实模型调用结果，暂时不能重新调用', 409),
        'DETAIL_PLAN_NOT_RETRYABLE': ('当前阶段不能恢复，请刷新查看任务状态', 409),
        'DETAIL_IMAGE_BUDGET_EXCEEDED': ('图片数量或积分预算超出当前限制', 400),
        'IMAGE_REFERENCE_CHANGED': ('原始图片已改变，请重新上传后开始', 409),
        'DETAIL_SCOPE_DENIED': ('无权访问该任务', 403),
        'DETAIL_PROJECT_DENIED': ('无权访问该项目', 403),
    }
    for code, (message, status) in guards.items():
        if code in str(error):
            return AppException(code, message, status)
    return AppException('DETAIL_GENERATION_FAILED', '任务处理失败，请稍后重试', 500)


def page_scope(db, user_id, org_id):
    # OrgScopedDB already wraps a scoped base; don't carry its request filters into a worker.
    base = getattr(db, '_db', db)
    return ScopedDatabaseClient(base, DatabaseScope(user_id, org_id, DatabaseAccessKind.RUNTIME))


def page_owner(db, user_id, org_id, project_id):
    return SimpleNamespace(db=db, user_id=user_id, org_id=org_id, workspace_user_id=user_id,
        context_scope='user', conversation_id=None, resource_manifest=None, execution_mode='interactive',
        project_id=project_id)


def plan_error(row):
    from services.agent.image.ecommerce_planner.recovery import failure_summary
    error = row.get('recovery_state', {}).get('last_error')
    if not error:
        return None
    if error.get('code') == 'MODEL_TIMEOUT' and can_resume_plan(row):
        return {**error, 'message': '本地模型请求已超时结束，有效阶段已保存，可以从失败阶段重新尝试。'}
    return {**error, 'message': error.get('message') or failure_summary(error.get('code',''),error.get('category','business'))}


def closed_timeout(attempt):
    """Match migration 284; legacy failure is written after _call's finally closes."""
    usage = attempt.get('usage') or {}
    return (attempt.get('outcome') == 'uncertain' and bool(attempt.get('completed_at'))
        and usage.get('error_type') == 'ModelGatewayTimeoutError' and usage.get('error_code') == 'MODEL_TIMEOUT'
        and ('local_request_closed' not in usage or usage['local_request_closed'] is True))


def can_resume_plan(row):
    expires = row.get('lease_expires_at')
    if isinstance(expires, str):
        expires = datetime.fromisoformat(expires.replace('Z', '+00:00'))
    if not execution_active(row) or row.get('recovery_state', {}).get('unresolved'):
        return False
    if row['status'] != 'failed' or (expires and expires > datetime.now(timezone.utc)):
        return False
    return not any(a.get('outcome') == 'started' or (a.get('outcome') == 'uncertain' and not closed_timeout(a))
        for a in (row.get('recovery_state', {}).get('attempts') or {}).values())


def acceptance_diagnostics(error):
    """Whitelist database identifiers, never DETAIL, failed rows or SQL text."""
    import re
    diag = getattr(error, 'diag', None)
    fields = {'sqlstate': getattr(error, 'sqlstate', None)}
    fields.update({key: getattr(diag, key, None) for key in ('table_name', 'column_name', 'constraint_name')})
    return {key: value for key, value in fields.items()
        if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_]{1,128}', value)}


class PageImageInputResolver:
    """Exact project paths use the existing file guard, versions, digests and CDN client."""
    def __init__(self, owner):
        from services.file_resources import FileTargetResolver
        self.files = FileTargetResolver(owner)
        self.owner = owner

    def _target(self, reference, digest=True):
        from services.agent.file_id import compute_fid
        from services.file_resources import FileTarget, content_digest
        if reference.get('file_id') != compute_fid(self.owner.org_id, reference['workspace_path']):
            raise ValueError('IMAGE_REFERENCE_CHANGED')
        target = FileTarget(self.files.guarded(reference['workspace_path']))
        if list(target.validate()) != reference['file_version'] or (digest and
            content_digest(target.path, self.files.check) != reference['content_sha256']):
            raise ValueError('IMAGE_REFERENCE_CHANGED')
        return target

    def verify(self, references):
        for reference in references:
            self._target(reference)

    def preview(self, reference):
        self._target(reference, digest=False)
        return self.files.files.get_cdn_url(reference['workspace_path'])

    def bind(self, images):
        from services.agent.file_id import compute_fid
        from services.file_resources import FileTarget, FileTargetError, file_version
        from services.handlers.image_dimensions import read_image_dimensions
        from services.tools.resource_access import ResourceAccessError
        from services.agent.image.analysis_media import AnalysisMediaError, MAX_FILE_BYTES
        bound = []
        for position, image in enumerate(images, 1):
            try:
                target = FileTarget(self.files.guarded(image['workspace_path']))
                version = target.validate()
                if version[1] > MAX_FILE_BYTES:
                    raise AnalysisMediaError('ANALYSIS_IMAGE_TOO_LARGE',f'图片{position}超过10MiB，请减小文件后重试')
                dimensions = read_image_dimensions(target.path)
                if file_version(target.path) != version:
                    raise ValueError('IMAGE_REFERENCE_CHANGED')
            except ResourceAccessError as exc:
                raise AnalysisMediaError(exc.code,'无权读取分析图片，请重新选择获准图片',status=403) from exc
            except (FileTargetError, OSError, ValueError) as exc:
                raise AnalysisMediaError('ANALYSIS_IMAGE_INVALID',f'图片{position}已缺失、变化或无法解码，请重新选择图片') from exc
            ref = {'file_id': compute_fid(self.owner.org_id, image['workspace_path']),
                'role': image['category'], 'workspace_path': image['workspace_path'],
                'file_version': list(version), 'content_sha256': dimensions['content_sha256'], 'size': version[1]}
            ref['source_id'] = source_id(ref)
            bound.append(ref)
        return bound


def image_resolver(owner, origin):
    if origin.get('destination') == 'detail_project':
        return PageImageInputResolver(owner)
    from services.handlers.chat_image_request import ChatImageInputResolver
    return ChatImageInputResolver(owner, base_revision=origin['base_context_revision'], input_message_id=origin['input_message_id'])


class DetailPageGeneration:
    def __init__(self, db, user_id, org_id):
        self.db = page_scope(db, user_id, org_id)
        self.user_id, self.org_id = user_id, org_id
        self.projects = DetailProjectService(db, user_id, org_id)

    def read(self, project_id, *, known_run_id=None):
        project = self.projects.get_by_id(project_id)
        current_run = project.get('run_state', {}).get('run_id')
        current_only = known_run_id is not None and known_run_id == current_run
        # Project only display/recovery fields; snapshots include large media references.
        plans = self.db.table('ecom_image_plans').select(
            "id,generation_run_id,status,current_stage,image_count,items,created_at,lease_expires_at,"
            f"model_settings,execution_guard,delivery_recovery,{PLAN_PROJECTION},"
            "input_snapshot->>'task_type' AS task_type,input_snapshot->'messages' AS messages,"
            "stage_outputs->(current_stage::text)->'questions' AS questions").eq('project_id', project_id)
        if current_only:
            plans = plans.eq('generation_run_id', current_run)
        plans = plans.order('created_at').order('id').execute().data or []
        tasks = self.db.table('tasks').select(
            "id,status,result_data,error_message,credits_used,created_at,result->>'fail_code' AS fail_code,"
            "request_params->'_media_request_v1'->'origin' AS origin,"
            "request_params->'_media_lifecycle_v1'->>'phase' AS submission_state").eq('user_id', self.user_id).eq(
            "request_params->'_media_request_v1'->'origin'->>'project_id'", project_id)
        if current_only:
            tasks = tasks.eq("request_params->'_media_request_v1'->'origin'->>'generation_run_id'", current_run)
        tasks = tasks.order('created_at').order('id').execute().data or []
        tasks_by_plan = {}
        for task in tasks:
            origin = task.pop('origin')
            task['request_params'] = {'_media_request_v1': {'origin': origin}}
            task['result'] = {'fail_code': task.pop('fail_code')}
            tasks_by_plan.setdefault(origin['plan_source']['plan_id'], []).append(task)
        groups = [{
            'plan_id': row['id'], 'run_id': str(row['generation_run_id']),
            'execution_guard': {key: row.get('execution_guard', {}).get(key, default)
                                for key, default in [('state', 'active'), ('epoch', 0), ('reason', None)]}
                | {'unresolved': bool(row.get('recovery_state', {}).get('unresolved'))},
            'kind': row['task_type'], 'status': row['status'],
            'execution_state': execution_state(row),
            'stage': row['current_stage'], 'count': row['image_count'], 'items': row['items'],
            'error': plan_error(row),
            'acceptance_error': row.get('recovery_state', {}).get('acceptance_error'),
            'resume_request_id': row.get('recovery_state', {}).get('resume_request_id'),
            'can_resume': str(row['generation_run_id']) == current_run and can_resume_plan(row),
            'auto_recovery': recovery_projection(row, project, tasks_by_plan.get(row['id'], [])),
            'retry_may_have_provider_cost': can_resume_plan(row) and any(closed_timeout(a)
                for a in (row.get('recovery_state', {}).get('attempts') or {}).values()),
            'questions': row.get('questions') or [],
            'tasks': [{key: task.get(key) for key in ('id','status','result_data','error_message','credits_used','created_at')} |
                {'item_id': task['request_params']['_media_request_v1']['origin']['plan_source']['item_id'],
                 'submission_state': task['submission_state'],
                 'retry_of_task_id': task['request_params']['_media_request_v1']['origin'].get('retry_of_task_id')}
                for task in tasks_by_plan.get(row['id'], [])]
        } for row in plans]
        runs = {}
        for row, group in zip(plans, groups):
            run_id = str(row['generation_run_id'])
            if run_id != current_run:
                group['auto_recovery'] = None
            run = runs.setdefault(run_id, {'run_id': run_id, 'created_at': row['created_at'],
                'requirement': '\n'.join(part.get('text', '') for message in (row.get('messages') or [])
                    for part in message.get('parts', [])), 'groups': []})
            run['groups'].append(group)
        project['runs'] = list(runs.values())
        for run in project['runs']:
            run['groups'].sort(key=lambda group: group['kind'] == 'detail_page')
        project['groups'] = runs.get(current_run, {}).get('groups', [])
        return project

    def start(self, project_id, version, request_id):
        settings = get_settings()
        project = self.projects.get_by_id(project_id)
        if project.get('run_state', {}).get('request_id') == request_id:
            return self.read(project_id)
        if not settings.detail_page_generation_enabled or not chat_image_acceptance_allowed(settings, self.user_id):
            raise AppException('DETAIL_GENERATION_DISABLED', '主图详情生成尚未开放', 409)
        selected = profile(settings, project['prompt_model'])
        if selected.ecom_analysis_transport == 'kie_upload':
            import os
            from services.adapters.kie.client import KieClient
            if not os.getenv(KieClient.SHADOW_OVERSEAS_PROXY_ENV):
                raise AppException('ANALYSIS_UPLOAD_CONFIG','海外图片上传配置不可用，请联系管理员',503)
        project = self.projects.get_ai_input_project(project_id)
        if project['version'] != version:
            raise AppException('DETAIL_PROJECT_VERSION_CONFLICT', '草稿已更新，请刷新后重试', 409)
        refs = PageImageInputResolver(page_owner(self.db,self.user_id,self.org_id,project_id)).bind(project['images'])
        total=14 if project['content_type']=='default' else project['image_count']
        image_budget={'max_requests':settings.chat_image_max_requests,'max_credits':settings.chat_image_max_credits}
        if total>image_budget['max_requests']:
            raise AppException('DETAIL_IMAGE_BUDGET_EXCEEDED','图片数量或积分预算超出当前限制',400)
        selectors = [{key: ref[key] for key in ('file_id','role','source_id')} for ref in refs]
        messages = [{'source_id': f'project:{project_id}:v{version}', 'parts': [{'content_index':0, 'text':project['requirement']}]}]
        kinds = ['main_images','detail_page'] if project['content_type']=='default' else [
            'main_images' if project['content_type']=='main_image' else 'detail_page']
        rows=[]
        estimated_credits=0
        for kind in kinds:
            count = 7 if project['content_type']=='default' else project['image_count']
            # The combined entry has two canvases; single-type runs keep the user's selection.
            ratio = '3:4' if project['content_type']=='default' and kind=='detail_page' else project['aspect_ratio']
            fixed = FixedSettings(task_type=kind,platform=project['platform'],language=project['language'],
                aspect_ratio=ratio,resolution=project['quality'].upper(),image_count=count)
            image_config=validate_single_image_request({'mode':'image_to_image','prompt':'输入配置校验',
                'aspect_ratio':fixed.aspect_ratio,'resolution':fixed.resolution},len(refs))
            estimated_credits+=image_config['estimated_credits']*count
            if estimated_credits>image_budget['max_credits']:
                raise AppException('DETAIL_IMAGE_BUDGET_EXCEEDED','图片数量或积分预算超出当前限制',400)
            snapshot = {'messages':messages,'references':selectors,'resolved_references':refs,
                'image_count':count,'task_type':kind,'platform':fixed.platform,'language':fixed.language,
                'target_size':{'aspect_ratio':fixed.aspect_ratio,'resolution':fixed.resolution}}
            snapshot['source_bindings']=source_bindings(snapshot)
            versions = resource_versions(POSITION_VERSION, POSITION_PROFILE if fixed.platform == 'jd' else None)
            if kind == 'main_images':
                versions['main_layout_version'] = MAIN_LAYOUT_VERSION
            rows.append({'id':str(uuid4()),'project_id':project_id,'generation_run_id':request_id,
                'user_id':self.user_id,'org_id':self.org_id,'invocation_key':kind,'input_digest':_digest(snapshot),
                'image_count':count,'input_snapshot':snapshot,'target_size':snapshot['target_size'],
                'prompt_versions':versions,
                'model_settings':{'model':project['prompt_model'],'profile':vars(selected),'image_budget':image_budget,
                    'delivery_policy':POLICY}})
        try:
            self.db.rpc('start_detail_page_run', {'p_project_id':project_id,'p_version':version,
                'p_request_id':request_id,'p_plans':rows}).execute()
        except Exception as error:
            raise page_error(error) from error
        return self.read(project_id)

    def resume(self, project_id, plan_id, request_id):
        try:
            self.db.rpc('resume_detail_page_plan', {'p_project_id':project_id,
                'p_plan_id':plan_id,'p_request_id':request_id}).execute()
        except Exception as error:
            raise page_error(error) from error
        return self.read(project_id)

    def stop_recovery(self, project_id):
        try:
            self.db.rpc('stop_detail_delivery_recovery', {'p_project_id':project_id}).execute()
        except Exception as error:
            raise page_error(error) from error
        return self.read(project_id)

    async def accept(self, plan):
        # Group acceptance is atomic. Once all items have tasks, the scanner must
        # not revalidate mutable source files or resubmit an already accepted group.
        if 'item_ids' in plan or 'acceptance_guard' in plan:
            token = str(uuid4())
            claim = await asyncio.to_thread(lambda: self.db.rpc('claim_detail_acceptance', {
                'p_plan_id':plan['id'], 'p_token':token,
                'p_expected_epoch':plan['execution_guard'].get('epoch',0)}).execute().data)
            if claim['outcome'] != 'execute':
                return claim
            try:
                rows = await asyncio.to_thread(lambda: self.db.table('ecom_image_plans').select(
                    'id,project_id,generation_run_id,plan_revision,items,target_size,input_snapshot,model_settings,execution_guard'
                ).eq('id',plan['id']).eq('generation_run_id',plan['generation_run_id'])
                    .eq('status','ready').eq("acceptance_guard->>'token'",token).execute().data)
                if not rows or not execution_active(rows[0]):
                    return
                return await self._accept_group(rows[0], token)
            except Exception as error:
                # Timeout cancellation or process loss leaves the expiring claim
                # counted, and a committed receipt always fences late failure.
                await asyncio.to_thread(self._record_acceptance_error, plan['id'], token,
                    {'code':page_error(error).code,'attempt_id':str(uuid4())})
                raise
        # Legacy full-plan callers still work until the first acceptance claim.
        # Drain old writers before rollout. Once claimed, the DB fences stale orders.
        tasks = await asyncio.to_thread(lambda:self.db.table('tasks').select(
            "request_params->'_media_request_v1'->'origin'->'plan_source'->>'item_id' AS item_id"
        ).eq('user_id',self.user_id).eq(
            "request_params->'_media_request_v1'->'origin'->'plan_source'->>'plan_id'",plan['id']).execute().data or [])
        accepted = {task['item_id'] for task in tasks}
        if plan['items'] and {item['item_id'] for item in plan['items']} <= accepted:
            return {'outcome':'replay'}
        return await self._accept_group(plan, None)

    def _record_acceptance_error(self, plan_id, token, error):
        return self.db.rpc('finish_detail_acceptance_error', {
            'p_plan_id':plan_id, 'p_token':token, 'p_error':error}).execute().data

    async def _accept_group(self, plan, token):
        refs=plan['input_snapshot']['resolved_references']
        budget=plan['model_settings']['image_budget']
        resolver=PageImageInputResolver(page_owner(self.db,self.user_id,self.org_id,plan['project_id']))
        await asyncio.to_thread(resolver.verify,refs)
        snapshots=[]
        for item in plan['items']:
            origin={'destination':'detail_project','project_id':plan['project_id'],
                'generation_run_id':plan['generation_run_id'],'actor_user_id':self.user_id,'org_id':self.org_id,
                'workspace_owner_id':self.user_id,'context_scope':'user',
                'plan_source':{'plan_id':plan['id'],'revision':plan['plan_revision'],'item_id':item['item_id'],
                    'request_text_sha256':item['request_text_sha256']}}
            snapshots.append({'item_id':item['item_id'],'snapshot':freeze_image_request(
                {'mode':'image_to_image','prompt':item['request_text'],'aspect_ratio':item['aspect_ratio'],
                 'resolution':plan['target_size']['resolution']},refs,origin=origin,
                 max_requests=budget['max_requests'],max_credits=budget['max_credits'])})
        params = {'p_project_id':plan['project_id'],'p_plan_id':plan['id'],
                  'p_snapshots':snapshots,'p_org_id':self.org_id}
        if token:
            params['p_token'] = token
        rpc = 'accept_claimed_detail_group' if token else 'accept_detail_page_group'
        return await asyncio.to_thread(lambda:self.db.rpc(rpc,params).execute().data)


class DetailPageWorker:
    def __init__(self, db):
        self.db=db
        from services.background_jobs import FairBackgroundJobs
        settings = get_settings()
        self._planning = FairBackgroundJobs('detail-plan', settings.detail_page_planning_concurrency,
                                            admission='detail-plan')
        self._maintenance = FairBackgroundJobs('detail-maintenance',
            settings.detail_page_maintenance_concurrency, settings.detail_page_maintenance_timeout_seconds,
            admission='detail-maintenance')
        self.jobs = self._planning.jobs

    @staticmethod
    def renew(service, plan_id, lease):
        return service.db.rpc('renew_detail_page_plan',{
            'p_plan_id':plan_id,'p_lease_token':lease}).execute().data

    async def close(self):
        # Maintenance can change plan state; stop it before closing planners.
        await self._maintenance.close()
        await self._planning.close()

    async def scan(self):
        from loguru import logger
        organizations = await asyncio.to_thread(lambda: self.db.table('organizations').select('id').execute().data)
        planning, maintenance = [], []
        for org in [None, *[str(row['id']) for row in organizations or []]]:
            try:
                scoped = ScopedDatabaseClient(self.db, DatabaseScope(None, org, DatabaseAccessKind.WORKER))
                projects = await asyncio.to_thread(lambda: scoped.rpc('scan_detail_page_work',
                    {'p_org_id': org, 'p_limit': 20}).execute().data)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning('detail_scan_pending | org={} error_type={}', org, type(error).__name__)
                continue
            for project in projects or []:
                service = None
                try:
                    service = DetailPageGeneration(self.db, project['user_id'], org)
                    run_id = project['run_state']['run_id']
                    plans = await asyncio.to_thread(lambda: service.db.table('ecom_image_plans').select(
                        "id,status,lease_expires_at,generation_run_id,execution_guard"
                    ).eq('generation_run_id', run_id).eq('project_id', project['id']).execute().data or [])
                    owner = (org, project['user_id'])
                    batch = MaintenanceRound(service, project)
                    for plan in plans:
                        if not execution_active(plan):
                            continue
                        if plan['status'] == 'planning' and execution_state(plan) == 'waiting':
                            planning.append((plan['id'], owner, project['id'],
                                lambda service=service, plan=plan: self.run(service, plan)))
                        maintenance.append((plan['id'], owner, project['id'],
                            lambda batch=batch, plan=plan: batch.maintain(self, plan)))
                    if plans and not any(execution_active(plan) for plan in plans):
                        # Keep settlement visible, but never schedule a disabled group.
                        maintenance.append((project['id'], owner, project['id'],
                            lambda service=service, project=project: asyncio.to_thread(self.aggregate, service, project, None)))
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    logger.warning('detail_project_scan_pending | project={} error_type={}',
                        project['id'], type(error).__name__)
                finally:
                    if service is not None:
                        # Rotate discovery even if maintenance fails or remains slow. Fence old runs.
                        try:
                            await asyncio.to_thread(lambda: service.db.table('detail_projects').update({
                                'updated_at': datetime.now(timezone.utc).isoformat()}).eq('id', project['id']).eq(
                                "run_state->>'run_id'", project['run_state']['run_id']).execute())
                        except Exception as error:
                            logger.warning('detail_scan_rotation_pending | project={} error_type={}',
                                project['id'], type(error).__name__)
        self._planning.dispatch(planning)
        self._maintenance.dispatch(maintenance)

    @staticmethod
    def _maintenance_plans(service, project):
        rows = service.db.table('ecom_image_plans').select(
            "id,project_id,generation_run_id,status,row_version,execution_guard,current_stage,"
            f"model_settings,delivery_recovery,{PLAN_PROJECTION},"
            "jsonb_path_query_array(items,'$[*].item_id') AS item_ids"
        ).eq('generation_run_id', project['run_state']['run_id']).eq('project_id', project['id']).execute().data
        return {plan['id']: plan for plan in rows or []}

    async def _maintain_group(self, service, project, plan, tasks):
        from loguru import logger
        try:
            if plan['status'] == 'ready' and not plan.get('recovery_state', {}).get('acceptance_error'):
                accepted = set(latest_tasks(tasks))
                if plan.get('item_ids') and set(plan['item_ids']) <= accepted:
                    if all(task['status'] == 'completed' for task in tasks):
                        return
                else:
                    try:
                        await service.accept(plan)
                    except Exception as error:
                        logger.warning('detail_image_acceptance_pending | plan={} error_type={} db={}',
                            plan['id'], type(error).__name__, acceptance_diagnostics(error))
            if plan['id'] not in self.jobs:
                await DetailDeliveryRecovery(service).advance(plan, project, tasks)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('detail_delivery_recovery_pending | plan={} error_type={}', plan['id'], type(error).__name__)

    @staticmethod
    def aggregate(service, project, plans):
        # Serialize with resume/accept/publication. A run fence alone cannot
        # protect manual recovery inside the same run from a stale projection.
        run_id = project['run_state']['run_id']
        scope = DatabaseScope(service.user_id, service.org_id, DatabaseAccessKind.WORKER)
        with service.db.pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            cur.execute(SET_DATABASE_SCOPE_SQL, scope.settings)
            cur.execute("""SELECT id,status,run_state,title FROM public.detail_projects WHERE id=%s AND user_id=%s
                AND org_id IS NOT DISTINCT FROM %s AND run_state->>'run_id'=%s
                AND status IN ('analyzing','plan_ready','generating') FOR UPDATE""",
                (project['id'], service.user_id, service.org_id, run_id))
            current = cur.fetchone()
            current = _serialize_row(current) if current else None
            if not current:
                return
            cur.execute(f"""SELECT id,image_count,status,current_stage,lease_expires_at,model_settings,execution_guard,delivery_recovery,
                {PLAN_PROJECTION},jsonb_path_query_array(items,'$[*].item_id') AS item_ids,
                stage_outputs->'1'->'product'->>'name' AS product_name
                FROM public.ecom_image_plans WHERE project_id=%s
                AND user_id=%s AND org_id IS NOT DISTINCT FROM %s AND generation_run_id=%s""",
                (current['id'], service.user_id, service.org_id, run_id))
            current_plans = [_serialize_row(row) for row in cur.fetchall()]
            if not current_plans:
                return
            tasks = latest_run_tasks(cur, service, current['id'], run_id)
            updates = DetailPageWorker._aggregate_updates(current, current_plans, tasks)
            if current['status'] == updates['status'] and 'title' not in updates:
                return
            if 'title' in updates:
                cur.execute("""UPDATE public.detail_projects SET status=%s,updated_at=%s,title=%s
                    WHERE id=%s""", (updates['status'], updates['updated_at'], updates['title'], current['id']))
            else:
                cur.execute("UPDATE public.detail_projects SET status=%s,updated_at=%s WHERE id=%s",
                    (updates['status'], updates['updated_at'], current['id']))

    @staticmethod
    def _aggregate_updates(project, plans, tasks):
        latest=latest_tasks(tasks)
        expected=sum(plan['image_count'] for plan in plans)
        recovering=any((recovery_projection(plan,project,[task for task in tasks if
            task['request_params']['_media_request_v1']['origin']['plan_source']['plan_id']==plan['id']]) or {}).get('status')=='waiting'
            for plan in plans)
        accepted_items = {(task['request_params']['_media_request_v1']['origin']['plan_source']['plan_id'],
            task['request_params']['_media_request_v1']['origin']['plan_source']['item_id']) for task in latest.values()}
        active = [plan for plan in plans if execution_active(plan)]
        pending_acceptance = any(plan['status'] == 'ready'
            and not plan.get('recovery_state', {}).get('acceptance_error')
            and any((plan['id'], item_id) not in accepted_items
                    for item_id in plan.get('item_ids', [i['item_id'] for i in plan.get('items', [])]))
            for plan in active)
        if any(execution_state(p) == 'running' for p in plans):
            # Pausing forbids new permissions but a committed reservation still
            # owns its existing lease and must be able to record the receipt.
            status='analyzing'
        elif recovering:
            status='analyzing' if any(plan['status']!='ready' for plan in active) else 'generating'
        elif pending_acceptance:
            # A sibling may still be waiting for a maintenance slot. Keep it
            # discoverable until all of its items have durable image tasks.
            status='analyzing' if any(plan['status']=='planning' for plan in active) else 'generating' if tasks else 'plan_ready'
        elif len(latest)==expected and all(t['status'] in ('completed','failed','cancelled') for t in latest.values()):
            status='completed' if all(t['status']=='completed' for t in latest.values()) else 'failed'
        elif any(p['status']=='planning' for p in active): status='analyzing'
        elif len(active) != len(plans) or any(p['status'] in ('failed','cancelled','needs_input','insufficient') or p.get('recovery_state',{}).get('acceptance_error') for p in plans):
            # Already accepted image work must settle even when another group failed.
            status='generating' if any(t['status'] not in ('completed','failed','cancelled') for t in latest.values()) else 'failed'
        else: status='generating' if tasks else 'plan_ready'
        updates={'status':status,'updated_at':datetime.now(timezone.utc).isoformat()}
        if not project.get('title'):
            for plan in plans:
                stage=plan.get('stage_outputs',{}).get('1')
                name=plan.get('product_name') or (stage.get('product',{}).get('name') if isinstance(stage,dict) else None)
                if isinstance(name,str) and name.strip():
                    updates['title']=name.strip()[:120]
                    break
        return updates

    async def run(self, service, row):
        if 'input_snapshot' not in row:
            rows = await asyncio.to_thread(lambda: service.db.table('ecom_image_plans').select(
                'id,project_id,generation_run_id,row_version,plan_revision,parent_task_id,current_stage,input_snapshot,'
                f'model_settings,execution_guard,prompt_versions,{PLAN_PROJECTION}'
            ).eq('id', row['id']).eq('generation_run_id', row['generation_run_id']).eq('status', 'planning').execute().data)
            if not rows or not execution_active(rows[0]):
                return
            row = rows[0]
        try:
            frozen, remaining, refs, messages = self._planning_inputs(row)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            await asyncio.to_thread(self._fail_preparation, service, row, 'DETAIL_PLAN_SNAPSHOT_INVALID')
            return
        try:
            bodies, schema = plan_resources(row)
        except ValueError as error:
            if str(error) not in {'PLANNER_RESOURCE_VERSION_MISMATCH', 'PLANNER_SCHEMA_VERSION_MISMATCH',
                                  'PLANNER_INTEGRATION_REFERENCE_VERSION_MISMATCH', 'PLANNER_RESOURCE_FRONTMATTER_INVALID',
                                  'ECOM_IMAGE_PLAN_ARGUMENTS_INVALID'}:
                raise
            await asyncio.to_thread(self._fail_preparation, service, row, 'PLANNER_RESOURCE_VERSION_MISMATCH')
            return
        owner=page_owner(service.db,service.user_id,service.org_id,row['project_id'])
        owner.task_id=row['id']
        owner.cancellation_event=asyncio.Event()
        owner.execution_budget=PlannerStreamBudget(None,remaining+5)
        planner=EcommerceImagePlanner(owner,execution_profile=frozen)
        resolver=PageImageInputResolver(owner)
        try:
            urls=[]
            # Core owns the claim. Renewal retains its exact token and never resets attempt deadlines.
            async def heartbeat():
                while True:
                    await asyncio.sleep(30)
                    lease=getattr(planner,'active_lease',None)
                    if not lease: return
                    try:
                        renewed=await asyncio.to_thread(self.renew,service,row['id'],lease)
                    except Exception:
                        owner.cancellation_event.set()
                        raise
                    if not renewed:
                        owner.cancellation_event.set()
                        return
            renewal=asyncio.create_task(heartbeat())
            async with AsyncExitStack() as media_stack:
                async def preflight():
                    from services.agent.image.analysis_media import prepare_analysis_media
                    prepared=await media_stack.enter_async_context(prepare_analysis_media(refs,resolver,
                        model=frozen.ecom_image_planning_model,
                        transport=getattr(frozen,'ecom_analysis_transport','cdn'),
                        deadline=time.monotonic()+owner.execution_budget.remaining,
                        memory_mb=getattr(frozen,'ecom_analysis_memory_mb',384),api_key=get_settings().kie_api_key))
                    urls.extend(prepared)
                try: await planner.execute(row,refs,urls,messages,schema,bodies,preflight=preflight)
                finally:
                    urls.clear()
                    renewal.cancel()
                    with suppress(asyncio.CancelledError): await renewal
        except asyncio.CancelledError: raise
        except Exception as error:
            from loguru import logger
            logger.warning('detail_planning_failed | plan={} error_type={}',row['id'],type(error).__name__)

    @staticmethod
    def _planning_inputs(row):
        # Only parse the frozen snapshot here. A transient I/O failure must
        # never be reclassified as invalid user data.
        frozen = SimpleNamespace(**row['model_settings']['profile'])
        remaining = frozen.wall_seconds
        snapshot = row['input_snapshot']
        refs, messages = snapshot['resolved_references'], snapshot['messages']
        if (not isinstance(remaining, (int, float)) or remaining <= 0
                or not isinstance(row['prompt_versions'], dict)
                or any(not isinstance(row['prompt_versions'].get(key), (str, type(None)))
                       for key in ('stage_three_delivery_version','prompt_profile'))
                or snapshot['task_type'] not in ('main_images','detail_page')
                or not isinstance(refs, list) or not isinstance(messages, list)
                or not all(isinstance(item, dict) for item in refs + messages)):
            raise ValueError('DETAIL_PLAN_SNAPSHOT_INVALID')
        deadline = row.get('recovery_state', {}).get('deadline')
        if deadline:
            remaining = min(remaining, max(0, (datetime.fromisoformat(deadline.replace('Z', '+00:00'))
                                               - datetime.now(timezone.utc)).total_seconds()))
        return frozen, remaining, refs, messages

    @staticmethod
    def _fail_preparation(service, row, code):
        # A worker can discover a bad snapshot before the planner has enough
        # inputs to run its normal claim. Reuse that claim in a short transaction.
        scope = DatabaseScope(service.user_id, service.org_id, DatabaseAccessKind.RUNTIME)
        with service.db.pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(SET_DATABASE_SCOPE_SQL, scope.settings)
            cur.execute("""SELECT 1 FROM public.lock_ecom_format_plan(%s) p
                WHERE p.status='planning' AND p.row_version=%s AND p.generation_run_id=%s
                AND p.execution_guard=%s AND p.input_snapshot=%s AND p.model_settings=%s
                AND p.prompt_versions=%s""", (row['id'],row['row_version'],row['generation_run_id'],
                    Jsonb(row['execution_guard']),Jsonb(row['input_snapshot']),Jsonb(row['model_settings']),
                    Jsonb(row['prompt_versions'])))
            if not cur.fetchone():
                return
            lease = uuid4()
            cur.execute('SELECT public.claim_ecom_image_plan(%s,NULL,%s,600) AS claim', (row['id'], lease))
            claim = cur.fetchone()["claim"]
            if not claim['claimed']:
                return
            cur.execute("SELECT public.fail_ecom_plan(%s,%s,%s,'failed',%s)",
                        (row['id'], lease, claim['current_stage'], Jsonb({'code':code,'category':'business'})))
            cur.execute("""UPDATE public.ecom_image_plans SET execution_guard=execution_guard||
                        jsonb_build_object('state','manual','reason',%s::text,
                            'epoch',COALESCE((execution_guard->>'epoch')::bigint,0)+1)
                        WHERE id=%s""", (code, row['id']))
