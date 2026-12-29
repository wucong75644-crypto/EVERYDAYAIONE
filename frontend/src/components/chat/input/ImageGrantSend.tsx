import { useRef, useState } from 'react';
import { ImagePlus } from 'lucide-react';
import { validImageGrant, type ImageGrantOptions as ImageGrant } from './imageGrant';

type Send = (grant: ImageGrant) => Promise<void>;

// The parent keys this component by account, organization, conversation and mode.
// Only remember numeric limits in memory. Ordinary send never reads these limits.
export default function ImageGrantSend({ onSend, enabled = true, draftId, waitingForSource }: {
  onSend: Send; enabled?: boolean; draftId?: string; waitingForSource?: boolean;
}) {
  const [limits, setLimits] = useState<Pick<ImageGrant, 'max_images' | 'max_credits'> | null>(null);
  if (!enabled) return null;
  if (waitingForSource) return <button type="button" disabled className="px-3 py-1.5 text-xs text-text-secondary">
    请等助手完整出稿后再授权生图
  </button>;
  return <GrantEditor key={draftId} limits={limits} clear={() => setLimits(null)} onSend={grant => {
    if (!grant.items.length) setLimits({max_images: grant.max_images, max_credits: grant.max_credits});
    return onSend(grant);
  }} />;
}

function GrantEditor({ onSend, limits, clear }: {
  onSend: Send; limits: Pick<ImageGrant, 'max_images' | 'max_credits'> | null; clear: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [delegate, setDelegate] = useState(false);
  const [selection, setSelection] = useState('');
  const [credits, setCredits] = useState('');
  const busy = useRef(false);
  const numbers = selection.trim().split(/[，,、\s]+/);
  const validNumbers = numbers.every(n => /^[1-9]\d*$/.test(n));
  const items = delegate ? [] : numbers.map(Number);
  const grant = { items, max_images: delegate ? Number(selection) : items.length, max_credits: Number(credits) };
  const valid = validNumbers && (!delegate || numbers.length === 1) && /^[1-9]\d*$/.test(credits) && validImageGrant(grant);
  function reset() {
    setOpen(false);
    setDelegate(false);
    setSelection('');
    setCredits('');
  }
  const [sent, setSent] = useState(false);
  async function send(value: ImageGrant) {
    if (!validImageGrant(value) || busy.current) return;
    setSent(true);
    busy.current = true;
    reset();
    try { await onSend(value); } finally { busy.current = false; }
  }
  if (!open) return (
    <div className="flex flex-wrap items-center gap-2 text-xs">
      {limits && !sent && <>
        <button type="button" onClick={() => send({...limits, items: []})}
          className="rounded-md bg-accent-light px-3 py-2 text-accent">
          委托选稿并授权发送 · 最多 {limits.max_images} 张 · 总计不超过 {limits.max_credits} 积分
        </button>
        <button type="button" onClick={clear} className="text-text-secondary hover:underline">清除限额</button>
      </>}
    <button type="button" onClick={() => setOpen(true)}
      className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs text-text-secondary hover:text-text-primary">
      <ImagePlus size={14} aria-hidden />本条授权生图
    </button>
    </div>
  );
  const inputClass = 'mt-1 w-full rounded-md border border-border bg-surface px-2 py-1.5 text-sm text-text-primary';
  return (
    <section aria-label="本条授权生图" className="mb-2 rounded-xl border border-border bg-surface p-3 text-sm text-text-primary">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <strong>仅授权本条消息</strong>
        <button type="button" onClick={reset} className="text-text-secondary hover:underline">取消授权</button>
      </div>
      <label className="mt-2 flex items-center gap-2">
        <input type="checkbox" checked={delegate} onChange={e => { setDelegate(e.target.checked); setSelection(''); }} />
        委托模型按本条要求选稿
      </label>
      <div className="mt-2 flex flex-wrap gap-3">
        <label className="min-w-32 flex-1">
          {delegate ? '最多生成张数' : '指定稿号，每稿一张'}
          <input className={inputClass} value={selection} inputMode={delegate ? 'numeric' : 'text'}
            placeholder={delegate ? '1 至 15 张' : '如 2, 4'} onChange={e => setSelection(e.target.value)} />
        </label>
        <label className="min-w-32 flex-1">
          总积分上限
          <input className={inputClass} value={credits} inputMode="numeric" placeholder="1 至 300"
            onChange={e => setCredits(e.target.value)} />
        </label>
      </div>
      <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
        <span role="status" className="text-xs text-text-secondary">
          {valid ? `最多 ${grant.max_images} 张，合计不超过 ${grant.max_credits} 积分。发送后可直接扣费。`
            : delegate ? '请填写张数和积分上限。' : '最多选 15 稿，编号不能重复。请填写积分上限。'}
        </span>
        <button type="button" disabled={!valid} onClick={() => send(grant)}
          className="rounded-lg bg-accent px-3 py-2 text-white disabled:opacity-40">授权生图并发送</button>
      </div>
    </section>
  );
}
