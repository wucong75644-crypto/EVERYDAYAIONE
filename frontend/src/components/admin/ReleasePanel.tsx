import { useEffect, useRef, useState } from 'react';
import { Plus, RefreshCw } from 'lucide-react';
import {
  changeRelease, createRelease, listReleases, shaPattern, uploadRelease, validVersion,
  type Release, type ReleaseAction, type ReleaseHistory,
} from '../../services/xiaolanReleases';
import { formatFileSize } from '../../utils/fileUtils';
import { Badge } from '../ui/Badge';
import { Button } from '../ui/Button';
import { Input, inputVariants } from '../ui/Input';

const statusNames = {
  draft: '草稿', uploading: '上传中', uploaded: '已上传', pending: '待审批',
  approved: '已批准', published: '已发布', withdrawn: '已撤回', superseded: '已替换',
};
const actions: Record<string, string> = {
  digest_failed: '安装包摘要不匹配', create: '创建草稿', edit: '保存说明', upload: '上传安装包', submit: '提交审批',
  approve: '批准版本', publish: '正式发布', withdraw: '撤回版本', renew: '目录续签',
};
const channelNames = { withdrawn: '未分发', published: '正在分发', unavailable: '目录不可用' };
const card = 'min-w-0 rounded-xl border border-[var(--s-border-default)] bg-[var(--s-bg-primary)] p-5';
const muted = 'text-sm text-[var(--s-text-secondary)]';
const timestamp = (ms: number) => new Date(ms).toLocaleString('zh-CN', { hour12: false });
type Run = (job: (signal: AbortSignal) => Promise<unknown>, version: string) => void;

function Notes({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  return <label className="block">更新说明
    <textarea maxLength={12000} rows={4} className={inputVariants({ className: 'mt-1.5' })}
      value={value} onChange={e => onChange(e.target.value)} placeholder="说明本次更新的内容和注意事项" />
  </label>;
}

function Draft({ run }: { run: Run }) {
  const [version, setVersion] = useState('');
  const [notes, setNotes] = useState('');
  return <div className="space-y-4">
    <h3 className="text-lg font-semibold">新建草稿</h3>
    <Input label="版本号" placeholder="例如 0.1.1" value={version} onChange={e => setVersion(e.target.value)}
      error={version && !validVersion(version) ? '请填写三段数字，每段 0 至 65535，不含多余的前导零' : undefined} />
    <Notes value={notes} onChange={setNotes} />
    <Button disabled={!validVersion(version) || !notes.trim()}
      onClick={() => run(() => createRelease(version, notes), version)}>创建草稿</Button>
  </div>;
}

function Upload({ row, run }: { row: Release; run: Run }) {
  const [file, setFile] = useState<File>();
  const [digest, setDigest] = useState('');
  const [progress, setProgress] = useState(row.uploadedBytes ?? 0);
  const name = `EverydayAi-${row.version}-win32-x64.exe`;
  return <div className="space-y-3">
    <p className={muted}>请选择经过 Windows 签名验证的最终文件（不超过 2 GiB）</p>
    <p className="break-all font-mono">{name}</p>
    <Input aria-label="选择安装包" type="file" accept=".exe" onChange={e => setFile(e.target.files?.[0])}
      error={file && file.name !== name ? '安装包文件名不匹配' : undefined} />
    <Input label="签名工具输出的 SHA-256" value={digest} onChange={e => setDigest(e.target.value.trim())}
      error={digest && !shaPattern.test(digest) ? '需要 64 位小写十六进制摘要' : undefined} />
    {progress > 0 && <div aria-live="polite">已接收 {formatFileSize(progress)}
      {file && <progress className="ml-3" aria-label="上传进度" value={progress} max={file.size} />}
    </div>}
    <Button disabled={file?.name !== name || !shaPattern.test(digest)}
      onClick={() => file && run(signal => uploadRelease(row, file, digest, signal, setProgress), row.version)}>
      {row.uploadedBytes ? '继续上传' : '上传安装包'}
    </Button>
  </div>;
}

function SignedAction({ row, run, signerReady }: { row: Release; run: Run; signerReady: boolean }) {
  const [reason, setReason] = useState('');
  const authorized = signerReady === true && row.signable === true;
  const publish = row.status === 'approved';
  const action = publish ? 'publish' : 'withdraw';
  const { version } = row;
  function confirm() {
    if (!authorized || (!publish && !reason.trim())) return;
    const impact = publish ? '员工将可检测并下载这个版本' : '员工将无法继续获取这个版本';
    if (window.confirm(`确认${actions[action]} ${version}？\n${impact}。`)) {
      run(() => changeRelease(version, action, publish ? {} : { reason: reason.trim() }), version);
    }
  }
  return <div className="space-y-3">
    {!publish && <Input maxLength={500} label="撤回原因" value={reason} onChange={e => setReason(e.target.value)} />}
    {!authorized && <p role="status" className={muted}>
      {signerReady ? `当前版本暂时无法${publish ? '发布' : '撤回'}，请刷新记录确认状态。`
        : '签名服务尚未就绪，请检查目录和签名公钥后刷新记录。'}
    </p>}
    <Button variant={publish ? 'accent' : 'danger'} disabled={!authorized || (!publish && !reason.trim())}
      onClick={confirm}>{actions[action]}</Button>
  </div>;
}

function Detail({ row, userId, run, signerReady }: { row: Release; userId: string; run: Run; signerReady: boolean }) {
  const [notes, setNotes] = useState(row.notes);
  const [digest, setDigest] = useState('');
  const own = userId === row.createdBy;
  const editable = own && ['draft', 'uploaded'].includes(row.status);
  const dirty = notes !== row.notes;
  function act(action: ReleaseAction, data = {}) {
    run(() => changeRelease(row.version, action, data), row.version);
  }
  return <div className="space-y-4">
    <div className="flex items-center gap-3">
      <h3 className="text-lg font-semibold">{row.version}</h3>
      <Badge variant={row.status === 'published' ? 'success' : 'accent'}>{statusNames[row.status]}</Badge>
    </div>
    {row.publishedAt && <p className={muted}>发布时间 {timestamp(row.publishedAt)}</p>}
    {editable ? <>
      <Notes value={notes} onChange={setNotes} />
      <Button variant="secondary" disabled={!dirty || !notes.trim()} onClick={() => act('edit', { notes })}>保存说明</Button>
    </> : <p className="whitespace-pre-wrap break-words">{row.notes}</p>}
    {row.name && <div className="space-y-1 break-all rounded-lg bg-[var(--s-bg-secondary)] p-3">
      <p>{row.name} · {row.bytes?.toLocaleString()} 字节</p>
      {row.sha256 && <p className="font-mono text-xs">SHA-256 {row.sha256}</p>}
    </div>}
    {['draft','uploading'].includes(row.status) && (own
      ? <fieldset disabled={dirty} className="min-w-0"><Upload row={row} run={run} /></fieldset>
      : <p className={muted}>请由创建人上传安装包。</p>)}
    {row.status === 'uploaded' && own && <Button disabled={dirty}
      onClick={() => act('submit')}>提交审批</Button>}
    {row.status === 'pending' && <>
        <Input label="从签名工具独立核对 SHA-256" value={digest} onChange={e => setDigest(e.target.value.trim())}
          error={digest && digest !== row.sha256 ? '与登记的摘要不一致' : undefined} />
        <Button disabled={!shaPattern.test(digest) || digest !== row.sha256}
          onClick={() => act('approve', { sha256: digest })}>批准版本</Button>
    </>}
    {(row.status === 'approved' || row.status === 'published') && <SignedAction row={row} run={run} signerReady={signerReady} />}
  </div>;
}

export default function ReleasePanel({ userId }: { userId: string }) {
  const [history, setHistory] = useState<ReleaseHistory>();
  const [active, setActive] = useState('');
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const running = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    running.current = controller;
    listReleases(controller.signal).then(data => {
      if (!controller.signal.aborted) {
        setHistory(data);
        setActive(data.versions[0]?.version ?? '');
      }
    }).catch(() => {
      if (!controller.signal.aborted) setError('无法读取发布记录，请刷新重试。');
    }).finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => running.current?.abort();
  }, []);

  async function run(job?: (signal: AbortSignal) => Promise<unknown>, version = active) {
    if (busy) return;
    const controller = new AbortController();
    running.current = controller;
    const { signal } = controller;
    setBusy(true);
    setError('');
    try {
      await job?.(signal);
    } catch (e) {
      setError(e instanceof Error ? e.message : '操作失败，请核对记录');
    }
    if (signal.aborted) return;
    try {
      const updated = await listReleases(signal);
      if (!signal.aborted) {
        setHistory(updated);
        setActive(updated.versions.some(r => r.version === version) ? version : '');
      }
    } catch {
      setHistory(undefined);
      setError('无法确认最新状态，请刷新记录后再操作。');
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }

  const row = history?.versions.find(r => r.version === active);
  return <section aria-label="小蓝发布中心" className="mx-auto max-w-6xl space-y-5 text-sm">
    <header className="flex flex-wrap items-center justify-between gap-4">
      <div>
        <h2 className="text-xl font-semibold">小蓝发布中心</h2>
        <p className={muted}>Windows x64 · 稳定版</p>
      </div>
      <Button variant="secondary" loading={busy} icon={<RefreshCw size={15} />} onClick={() => run()}>刷新记录</Button>
    </header>
    {error && <p role="alert" className="break-words text-[var(--s-error)]">{error}</p>}
    {history && <>
      <div className={card + ' flex flex-wrap items-center gap-3'}>
        <Badge variant={history.channel === 'published' ? 'success' : history.channel === 'unavailable' ? 'error' : 'default'}
          size="md">{channelNames[history.channel]}</Badge>
        <span>{history.channel === 'published'
          ? `当前版本 ${history.versions.find(r => r.status === 'published')?.version ?? '—'}`
          : history.channel === 'withdrawn' ? '员工不会收到更新提示' : '无法确认分发状态，请检查签名服务'}</span>
        {history.expiresAt && <span className={muted + ' sm:ml-auto'}>目录有效至 {timestamp(history.expiresAt)}</span>}
      </div>
      <fieldset disabled={busy} className="grid min-w-0 gap-4 lg:grid-cols-[15rem_minmax(0,1fr)]">
        <div className={card}>
          <Button fullWidth icon={<Plus size={16} />} onClick={() => setActive('')}>新建版本</Button>
          <div className="mt-4 max-h-96 overflow-auto">
            {history.versions.map(item => <button key={item.version} aria-pressed={active === item.version}
              onClick={() => setActive(item.version)}
              className="flex w-full items-center justify-between gap-2 rounded-lg p-2 text-left hover:bg-[var(--s-hover)] aria-pressed:bg-[var(--s-accent-soft)]">
              <span>{item.version}</span><Badge>{statusNames[item.status]}</Badge>
            </button>)}
            {!history.versions.length && <p className={muted}>暂无版本</p>}
          </div>
        </div>
        <div className={card}>{row
          ? <Detail key={JSON.stringify([row.version, row.status, row.uploadedBytes, row.notes])} row={row} userId={userId} run={run} signerReady={history.signerReady} />
          : <Draft run={run} />}</div>
      </fieldset>
      <details className={card}>
        <summary className="cursor-pointer font-medium">操作记录（{history.audit.length}）</summary>
        <ol className="max-h-96 divide-y divide-[var(--s-border-default)] overflow-auto">
          {history.audit.map((item, i) => <li key={i} className="space-y-1 break-all py-3">
            <p>{actions[item.action] ?? item.action} · {item.version ?? '稳定版目录'}</p>
            <p className={muted}>{timestamp(item.at)} · {item.actor}</p>
            <p>{typeof item.detail === 'string' ? item.detail : JSON.stringify(item.detail)}</p>
          </li>)}
        </ol>
      </details>
    </>}
  </section>;
}
