import { useDraftState, useDraftScope } from './useDraftSlot';
/**
 * 音频录制 Hook
 *
 * 使用 Web Audio API 实现音频录制功能
 */

import { useLayoutEffect, useRef, useCallback } from 'react';
import { logger } from '../utils/logger';

export type RecordingState = 'idle' | 'recording' | 'paused' | 'stopped';

interface UseAudioRecordingReturn {
  recordingState: RecordingState;
  audioBlob: Blob | null;
  audioDuration: number;
  startRecording: () => Promise<void>;
  stopRecording: () => void;
  pauseRecording: () => void;
  resumeRecording: () => void;
  clearRecording: () => void;
  error: string | null;
}

export function useAudioRecording(): UseAudioRecordingReturn {
  const scope = useDraftScope();
  const [recordingState, setRecordingState] = useDraftState<RecordingState>('idle');
  const [audioBlob, setAudioBlob] = useDraftState<Blob | null>(null);
  const [audioDuration, setAudioDuration] = useDraftState<number>(0);
  const [error, setError] = useDraftState<string | null>(null);

  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const pendingRequest = useRef<symbol | null>(null);
  const startTimeRef = useRef<number>(0);
  const durationTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);

  useLayoutEffect(() => () => {
    pendingRequest.current = null;
    const recorder = mediaRecorderRef.current;
    mediaRecorderRef.current = null;
    if (recorder && recorder.state !== 'inactive') recorder.stop();
    recorder?.stream.getTracks().forEach(track => track.stop());
    if (durationTimerRef.current) clearInterval(durationTimerRef.current);
  }, [scope?.slot]);

  const startRecording = useCallback(async () => {
    if (pendingRequest.current || mediaRecorderRef.current) return;
    const request = Symbol();
    pendingRequest.current = request;
    let stream: MediaStream | undefined;
    try {
      setError(null);
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, sampleRate: 44100 },
      });
      if (pendingRequest.current !== request) {
        stream.getTracks().forEach(track => track.stop());
        return;
      }
      const recorder = new MediaRecorder(stream);
      const chunks: Blob[] = [];
      mediaRecorderRef.current = recorder;
      recorder.ondataavailable = event => {
        if (event.data.size > 0) chunks.push(event.data);
      };
      recorder.onstop = () => {
        recorder.stream.getTracks().forEach(track => track.stop());
        if (mediaRecorderRef.current === recorder) {
          mediaRecorderRef.current = null;
          if (durationTimerRef.current) clearInterval(durationTimerRef.current);
          durationTimerRef.current = null;
        }
        if (chunks.length) {
          setAudioBlob(new Blob(chunks, {type: recorder.mimeType || chunks[0].type}));
          setRecordingState('stopped');
        } else {
          setRecordingState('idle');
          setError('录音为空，请重新录制。');
        }
      };
      recorder.start();
      setRecordingState('recording');
      startTimeRef.current = Date.now();
      durationTimerRef.current = setInterval(() => {
        setAudioDuration((Date.now() - startTimeRef.current) / 1000);
      }, 100);
    } catch (err) {
      stream?.getTracks().forEach(track => track.stop());
      if (pendingRequest.current !== request) return;
      mediaRecorderRef.current = null;
      logger.error('audioRecording', '录音失败', err);
      setError(err instanceof Error ? err.message : '无法访问麦克风，请检查权限设置');
      setRecordingState('idle');
    } finally {
      if (pendingRequest.current === request) pendingRequest.current = null;
    }
  }, [setError, setAudioBlob, setRecordingState, setAudioDuration]);

  /**
   * 停止录音
   */
  const stopRecording = useCallback(() => {
    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
      mediaRecorderRef.current.stop();
    }
  }, [recordingState]);

  /**
   * 暂停录音
   */
  const pauseRecording = useCallback(() => {
    if (mediaRecorderRef.current && recordingState === 'recording') {
      mediaRecorderRef.current.pause();
      setRecordingState('paused');

      // 暂停计时器
      if (durationTimerRef.current) {
        clearInterval(durationTimerRef.current);
        durationTimerRef.current = null;
      }
    }
  }, [recordingState]);

  /**
   * 恢复录音
   */
  const resumeRecording = useCallback(() => {
    if (mediaRecorderRef.current && recordingState === 'paused') {
      mediaRecorderRef.current.resume();
      setRecordingState('recording');

      // 恢复计时器
      const pausedTime = audioDuration * 1000;
      startTimeRef.current = Date.now() - pausedTime;

      durationTimerRef.current = setInterval(() => {
        const elapsed = (Date.now() - startTimeRef.current) / 1000;
        setAudioDuration(elapsed);
      }, 100);
    }
  }, [recordingState, audioDuration]);

  /**
   * 清除录音
   */
  const clearRecording = useCallback(() => {
    setAudioBlob(null);
    setAudioDuration(0);
    setRecordingState('idle');
    setError(null);
  }, [setAudioBlob, setAudioDuration, setRecordingState, setError]);

  return {
    recordingState,
    audioBlob,
    audioDuration,
    startRecording,
    stopRecording,
    pauseRecording,
    resumeRecording,
    clearRecording,
    error,
  };
}
