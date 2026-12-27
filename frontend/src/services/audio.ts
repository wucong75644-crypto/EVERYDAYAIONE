import { request, type RequestOwner } from './api';

export interface AudioUploadResponse {
  audio_url: string;
  duration: number;
  size: number;
}

// decodeAudioData resamples to the destination rate. Mix down locally so the
// server receives one uncompressed channel regardless of browser codec.
const rate = 16_000;
export async function encodeRecording(recording: Blob): Promise<Blob> {
  const context = new OfflineAudioContext(1, 1, rate);
  const decoded = await context.decodeAudioData(await recording.arrayBuffer());
  if (!decoded.length || !decoded.numberOfChannels || decoded.sampleRate !== rate) {
    throw new Error('录音无法解码，请重新录制。');
  }
  const samples = Array.from({length: decoded.numberOfChannels}, (_, i) => decoded.getChannelData(i));
  const bytes = decoded.length * 2;
  const buffer = new ArrayBuffer(44 + bytes);
  const header = new DataView(buffer);
  const tag = (offset: number, value: string) =>
    new Uint8Array(buffer, offset, 4).set(new TextEncoder().encode(value));
  tag(0, 'RIFF');
  header.setUint32(4, bytes + 36, true);
  tag(8, 'WAVE');
  tag(12, 'fmt ');
  header.setUint32(16, 16, true);
  header.setUint16(20, 1, true);
  header.setUint16(22, 1, true);
  header.setUint32(24, rate, true);
  header.setUint32(28, rate * 2, true);
  header.setUint16(32, 2, true);
  header.setUint16(34, 16, true);
  tag(36, 'data');
  header.setUint32(40, bytes, true);
  for (let i = 0; i < decoded.length; i++) {
    let total = 0;
    for (const channel of samples) total += channel[i];
    const sample = Math.max(-1, Math.min(1, total / samples.length));
    header.setInt16(44 + i * 2, Math.round(sample * (sample < 0 ? 32768 : 32767)), true);
  }
  return new Blob([buffer], { type: 'audio/wav' });
}

const uploads = new WeakMap<Blob, {owner: RequestOwner; result: Promise<AudioUploadResponse>}>();

async function upload(blob: Blob, expectedOwner: RequestOwner) {
  const data = new FormData();
  data.append('file', await encodeRecording(blob), 'recording.wav');
  return request<AudioUploadResponse>({method: 'POST', url: '/audio/upload', data, expectedOwner});
}

export function uploadAudio(blob: Blob, owner: RequestOwner): Promise<AudioUploadResponse> {
  const saved = uploads.get(blob);
  if (saved && saved.owner.userId === owner.userId && saved.owner.orgId === owner.orgId) return saved.result;
  const result = upload(blob, owner);
  uploads.set(blob, { owner, result });
  result.catch(() => { if (uploads.get(blob)?.result === result) uploads.delete(blob); });
  return result;
}
