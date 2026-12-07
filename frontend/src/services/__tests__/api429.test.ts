import { describe, expect, it, vi } from 'vitest';
import { AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios';
import api from '../api';
import { toast } from 'react-hot-toast';
vi.mock('react-hot-toast', () => ({ toast: { error: vi.fn() } }));
describe('429 presentation at the real API boundary', () => {
  it('lets task synchronization recover silently while generation keeps its queue error', async () => {
    localStorage.clear();
    const adapter = async (config: InternalAxiosRequestConfig) => {
      const response = { status: 429, data: { error: { message: '任务已满' } }, headers: {}, config } as AxiosResponse;
      throw new AxiosError('limited', 'ERR_BAD_REQUEST', config, undefined, response);
    };
    await expect(api.get('/tasks/pending', { adapter })).rejects.toMatchObject({ response: { status: 429 } });
    expect(toast.error).not.toHaveBeenCalled();
    await expect(api.post('/messages/generate', {}, { adapter })).rejects.toMatchObject({ response: { status: 429 } });
    expect(toast.error).toHaveBeenCalledWith('任务已满');
  });
});
