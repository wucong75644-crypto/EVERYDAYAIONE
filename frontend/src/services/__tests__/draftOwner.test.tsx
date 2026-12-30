import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook } from '@testing-library/react';
import { DraftProvider } from '../../hooks/useDraftSlot';
import { useFileUpload } from '../../hooks/useFileUpload';
import { useImageUpload } from '../../hooks/useImageUpload';
import { isAccessTokenExpired } from '../../utils/accessToken';
import { silentRefresh } from '../../utils/tokenManager';
import { createConversation } from '../conversation';
import { getAvailableSkills } from '../skills';
import api from '../api';

vi.mock('../../utils/accessToken', async importOriginal => ({
  ...await importOriginal<typeof import('../../utils/accessToken')>(), isAccessTokenExpired: vi.fn(),
}));
vi.mock('../../utils/tokenManager', () => ({ silentRefresh: vi.fn() }));
const owner = {userId: 'alice', orgId: 'home'};
const original = api.defaults.adapter;
const adapter = vi.fn();
beforeEach(() => {
  localStorage.setItem('user', JSON.stringify({ id: owner.userId }));
  localStorage.setItem('current_org_id', owner.orgId);
  localStorage.setItem('access_token', 'fake');
  vi.mocked(isAccessTokenExpired).mockReturnValue(false);
  api.defaults.adapter = adapter;
});
afterEach(() => {
  cleanup();
  api.defaults.adapter = original;
  localStorage.clear();
  vi.restoreAllMocks();
  vi.resetAllMocks();
});

it('does not send the draft title after a refresh switches users', async () => {
  vi.mocked(isAccessTokenExpired).mockReturnValueOnce(true);
  vi.mocked(silentRefresh).mockImplementationOnce(async () => {
    localStorage.setItem('user', JSON.stringify({ id: 'bob' }));
    return 'other';
  });
  await expect(createConversation({title:'private'}, owner)).rejects.toMatchObject({code:'SESSION_CHANGED'});
  expect(adapter).not.toHaveBeenCalled();
});

it('never replays a Skill request under another organization after a 401', async () => {
  adapter.mockImplementationOnce(async config => { throw {config, response:{status:401}}; });
  vi.mocked(silentRefresh).mockImplementationOnce(async () => {
    localStorage.setItem('current_org_id', 'other');
    return 'other';
  });
  await expect(getAvailableSkills('private', 'smart', owner)).rejects.toMatchObject({code:'SESSION_CHANGED'});
  expect(adapter).toHaveBeenCalledTimes(1);
});

it('allows a 401 retry for the same owner', async () => {
  adapter.mockImplementationOnce(async config => { throw {config, response:{status:401}}; })
    .mockImplementationOnce(async config => ({config, data:[]}));
  vi.mocked(silentRefresh).mockResolvedValueOnce('fresh');
  await expect(getAvailableSkills('private','smart',owner)).resolves.toEqual([]);
  expect(adapter).toHaveBeenCalledTimes(2);
});

it.each(['pdf','png'])('discards a late %s upload and stops the next file at the API boundary', async ext => {
  const {result} = renderHook(() => ({docs:useFileUpload(), pictures:useImageUpload()}), {
    wrapper: ({children}) => <DraftProvider owner={owner} conversationId="a">{children}</DraftProvider>,
  });
  const files = ['a','b'].map(id => new File(['test'], id+'.'+ext, {type:ext==='png'?'image/png':'application/pdf'}));
  adapter.mockImplementationOnce(async config => {
    localStorage.setItem('current_org_id', 'other');
    return {config, data:{url:'private'}};
  });
  const old = URL.createObjectURL;
  URL.createObjectURL = () => 'blob:test';
  try {
    await act(() => ext==='png' ? result.current.pictures.handleImageFiles(files) : result.current.docs.handleFileUpload(files));
    expect(adapter).toHaveBeenCalledTimes(1);
    const uploaded = ext==='png' ? result.current.pictures.images : result.current.docs.files;
    expect(uploaded.map(entry => entry.url)).toEqual([null,null]);
  } finally { URL.createObjectURL = old; }
});
