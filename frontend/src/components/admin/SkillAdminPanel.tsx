import { scopeError } from '../../services/skillScope';
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiRequestError } from '../../services/api';
import {
  createManagedSkill, deleteManagedSkill, getManagedSkill, importSkillAttachment, listManagedSkills, readSkillRevision, saveSkillDraft, transitionSkill,
  type DraftContent, type SkillAction, type SkillAdminItem, type SkillDetail, type SkillOwner, type SkillState,
} from '../../services/skillAdmin';
import { Button } from '../ui/Button';
import { Input } from '../ui/Input';
import { Dialog, DialogFooter } from '../primitives/Dialog';
import { SkillLibrary, type SkillLibraryScope } from './skills/SkillLibrary';
import { SkillWorkspace, type RevisionContent } from './skills/SkillWorkspace';
import { PlatformSkillRequestQueue } from './skills/PlatformSkillRequestQueue';
import { detailState, emptyContent, stateLabels, type SkillNavigationState } from './skills/presentation';
import { uploadMessages, validateUploadedAssets, validateUploadSelection } from './skills/attachmentUploads';
import './skills/skill-admin.css';

function errorMessage(error: unknown): string {
  if (error instanceof ApiRequestError) {
    if (uploadMessages[error.code]) return uploadMessages[error.code];
    if (error.status === 409) return '内容已在其他位置修改。未保存的编辑已保留，请复制需要保留的内容，再刷新查看最新版本。';
    if (error.status === 403) return '当前账号没有此范围 Skill 的管理权限。';
    if (error.status === 404) return 'Skill 或版本已不可用，请刷新列表。';
    if (error.status === 503) return 'Skill 服务或受控存储暂不可用，内容已保留，请稍后重试。';
    if (error.status === 422) {
      if (error.code === 'SKILL_TEMPLATE_VARIABLE_UNDECLARED') return '正文或模板中的动态信息尚未配置。请查看操作说明上方的提示，点击“启用这些信息”或修正无法识别的内容。';
      if (error.code === 'SKILL_TEMPLATE_VARIABLE_FORBIDDEN') return '正文或模板中有无法识别的占位符，请删除后通过“插入动态信息”重新选择。';
      if (error.code === 'SKILL_ASSET_REFERENCE_INVALID' || error.code === 'SKILL_ASSET_NOT_DECLARED') return '操作说明中的附件引用无效。请移除失效的引用，再在对应附件中点击“在操作说明中引用”。';
      return '请检查用途说明、正文、附件、高级设置及当前审核状态。';
    }
  }
  return '操作未完成，内容已保留，请重试；若结果不确定，请先刷新确认状态。';
}
const confirmations = {
  publish: ['发布新版本？', '审核通过的内容将保存为不可变版本。后续新的解析与激活将使用新版本，已经激活的任务继续使用原版本。', '确认发布'],
  reject: ['退回修改？', '内容将转回草稿，组织管理员可以继续编辑；再次发布前需要重新审核。', '退回草稿'],
  deprecate: ['废弃这项 Skill？', '废弃后会阻止新的解析和激活。已经激活的任务仍可使用原版本恢复。此 Skill 将不能继续编辑或发布，没有直接恢复入口。', '确认废弃'],
  disable: ['停用这项 Skill？', '停用后将阻止新的解析、激活和已有任务的恢复。内容与版本会保留，可在详情页解除停用，恢复停用前的状态。', '确认停用'],
  enable: ['解除停用？', '将恢复停用前的状态和原有版本，内容不会变更。解除停用不会撤销废弃：停用前已废弃的 Skill 仍为已废弃，仅允许已有任务恢复。草稿仍需审核发布，已撤销的授权不会恢复。', '确认解除停用'],
  delete: ['删除这项 Skill？', '删除后将从 Skill 库移除，不能再编辑、发布或调用。历史版本、NAS 正文和审计记录仍保留，唯一标识不能复用。系统会再次检查任务依赖，有未结束的引用时不会删除。', '确认删除'],
  leave: ['放弃未保存的修改？', '当前修改尚未保存。继续操作会放弃这些修改，保留上次保存的草稿。', '放弃修改并继续'],
} as const;
type Confirmation = keyof typeof confirmations;

export default function SkillAdminPanel({ orgId, availableScopes, onNavigationStateChange }: {
  orgId?: string; availableScopes: SkillLibraryScope[]; onNavigationStateChange?: (state: SkillNavigationState) => void;
}) {
  const [items, setItems] = useState<SkillAdminItem[]>([]);
  const [detail, setDetail] = useState<SkillDetail | null>(null);
  const [content, setContent] = useState<DraftContent>(emptyContent);
  const [scope, setScope] = useState<SkillLibraryScope>(availableScopes.includes('org') ? 'org' : 'personal');
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState<SkillState | ''>('');
  const [tab, setTab] = useState<'content' | 'history'>('content');
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [listFailed, setListFailed] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [dirty, setDirty] = useState(false);
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);
  const [creating, setCreating] = useState(false);
  const [newKey, setNewKey] = useState('');
  const [newName, setNewName] = useState('');
  const [revisionContent, setRevisionContent] = useState<RevisionContent | null>(null);
  const [reading, setReading] = useState(false);
  const [readFailed, setReadFailed] = useState(false);
  const [readTarget, setReadTarget] = useState<string | null>(null);
  const generation = useRef(0), readGeneration = useRef(0), busyRef = useRef(false);
  const detailOwnerKey = useRef<string | null>(null);
  const pendingLeave = useRef<(() => void) | null>(null);
  const ownerFor = useCallback((value = scope): SkillOwner => value === 'org'
    ? { kind: 'org', orgId: orgId || '' } : { kind: value }, [scope, orgId]);
  const ownerKey = scope === 'org' ? `org:${orgId || ''}` : scope;

  useEffect(() => {
    const token = ++generation.current;
    detailOwnerKey.current = null;
    busyRef.current = false;
    setItems([]); setDetail(null); setContent(emptyContent()); setLoading(true); setListFailed(false);
    setError(''); setNotice(''); setDirty(false); setBusy(false); setConfirmation(null); setCreating(false);
    setNewKey(''); setNewName(''); setQuery(''); setFilter(''); setTab('content');
    setReadTarget(null); setRevisionContent(null); setReading(false); setReadFailed(false);
    pendingLeave.current = null;
    listManagedSkills(ownerFor()).then(rows => {
      if (token === generation.current) setItems(rows);
    }).catch(e => {
      if (token === generation.current) { setError(errorMessage(e)); setListFailed(true); }
    }).finally(() => { if (token === generation.current) setLoading(false); });
    return () => { generation.current = token + 1; };
  }, [ownerKey, ownerFor]);

  useEffect(() => {
    onNavigationStateChange?.({ dirty, busy });
    const beforeUnload = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ''; };
    if (dirty || busy) window.addEventListener('beforeunload', beforeUnload);
    return () => window.removeEventListener('beforeunload', beforeUnload);
  }, [dirty, busy, onNavigationStateChange]);
  useEffect(() => () => onNavigationStateChange?.({ dirty: false, busy: false }), [onNavigationStateChange]);

  useEffect(() => {
    const token = generation.current, readToken = ++readGeneration.current;
    let cancelled = false;
    setRevisionContent(null); setReadFailed(false);
    if (!detail || !readTarget || detailOwnerKey.current !== ownerKey) { setReading(false); return; }
    setReading(true);
    readSkillRevision(ownerFor(), detail.package_id, readTarget).then(value => {
      if (!cancelled && token === generation.current && readToken === readGeneration.current) setRevisionContent({ revision: readTarget, content: value });
    }).catch(e => {
      if (!cancelled && token === generation.current && readToken === readGeneration.current) { setError(errorMessage(e)); setReadFailed(true); }
    }).finally(() => { if (!cancelled && token === generation.current && readToken === readGeneration.current) setReading(false); });
    return () => { cancelled = true; };
  }, [ownerKey, ownerFor, detail, readTarget]);

  function defaultRevision(value: SkillDetail) {
    const status = detailState(value);
    return value.draft && (status === 'draft' || status === 'in_review') ? null : value.revisions[0]?.revision ?? null;
  }
  function show(value: SkillDetail) {
    readGeneration.current++;
    detailOwnerKey.current = ownerKey;
    setDetail(value); setContent(value.draft?.content ?? emptyContent()); setDirty(false);
    setTab('content'); setConfirmation(null); setRevisionContent(null); setReadFailed(false);
    const target = defaultRevision(value);
    setReadTarget(target); setReading(!!target);
  }
  async function perform(work: (token: number) => Promise<void>) {
    if (busyRef.current) return;
    const token = generation.current;
    busyRef.current = true; setBusy(true); setError(''); setNotice('');
    try { await work(token); }
    catch (e) { if (token === generation.current) setError(errorMessage(e)); }
    finally { if (token === generation.current) { busyRef.current = false; setBusy(false); } }
  }
  async function refreshList(token: number, afterWrite = false) {
    try {
      const rows = await listManagedSkills(ownerFor());
      if (token === generation.current) { setItems(rows); setListFailed(false); }
    } catch (e) {
      if (token === generation.current) { setListFailed(true); setError(`${afterWrite ? '操作已完成，但列表刷新失败。' : ''}${errorMessage(e)}`); }
    }
  }
  function upload(files: File[]) {
    if (!detail?.editable || detail.draft?.status !== 'draft') return;
    void perform(async token => {
      const assets = [...(content.assets || [])];
      validateUploadSelection(files, assets);
      for (const file of files) {
        const imported = await importSkillAttachment(ownerFor(), file);
        if (token !== generation.current) return;
        assets.push(imported);
        validateUploadedAssets(assets);
      }
      setContent({ ...content, assets }); setDirty(true);
      setNotice(`已添加 ${files.length} 份附件，请保存草稿。需要 Skill 使用时，点击附件旁的“在操作说明中引用”。`);
    });
  }
  function select(id: string) {
    void perform(async token => {
      const value = await getManagedSkill(ownerFor(), id);
      if (token === generation.current) show(value);
    });
  }
  function requestLeave(action: () => void) {
    if (busyRef.current) return;
    if (dirty) { pendingLeave.current = action; setConfirmation('leave'); }
    else action();
  }
  function back() {
    requestLeave(() => { readGeneration.current++; setDetail(null); setReadTarget(null); setRevisionContent(null); setDirty(false); setError(''); setNotice(''); });
  }
  function changeTab(value: 'content' | 'history') {
    if (!detail || value === tab) return;
    readGeneration.current++;
    const target = value === 'content' ? defaultRevision(detail) : null;
    setTab(value); setReadTarget(target); setRevisionContent(null); setReading(!!target); setReadFailed(false);
  }
  function action(value: SkillAction) {
    if (value in confirmations) { setError(''); setConfirmation(value as Confirmation); return; }
    void transition(value);
  }
  async function transition(value: SkillAction) {
    if (!detail) return;
    await perform(async token => {
      const next = await transitionSkill(ownerFor(), detail.package_id, detail.draft?.version ?? 0, value);
      if (token !== generation.current) return;
      show(next);
      const status = detailState(next);
      const label = status === 'in_review' && next.draft?.approved_by ? '审核通过' : stateLabels[status];
      const messages: Partial<Record<SkillAction, string>> = {
        publish: '发布成功，新版本已可用。', start_draft: '修订草稿已创建，原版本保持不变。',
        publish_private: '个人 Skill 已发布，仅你自己可见和使用。',
        disable: '已停用，新的使用和已有任务恢复均已停止。',
        deprecate: '已废弃，新的使用已停止，已有任务仍可恢复。',
        enable: `已解除停用，当前状态：${label}。${status === 'deprecated' ? '仍禁止新的使用，已有任务可恢复。' : ''}`,
      };
      setNotice(messages[value] ?? '状态已更新。');
      await refreshList(token, true);
    });
  }
  function remove() {
    if (!detail?.draft) return;
    void perform(async token => {
      try {
        await deleteManagedSkill(ownerFor(), detail.package_id, detail.draft!.version);
      } catch (e) {
        if (token !== generation.current) return;
        setError(e instanceof ApiRequestError && e.status === 409
          ? '删除未完成：状态或任务依赖已变化。请取消并重新检查，确认安全后再删除。'
          : errorMessage(e));
        return;
      }
      if (token !== generation.current) return;
      readGeneration.current++; setConfirmation(null); setDetail(null); setReadTarget(null); setRevisionContent(null);
      setItems(rows => rows.filter(row => row.package_id !== detail.package_id));
      setNotice('已从 Skill 库删除，历史版本和审计记录仍保留。');
      await refreshList(token, true);
    });
  }
  function save(submit = false) {
    if (!detail?.draft) return;
    const invalid = scopeError(content.catalog_metadata);
    if (invalid) { setError(invalid); return; }
    if (submit && (!content.body.trim() || !content.description.trim())) {
      setError(scope === 'personal' ? '请先填写用途说明和操作说明，再发布个人 Skill。' : '请先填写用途说明和操作说明，再提交审核。');
      return;
    }
    void perform(async token => {
      let current = detail;
      if (dirty) {
        const name = content.catalog_metadata.name;
        current = await saveSkillDraft(ownerFor(), detail.package_id, detail.draft!.version, { ...content,
          catalog_metadata: { ...content.catalog_metadata, ...(typeof name === 'string' ? { name: name.trim() || null } : {}) } });
        if (token !== generation.current) return;
        show(current); setNotice('草稿已保存。');
      }
      if (submit) {
        try {
          const next = await transitionSkill(ownerFor(), current.package_id, current.draft!.version,
            scope === 'personal' ? 'publish_private' : 'submit');
          if (token !== generation.current) return;
          show(next); setNotice('已提交审核，内容已锁定。');
        } catch (e) {
          if (token !== generation.current) return;
          setNotice('');
          const verb = scope === 'personal' ? '发布个人 Skill' : '提交审核';
          setError(`${dirty ? `草稿已保存，但${verb}失败。` : `${verb}失败。`}${errorMessage(e)}`);
        }
      }
      if (token === generation.current) await refreshList(token, true);
    });
  }
  function create() {
    if (!newName.trim()) { setError('请填写 Skill 名称。'); return; }
    void perform(async token => {
      let created: { package_id: string };
      try {
        created = await createManagedSkill(ownerFor(), newKey, { description: '', body: `# ${newName.trim()}\n\n## 使用场景\n\n## 执行步骤\n\n## 输出要求\n`, catalog_metadata: { name: newName.trim(), tool_scope: { mode: 'inherit' }, required_capabilities: [] } });
      } catch (e) {
        if (token === generation.current) setError(e instanceof ApiRequestError && e.status === 409 ? '该标识已存在，请换一个标识。' : errorMessage(e));
        return;
      }
      if (token !== generation.current) return;
      setCreating(false); setNewKey(''); setNewName(''); setQuery(''); setFilter('');
      setNotice('草稿已创建。');
      await refreshList(token, true);
      if (token !== generation.current) return;
      try {
        const next = await getManagedSkill(ownerFor(), created.package_id);
        if (token === generation.current) show(next);
      } catch (e) { if (token === generation.current) setError(`草稿已创建，但详情加载失败，请从列表重新打开。${errorMessage(e)}`); }
    });
  }
  const modalOpen = !!confirmation || creating;
  const confirmationCopy = confirmation === 'deprecate' && detail && detailState(detail) === 'disabled'
    ? ['废弃已停用的 Skill？', '废弃后仍禁止新的使用，但将重新允许此前已激活的旧任务恢复。此操作不会恢复为已发布，废弃后只保留查看和安全删除。', '确认废弃']
    : confirmation ? confirmations[confirmation] : null;
  return <section aria-label="Skill 管理" className="skill-admin-theme py-3 text-[var(--s-text-primary)]">
    {error && !modalOpen && <p role="alert" className="mb-4 rounded-md bg-[var(--s-error-soft)] px-4 py-3 text-sm text-[var(--s-error)]">{error}</p>}
    {notice && <p role="status" className="mb-4 rounded-md bg-[var(--s-success-soft)] px-4 py-3 text-sm text-[var(--s-success)]">{notice}</p>}
    {detail ? <SkillWorkspace owner={ownerFor()} onDelete={() => { setError(''); setConfirmation('delete'); }} detail={detail} content={content} dirty={dirty} busy={busy} tab={tab} revisionContent={revisionContent} reading={reading} readFailed={readFailed}
      onTab={changeTab} onUpload={upload} onChange={value => { setContent(value); setDirty(true); setError(''); setNotice(''); }} onBack={back} onRefresh={() => requestLeave(() => select(detail.package_id))}
      onSave={() => save()} onSubmit={() => save(true)} onAction={action} onRevision={revision => {
        if (revision === readTarget && !readFailed) return;
        setError(''); setRevisionContent(null); setReading(true); setReadTarget(revision);
        if (revision === readTarget) setDetail({ ...detail });
      }}
      onRetry={() => { setError(''); setDetail({ ...detail }); }} />
      : <>
        {scope === 'platform' && <PlatformSkillRequestQueue onResolved={() => { void perform(token => refreshList(token, true)); }} />}
        <SkillLibrary items={items} loading={loading} failed={listFailed} busy={busy} scope={scope} query={query} filter={filter} availableScopes={availableScopes}
        onScope={value => { setScope(value); setQuery(''); setFilter(''); }} onQuery={setQuery} onFilter={setFilter}
        onCreate={() => { setError(''); setCreating(true); }} onOpen={select} onRefresh={() => { void perform(token => refreshList(token)); }} />
      </>}
    <Dialog className="skill-admin-theme" open={creating} onOpenChange={value => { if (!busy) { setCreating(value); setError(''); } }} title={`新建${scope === 'personal' ? '个人' : scope === 'org' ? '组织' : '平台'} Skill`}
      description={scope === 'personal' ? '从个人草稿开始，发布后仅自己可见和使用。' : scope === 'org' ? '从组织草稿开始，审核发布后供组织使用。' : '从平台草稿开始，审核发布后按平台配置开放使用。'} closeOnEscape={!busy} closeOnOutsideClick={!busy} showClose={!busy}>
      <form className="mt-5 space-y-4" onSubmit={e => { e.preventDefault(); create(); }}>
        <Input label="名称" value={newName} maxLength={200} required disabled={busy} placeholder="例如：订单日报" onChange={e => setNewName(e.target.value)} />
        <Input label="唯一标识" value={newKey} maxLength={64} pattern="[a-z][a-z0-9_-]{0,63}" required disabled={busy} placeholder="例如：order-report" onChange={e => setNewKey(e.target.value)} />
        <p className="text-xs text-[var(--s-text-tertiary)]">以小写字母开头，可包含数字、短横线或下划线。创建后不可修改。</p>
        {error && <p role="alert" className="text-sm text-[var(--s-error)]">{error}</p>}
        <DialogFooter><Button type="button" variant="secondary" disabled={busy} onClick={() => { setCreating(false); setError(''); }}>取消</Button><Button type="submit" loading={busy}>创建草稿</Button></DialogFooter>
      </form>
    </Dialog>
    <Dialog className="skill-admin-theme" open={!!confirmation} onOpenChange={value => { if (!value && !busy) { setConfirmation(null); setError(''); pendingLeave.current = null; } }}
      title={confirmationCopy?.[0] ?? ''} description={confirmationCopy?.[1] ?? ''}
      closeOnEscape={!busy} closeOnOutsideClick={!busy} showClose={!busy}>
      {error && <p role="alert" className="mt-3 text-sm text-[var(--s-error)]">{error}</p>}
      <DialogFooter><Button variant="secondary" disabled={busy} onClick={() => { setConfirmation(null); setError(''); pendingLeave.current = null; }}>{confirmation === 'leave' ? '继续编辑' : '取消'}</Button>
        <Button variant={confirmation === 'deprecate' || confirmation === 'disable' || confirmation === 'delete' || confirmation === 'leave' ? 'danger' : 'accent'} loading={busy} onClick={() => {
          if (!confirmation) return;
          if (confirmation === 'leave') { const pending = pendingLeave.current; setConfirmation(null); pendingLeave.current = null; pending?.(); }
          else if (confirmation === 'delete') remove();
          else void transition(confirmation);
        }}>{confirmationCopy?.[2] ?? '确认'}</Button></DialogFooter>
    </Dialog>
  </section>;
}
