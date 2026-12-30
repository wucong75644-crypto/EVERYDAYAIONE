import { useRef, useState } from 'react';
import { useAuthStore } from '../../stores/useAuthStore';
import type { Change, Installation } from '../../services/managedMcp';
import McpRetry from './McpRetry';
import { recoveryState, useManagedMcp } from './useManagedMcp';

const button = 'rounded-lg border border-border-default px-3 py-2 hover:bg-hover disabled:opacity-50 disabled:cursor-not-allowed';
const primary = button + ' bg-accent text-text-on-accent hover:bg-accent-hover';
const health = { connected: '连接正常', error: '连接异常', checking: '检查中', untested: '未测试' };
const labels = { install:'安装', rotate:'授权或轮换', probe:'测试连接', discover:'发现工具',
  approve:'更新批准范围', enable:'启用', disable:'停用', revoke:'撤销凭证', uninstall:'卸载' };

export default function ManagedMcpSection({ orgId }: { orgId: string }) {
  const userId = useAuthStore(s => s.user?.id);
  const org = useAuthStore(s => s.currentOrgId);
  if (!userId || orgId !== org) return null;
  return <Management key={JSON.stringify([userId, orgId])} userId={userId} orgId={orgId} />;
}

function Management({ userId, orgId }: { userId: string; orgId: string }) {
  const { catalog, previous, tickets, active, notice, error, submit, lookup, reset, refresh, retry, verifiedEmpty, blocks } = useManagedMcp(userId, orgId);
  const removed = catalog?.instances.filter(row => row.removed) ?? [];
  const rows = catalog?.instances.filter(row => !row.removed) ?? [];
  return <section aria-label="受管 MCP 服务" className="min-w-0 space-y-3 text-sm [overflow-wrap:anywhere]">
    <header className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-semibold">受管 MCP 服务</h3>
      <button type="button" className={button} onClick={refresh}>刷新列表</button>
    </header>
    <p className="text-xs leading-5 text-text-secondary">连接测试只验证连通性。审核工具并启用服务后，仍需为本人单独开通调用权限。写操作和对应的查单工具都需审核，且每次写入前都要确认。</p>
    <p className="text-xs text-text-secondary">当前组织 {orgId} · 管理员 {userId} · 成员不可调用</p>
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert" className="text-error">{error}</p>}
    {tickets.map(t => {
      const recovery = recoveryState(t, catalog);
      const busy = active.some(a => a.request_id === t.request_id);
      return <div key={t.request_id} className="rounded-lg bg-hover p-3">
        <p role="status">{t.profile_id} · {t.instance_id} · {labels[t.action]} · {busy ? '处理中' : '结果待核实'}</p>
        <p className="my-1 text-xs">请求号 {t.request_id}</p>
        <button type="button" className={button} disabled={busy} onClick={() => lookup(t)}>核对原请求</button>
        {!busy && recovery === 'obsolete' && <p>原操作已不能按旧条件执行，请核对最新配置。仍可按原号查询。</p>}
        {!busy && catalog && verifiedEmpty.includes(t.request_id) && recovery === 'retry' &&
          <McpRetry key={reset} ticket={t} catalog={catalog} label={labels[t.action]} retry={retry} />}
      </div>;
    })}
    {removed.length > 0 && <details className="rounded-lg border border-border-default p-3">
      <summary className="cursor-pointer">已卸载实例（{removed.length}）</summary>
      <p className="my-1 text-xs">重新安装会创建新实例，需重新授权和审核。</p>
      {removed.map(r => <p key={r.instance_id}>{r.profile_id} · {r.instance_id} · 修订 {r.revision}</p>)}
    </details>}
    {catalog && !catalog.available && <p role="status">受管服务未开放或暂不可用。已有实例仍可停用、撤销凭证或卸载。</p>}
    {catalog?.available && catalog.profiles.filter(p => !rows.some(r => r.profile_id === p.profile_id)).map(p =>
      <div key={p.profile_id} className="flex flex-wrap items-center gap-2 rounded-lg border border-border-default p-3">
        <div className="min-w-0 flex-1 basis-48"><strong>{p.label}</strong> · {p.profile_id}
          <p className="text-xs text-text-secondary">配置版本 {p.profile_version}</p></div>
        <button type="button" className={primary} disabled={tickets.some(t => blocks(t) && t.profile_id === p.profile_id && !t.instance_id)}
          onClick={() => submit({ action:'install', profile_id:p.profile_id, profile_version:p.profile_version })}>安装</button>
      </div>)}
    {rows.map(row => {
      const waiting = tickets.filter(t => blocks(t) && t.instance_id === row.instance_id);
      const prior = previous.find(p => p.instance_id === row.instance_id && p.credential_version === row.credential_version);
      return <Instance key={JSON.stringify([row.instance_id, row.revision, reset])} row={row}
        title={catalog?.profiles.find(p => p.profile_id === row.profile_id)?.label}
        prior={prior} locked={!catalog?.available || !row.profile_current || !!waiting.length || row.health === 'checking'}
        pending={waiting.map(t => t.action)} send={change => submit(change, row)} />;
    })}
  </section>;
}

function Instance({ row, prior, title, locked, pending, send }: {
  row: Installation; prior?: Installation; title?: string; locked: boolean;
  pending: Change['action'][]; send: (change: Change) => void;
}) {
  const secret = useRef<HTMLInputElement>(null);
  const [selected, select] = useState(row.approved);
  const [confirm, setConfirm] = useState<'revoke' | 'uninstall' | 'disable'>();
  const approvalChanged = row.approved.length !== selected.length || selected.some(digest => !row.approved.includes(digest));
  const connected = row.health === 'connected';
  const mine = row.credential_mine && row.credential_configured && row.profile_current;
  const checking = row.health === 'checking' || pending.some(a => a === 'probe' || a === 'discover');
  return <article aria-label={row.profile_id} className="min-w-0 space-y-3 rounded-xl border border-border-default bg-surface p-4">
    <div>
      <h4 className="font-semibold">{title || row.profile_id} · {row.profile_id}</h4>
      <p role="status" className="my-1">{row.enabled ? '已启用' : '未启用'} · {health[row.health]} · 修订 {row.revision}</p>
      <p className="text-xs text-text-secondary">实例 {row.instance_id}</p>
      <p className="text-xs text-text-secondary">配置版本 {row.profile_version}</p>
      {!row.profile_current && <p role="alert">原配置已变化或不可用，请核对后卸载并重新安装。</p>}
    </div>
    <p>凭证版本 {row.credential_version} · {!row.credential_configured ? '尚未授权' : mine ? '本人凭证' : row.credential_mine ? '本人凭证已失效' : '其他管理员的凭证'}</p>
    {!locked && <form className="space-y-2" autoComplete="off" onSubmit={event => {
      event.preventDefault();
      const field = secret.current;
      if (!field?.value) return;
      const credential = field.value;
      field.value = '';
      send({ action:'rotate', credential });
    }}>
      {row.credential_configured && <p className="text-xs text-text-secondary">轮换将替换原凭证，停用实例并清除旧批准。</p>}
      <div className="flex flex-wrap gap-2">
        <input ref={secret} type="password" autoComplete="new-password" required maxLength={4096} pattern="[!-~]+"
          aria-label="新凭证" placeholder="输入本人的新凭证" className="min-w-0 flex-1 basis-44 rounded-lg border border-border-default bg-transparent px-3 py-2" />
        <button className={button} type="submit">{row.credential_configured ? '轮换凭证' : '保存凭证'}</button>
      </div>
    </form>}
    {mine && <div className="flex flex-wrap gap-2">
      <button type="button" className={button} disabled={locked} onClick={() => send({action:'probe'})}>测试连接</button>
      <button type="button" className={button} disabled={locked} onClick={() => send({action:'discover'})}>发现工具</button>
    </div>}
    {mine && (row.snapshot_digest || row.tools.length > 0) && <Review row={row} prior={prior} locked={locked || !connected}
      selected={selected} changed={approvalChanged} select={select} send={send} />}
    <div className="flex flex-wrap gap-2">
      {!row.enabled && mine && <button type="button" className={primary}
        disabled={locked || !connected || !row.snapshot_digest || !row.approved.length || approvalChanged}
        onClick={() => send({action:'enable'})}>启用</button>}
      {(['disable','revoke','uninstall'] as const).map(action =>
        <button key={action} type="button" className={button} disabled={pending.includes(action)
          || (action === 'revoke' && !row.credential_configured)} onClick={() => setConfirm(action)}>
          {action === 'disable' && checking ? '停止检查并停用' : labels[action]}
        </button>)}
    </div>
    {confirm && <div className="space-y-2 rounded-lg bg-hover p-3">
      <p>确认{labels[confirm]} {row.profile_id}（{row.instance_id}）？旧批准将失效，已发出的请求无法收回。</p>
      <button type="button" className={button + ' text-error'} onClick={() => {
        setConfirm(undefined); send({ action:confirm });
      }}>确认{labels[confirm]}</button>
      <button type="button" className={button} onClick={() => setConfirm(undefined)}>取消</button>
    </div>}
  </article>;
}

function Review({ row, prior, locked, selected, changed, select, send }: {
  row: Installation; prior?: Installation; locked: boolean; selected: string[]; changed: boolean;
  select: (digests: string[]) => void; send: (change: Change) => void;
}) {
  const digest = row.snapshot_digest;
  return <div className="space-y-2 border-t border-border-default pt-3">
    <h5 className="font-medium">工具审核 · 已批准 {row.approved.length} / {row.tools.length}</h5>
    <p className="text-xs">远端声明不可信，请逐项核对。保存后将替换全部批准范围，取消全部会停用该实例。</p>
    <p className="text-xs text-text-secondary">{digest ? `完整快照 ${digest}` : '历史定义仅供比对，需重新发现。'}</p>
    {prior?.tools.filter(old => !row.tools.some(t => t.remote_name === old.remote_name)).map(old =>
      <p key={old.digest}>已移除 · <bdi>{old.remote_name}</bdi></p>)}
    {row.tools.map(tool => {
      const old = prior?.tools.find(t => t.remote_name === tool.remote_name);
      return <div key={tool.digest} className="min-w-0 rounded-lg bg-hover p-3">
        <label className="flex items-start gap-2">
          <input type="checkbox" disabled={locked || !digest} checked={selected.includes(tool.digest)}
            onChange={e => select(e.target.checked ? [...selected, tool.digest] : selected.filter(d => d !== tool.digest))} />
          <span><bdi>{tool.remote_name}</bdi> · {row.approved.includes(tool.digest) ? '已批准' : '未批准'}
            {prior && (old ? old.digest === tool.digest ? ' · 未变化' : ' · 已变更' : ' · 新增')}</span>
        </label>
        <p className="text-xs">平台名称 {tool.name}</p>
        <p className="text-xs">定义摘要 {tool.digest}</p>
        <details><summary className="cursor-pointer">查看说明、输入输出、注解与示例</summary>
          {old && old.digest !== tool.digest && <><p>原定义</p><pre className="whitespace-pre-wrap text-xs">{JSON.stringify(old,null,2)}</pre></>}
          <p>当前定义</p><pre className="whitespace-pre-wrap text-xs">{JSON.stringify(tool,null,2)}</pre>
        </details>
      </div>;
    })}
    <button type="button" className={button} disabled={locked || !digest || !changed}
      onClick={() => digest && send({ action:'approve', snapshot_digest:digest, digests:selected })}>保存批准范围</button>
  </div>;
}
