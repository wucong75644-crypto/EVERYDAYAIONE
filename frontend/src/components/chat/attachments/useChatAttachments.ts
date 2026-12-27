import { useDraftState } from '../../../hooks/useDraftSlot';
import { useCallback, useMemo, useRef } from 'react';
import { useFileUpload } from '../../../hooks/useFileUpload';
import { useImageUpload } from '../../../hooks/useImageUpload';
import { categorize } from '../../../utils/fileCategory';
import { fromUploadedFile, fromUploadedImage, fromWorkspaceFile } from './attachmentAdapters';
import { createAttachmentSubmissionSnapshot } from './attachmentSubmission';
import type {
  AttachmentConstraints,
  AttachmentDraftTransaction,
  ChatAttachment,
  QuotedImageInput,
} from './ChatAttachment.types';
import { useWorkspaceAttachmentState } from './useWorkspaceAttachmentState';

export function useChatAttachments() {
  const {
    images, uploadError: imageUploadError,
    handleImageFiles, handleRemoveImage, handleRemoveAllImages,
    detachImagesForSubmission, addQuotedImage: addQuotedImageToUpload,
    clearUploadError: clearImageUploadError,
  } = useImageUpload();
  const {
    files, uploadError: fileUploadError,
    handleFileUpload, handleRemoveFile, detachFilesForSubmission,
    clearUploadError: clearFileUploadError,
  } = useFileUpload();
  const {
    workspaceFiles, addWorkspaceFile, removeWorkspaceFile,
    clearWorkspaceImages, detachWorkspaceFiles,
  } = useWorkspaceAttachmentState();

  const nextSequenceRef = useRef(0);
  const [workspaceSequences, setWorkspaceSequences] = useDraftState<Map<string, number>>(new Map());
  const allocateSequence = useCallback(() => nextSequenceRef.current++, []);

  const attachments = useMemo<ChatAttachment[]>(() => [
    ...images.map(fromUploadedImage),
    ...files.map(fromUploadedFile),
    ...workspaceFiles.map((file) => fromWorkspaceFile(
      file,
      workspaceSequences.get(file.workspace_path),
    )),
  ].sort((left, right) => (left.sequence ?? Number.MAX_SAFE_INTEGER)
    - (right.sequence ?? Number.MAX_SAFE_INTEGER)), [files, images, workspaceFiles, workspaceSequences]);

  const addLocalFiles = useCallback(async (
    incoming: File[],
    constraints: AttachmentConstraints = {},
  ) => {
    if (incoming.length === 0) return;
    const sequenceByFile = new Map<File, number>();
    incoming.forEach((file) => sequenceByFile.set(file, allocateSequence()));
    const images = incoming.filter((file) => categorize(file) === 'image');
    const files = incoming.filter((file) => categorize(file) !== 'image');
    await Promise.all([
      images.length > 0
        ? handleImageFiles(images, constraints.maxImages, constraints.maxImageSizeMB, sequenceByFile)
        : Promise.resolve(),
      files.length > 0
        ? handleFileUpload(files, constraints.maxFileSizeMB, sequenceByFile)
        : Promise.resolve(),
    ]);
  }, [allocateSequence, handleFileUpload, handleImageFiles]);

  const addQuotedImage = useCallback((input: QuotedImageInput) => {
    addQuotedImageToUpload({ ...input, sequence: allocateSequence() });
  }, [addQuotedImageToUpload, allocateSequence]);

  const addWorkspaceAttachment = useCallback((file: Parameters<typeof addWorkspaceFile>[0]) => {
    if (!workspaceSequences.has(file.workspace_path)) {
      const sequence = allocateSequence();
      setWorkspaceSequences(old => new Map(old).set(file.workspace_path, sequence));
    }
    addWorkspaceFile(file);
  }, [addWorkspaceFile, allocateSequence, workspaceSequences, setWorkspaceSequences]);

  const removeAttachment = useCallback((id: string) => {
    if (id.startsWith('image:')) {
      handleRemoveImage(id.slice('image:'.length));
      return;
    }
    if (id.startsWith('file:')) {
      handleRemoveFile(id.slice('file:'.length));
      return;
    }
    if (id.startsWith('workspace:')) {
      const workspacePath = id.slice('workspace:'.length);
      setWorkspaceSequences(old => { const next = new Map(old); next.delete(workspacePath); return next; });
      removeWorkspaceFile(workspacePath);
    }
  }, [handleRemoveFile, handleRemoveImage, removeWorkspaceFile, setWorkspaceSequences]);

  const clearImages = useCallback(() => {
    const next = new Map(workspaceSequences);
    workspaceFiles
      .filter((file) => categorize(file) === 'image')
      .forEach((file) => next.delete(file.workspace_path));
    setWorkspaceSequences(next);
    handleRemoveAllImages();
    clearWorkspaceImages();
  }, [clearWorkspaceImages, handleRemoveAllImages, workspaceFiles, workspaceSequences, setWorkspaceSequences]);

  const detachForSubmission = useCallback((): AttachmentDraftTransaction => {
    const restoreImages = detachImagesForSubmission();
    const restoreFiles = detachFilesForSubmission();
    const restoreWorkspaceFiles = detachWorkspaceFiles();
    setWorkspaceSequences(new Map());
    return {
      restore: () => {
        restoreImages();
        restoreFiles();
        restoreWorkspaceFiles();
        setWorkspaceSequences(current => new Map([...workspaceSequences, ...current]));
      },
    };
  }, [detachFilesForSubmission, detachImagesForSubmission, detachWorkspaceFiles, workspaceSequences, setWorkspaceSequences]);

  const imageAttachments = attachments.filter((item) => item.kind === 'image');
  const submissionSnapshot = useMemo(
    () => createAttachmentSubmissionSnapshot(attachments),
    [attachments],
  );
  return {
    attachments,
    submissionSnapshot,
    addLocalFiles,
    addQuotedImage,
    addWorkspaceFile: addWorkspaceAttachment,
    removeAttachment,
    clearImages,
    detachForSubmission,
    isUploading: attachments.some((item) => item.status === 'uploading'),
    hasImages: imageAttachments.length > 0,
    hasQuotedImage: imageAttachments.some((item) => item.source === 'quote'),
    hasFiles: attachments.some((item) => item.kind === 'file'),
    readyImageCount: imageAttachments.filter((item) => item.status === 'ready').length,
    uploadError: imageUploadError || fileUploadError,
    clearUploadErrors: () => {
      clearImageUploadError();
      clearFileUploadError();
    },
  };
}
