import { act, renderHook } from '@testing-library/react';
import type { ReactNode } from 'react';
import { expect, it, vi } from 'vitest';
import { DraftProvider, useDraftScope } from '../../../../hooks/useDraftSlot';
import { uploadFile, type UploadFileResponse } from '../../../../services/fileUpload';
import type { WorkspaceFile } from '../../../../services/workspace';
import { useChatAttachments } from '../useChatAttachments';

vi.mock('../../../../services/fileUpload', () => ({ uploadFile: vi.fn() }));

function workspace(name: string): WorkspaceFile {
  return { name, workspace_path: name, cdn_url: 'https://cdn.example.com/' + name,
    mime_type: name.endsWith('.png') ? 'image/png' : 'application/pdf', size: 42 };
}

function editor() {
  let id = 'A';
  const {result, rerender} = renderHook(() => ({scope: useDraftScope()!, ...useChatAttachments()}), {
    wrapper: ({children}: {children: ReactNode}) => <DraftProvider conversationId={id}>{children}</DraftProvider>,
  });
  const select = (next: string) => { id = next; rerender(); };
  const names = () => result.current.submissionSnapshot.orderedAttachments.map(item =>
    item.kind === 'image' ? item.image.name : item.file.name);
  return {result, select, names};
}

it.each(['switch', 'submit'])('updates the active workspace draft after %s', operation => {
  const {result, select, names} = editor();
  const previous = result.current.addWorkspaceFile;
  if (operation === 'switch') select('B');
  else act(() => result.current.scope.begin()!.settle(false));
  act(() => {
    for (const name of ['1.png', '2.pdf', '3.png', '4.pdf', '5.png']) result.current.addWorkspaceFile(workspace(name));
  });
  expect(names()).toEqual(['1.png', '2.pdf', '3.png', '4.pdf', '5.png']);
  act(() => result.current.removeAttachment('workspace:3.png'));
  expect(names()).toEqual(['1.png', '2.pdf', '4.pdf', '5.png']);
  act(() => result.current.clearImages());
  expect(names()).toEqual(['2.pdf', '4.pdf']);
  act(() => previous(workspace('late.pdf')));
  expect(names()).toEqual(['2.pdf', '4.pdf']);
  if (operation === 'switch') {
    select('A');
    expect(names()).toEqual(['late.pdf']);
  }
});

it('keeps a delayed upload and detached workspace snapshot in their original draft', async () => {
  const {result, select, names} = editor();
  select('B');
  act(() => result.current.addWorkspaceFile(workspace('1.png')));
  let finish!: (value: UploadFileResponse) => void;
  vi.mocked(uploadFile).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  let upload!: Promise<void>;
  act(() => { upload = result.current.addLocalFiles([new File(['x'], '2.pdf', {type: 'application/pdf'})]); });
  act(() => result.current.addWorkspaceFile(workspace('3.png')));
  select('A');
  act(() => result.current.addWorkspaceFile(workspace('A.pdf')));
  await act(async () => {
    finish({url:'https://cdn.example.com/2.pdf',name:'2.pdf',mime_type:'application/pdf',size:1});
    await upload;
  });
  expect(names()).toEqual(['A.pdf']);
  select('B');
  expect(names()).toEqual(['1.png','2.pdf','3.png']);
  let restore!: () => void;
  act(() => { restore = result.current.detachForSubmission().restore; });
  expect(names()).toEqual([]);
  select('A');
  act(() => restore());
  expect(names()).toEqual(['A.pdf']);
  select('B');
  expect(names()).toEqual(['1.png','2.pdf','3.png']);
});
