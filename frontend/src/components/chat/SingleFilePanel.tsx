import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { toast } from 'react-hot-toast';
import { useWebSocketContext } from '../../contexts/WebSocketContext';
import { createConversation } from '../../services/conversation';
import { sameOwner, sendOwner } from '../../services/sendReceipts';
import { singleFile } from '../../services/singleFile';
import { tabSync } from '../../utils/tabSync';

type Props = {
  children: ReactNode;
  conversationId: string | null;
  finished: boolean;
  onCreated: (id: string, title: string) => void;
};

const panel = 'mx-auto w-full max-w-3xl rounded-xl border border-gray-200 bg-white p-4 text-sm text-gray-800';
const action = 'rounded-lg bg-gray-900 px-3 py-2 text-white disabled:opacity-50';

export default function SingleFilePanel({ conversationId, finished, onCreated, children }: Props) {
  const [owner] = useState(sendOwner);
  const [restrictedId, setRestrictedId] = useState<string>();
  const { isConnected } = useWebSocketContext();
  const [lastId, setLastId] = useState(conversationId);
  if (lastId !== conversationId) {
    setLastId(conversationId);
    setRestrictedId(undefined);
  }

  useEffect(() => {
    let current = true;
    void singleFile(conversationId ?? 'new', owner).capabilities().then(info => {
      if (!current || !sameOwner(owner)) return;
      if (!conversationId && info.enabled === true) setRestrictedId('new');
      if (conversationId && info.restricted === true) setRestrictedId(conversationId);
    }).catch(() => {});
    return () => { current = false; };
  }, [conversationId, owner, finished]);

  if (conversationId && restrictedId === conversationId) {
    return <RestrictedResult key={conversationId + isConnected + finished} id={conversationId} connected={isConnected} finished={finished} />;
  }
  return <>
    {!conversationId && restrictedId === 'new' && <SingleFileForm onCreated={onCreated} />}
    {children}
  </>;
}

function SingleFileForm({ onCreated }: Pick<Props, 'onCreated'>) {
  const empty = useRef<Awaited<ReturnType<typeof createConversation>> | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const [owner] = useState(sendOwner);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const { subscribeTaskWithMapping } = useWebSocketContext();

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const data = new FormData(event.currentTarget);
    const path = String(data.get('path'));
    const text = String(data.get('question')).trim();
    if (!text || !/\.(csv|tsv)$/i.test(path) || path.includes('\\') || path.includes(':')
      || path.split('/').some(part => !part || part === '.' || part === '..')) {
      setError('请填写工作区内 CSV 或 TSV 文件的相对路径和分析问题。');
      return;
    }
    setBusy(true);
    setError('');
    let created;
    let sending = false;
    try {
      empty.current ??= await createConversation({ title: '单文件分析' }, owner);
      created = empty.current;
      if (!dialog.current || !sameOwner(owner)) return;
      const api = singleFile(created.id, owner);
      const selected = await api.select(path);
      if (!selected.single_file_ref) throw new Error();
      if (!dialog.current || !sameOwner(owner)) return;
      const task = crypto.randomUUID();
      subscribeTaskWithMapping(task, created.id);
      sending = true;
      await api.generate(selected.single_file_ref, text, task);
    } catch {
      if (!sending) {
        setError('未能选择原件，请核对文件路径、大小和访问权限。');
        return;
      }
      if (dialog.current && sameOwner(owner)) toast.error('未确认分析是否已受理，请在原会话核对，勿重复提交。');
    } finally {
      setBusy(false);
    }
    if (created && dialog.current && sameOwner(owner)) onCreated(created.id, created.title);
  }

  return <div className="mx-auto text-sm">
    <button className="rounded-lg border px-3 py-1.5" onClick={() => dialog.current?.showModal()}>单文件分析</button>
    <dialog ref={dialog} className="m-auto w-[min(92vw,30rem)] rounded-xl backdrop:bg-black/30"
      onCancel={e => { if (busy) e.preventDefault(); }} onClose={() => setError('')}>
      <form className={panel + ' space-y-3'} autoComplete="off" onSubmit={submit}>
        <h2 className="text-base font-semibold">单文件分析</h2>
        <p>仅本轮读取一个工作区原件（CSV 或 TSV，最大 10 MiB）。授权最长 15 分钟，过期后无法查看结果。模型可见文件结构、样本及分析结果。撤回无法收回已发送的信息。</p>
        <label className="block">工作区相对路径
          <input required disabled={busy} name="path" maxLength={500} placeholder="报表/销量.csv" className="mt-1 w-full rounded-lg border p-2" />
        </label>
        <label className="block">分析问题
          <textarea required disabled={busy} name="question" className="mt-1 w-full rounded-lg border p-2" />
        </label>
        {error && <p role="alert">{error}</p>}
        <div className="flex justify-end gap-4">
          <button type="button" disabled={busy} onClick={() => dialog.current?.close()}>取消</button>
          <button className={action} disabled={busy}>{busy ? '正在提交…' : '授权并分析'}</button>
        </div>
      </form>
    </dialog>
  </div>;
}

function RestrictedResult({ id, connected, finished }: { id: string; connected: boolean; finished: boolean }) {
  const [owner] = useState(sendOwner);
  const [result, setResult] = useState('');
  const [notice, setNotice] = useState('');
  const [revoking, setRevoking] = useState(false);
  const active = useRef<AbortController | null>(null);

  function hide() {
    active.current?.abort();
    active.current = null;
    setResult('');
    setNotice('');
  }

  useEffect(() => {
    const stop = tabSync.on('single_file_hidden', event => {
      if (event.conversationId === id) hide();
    });
    window.addEventListener('offline', hide);
    window.addEventListener('pagehide', hide);
    document.addEventListener('visibilitychange', hide);
    return () => {
      stop();
      active.current?.abort();
      window.removeEventListener('offline', hide);
      window.removeEventListener('pagehide', hide);
      document.removeEventListener('visibilitychange', hide);
    };
  }, [id]);

  function show() {
    hide();
    const controller = new AbortController();
    const { signal } = controller;
    active.current = controller;
    setNotice('正在核验权限…');
    let timer: number;
    signal.addEventListener('abort', () => clearTimeout(timer), { once: true });
    async function verify() {
      try {
        const info = await singleFile(id, owner).result(signal);
        if (signal.aborted) return;
        if (sameOwner(owner) && !document.hidden && info.status === 'available'
          && typeof info.text === 'string' && info.text) {
          setNotice('');
          setResult(info.text);
          timer = window.setTimeout(verify, 5000);
          return;
        }
      } catch {
        if (signal.aborted) return;
      }
      hide();
      setNotice('结果暂不可用或授权已失效。');
    }
    void verify();
  }

  async function revoke() {
    hide();
    setRevoking(true);
    setNotice('');
    tabSync.broadcast('single_file_hidden', { conversationId: id });
    try {
      const receipt = await singleFile(id, owner).revoke();
      if (receipt.status !== 'revoked') throw new Error();
      tabSync.broadcast('single_file_hidden', { conversationId: id });
      setNotice('已撤回授权。已发送的信息无法收回。');
    } catch {
      setNotice('未能确认撤回，请核对网络后再试。');
    } finally {
      setRevoking(false);
    }
  }

  return <section className={panel} aria-label="单文件分析">
    <div className="flex flex-wrap items-center gap-3">
      <span>仅本轮分析，继续聊天请新建对话。</span>
      {finished && <button className={action} disabled={!connected || revoking} onClick={result ? hide : show}>
        {result ? '隐藏结果' : '查看结果'}
      </button>}
      <button disabled={revoking} onClick={revoke}>撤回授权</button>
    </div>
    <p role="status">{notice || (!connected && '连接已断开，结果已隐藏。')}</p>
    {result && <div className="mt-3 max-h-[40vh] overflow-auto whitespace-pre-wrap break-words">{result}</div>}
  </section>;
}
