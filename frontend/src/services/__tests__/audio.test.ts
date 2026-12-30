import { afterEach, expect, it, vi } from 'vitest';
import { encodeRecording, uploadAudio } from '../audio';
import { request } from '../api';

vi.mock('../api', () => ({request: vi.fn()}));
afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); });

it('serializes mono PCM16 WAV and reuses the upload on a rejected send', async () => {
  vi.stubGlobal('OfflineAudioContext', class {
    decodeAudioData() {
      return {length: 3, numberOfChannels: 2, sampleRate: 16000,
        getChannelData: (i: number) => new Float32Array([-1, i ? 1 : -1, 1])};
    }
  });
  const source = Object.assign(new Blob(['audio']), {arrayBuffer: async () => new ArrayBuffer(1)});
  const wav = await encodeRecording(source);
  const buffer = await new Promise<ArrayBuffer>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as ArrayBuffer);
    reader.onerror = reject;
    reader.readAsArrayBuffer(wav);
  });
  const header = new DataView(buffer);
  expect(wav.type).toBe('audio/wav');
  expect(header.getUint32(24, true)).toBe(16000);
  expect(header.getUint16(22, true)).toBe(1);
  expect([...new Int16Array(buffer,44)]).toEqual([-32768,0,32767]);
  const actor = {userId: 'u', orgId: 'o'};
  await uploadAudio(source, actor);
  await uploadAudio(source, actor);
  expect(request).toHaveBeenCalledOnce();
  expect(vi.mocked(request).mock.calls[0][0].data.get('file').name).toBe('recording.wav');
  await uploadAudio(source, {...actor, orgId: 'b'});
  expect(request).toHaveBeenCalledTimes(2);
});
