import { useEffect, useState } from 'react';
import { request } from '../../../services/api';
import { sameOwner, sendOwner } from '../../../services/sendReceipts';
import type { AudioPart } from '../../../types/message';

export function RecordingPlayer({ recording }: { recording: Blob }) {
  const [url, setUrl] = useState('');
  useEffect(() => {
    const objectURL = URL.createObjectURL(recording);
    setUrl(objectURL);
    return () => URL.revokeObjectURL(objectURL);
  }, [recording]);
  return <audio controls aria-label="播放录音" className="h-9 max-w-full" src={url || undefined} />;
}

export function AudioMessage({ part }: { part: AudioPart }) {
  const [recording, setRecording] = useState<Blob>();
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(false);
  const load = async () => {
    const expectedOwner = sendOwner();
    setLoading(true);
    try {
      const data = await request<Blob>({url: part.url, method: 'GET', responseType: 'blob', expectedOwner});
      if (!sameOwner(expectedOwner) || !data.size) throw new Error();
      setRecording(data);
    } catch {
      setFailed(true);
    } finally { setLoading(false); }
  };
  if (recording) return <RecordingPlayer recording={recording} />;
  // Never attach project credentials to an address embedded in an old message.
  if (!/^\/audio\/recordings\/[A-Za-z0-9_.-]+$/.test(part.url) || part.url.endsWith('/..') || part.url.endsWith('/.')) {
    return <span>历史录音{part.transcript ? ` · ${part.transcript}` : ' · 暂不可播放'}</span>;
  }
  return <button type="button" className="underline" onClick={load} disabled={loading}>
    {loading ? '正在读取录音…' : failed ? '读取录音失败，点击重试' : '加载录音'}
    {part.duration != null && ` · ${Math.ceil(part.duration)} 秒`}
  </button>;
}
