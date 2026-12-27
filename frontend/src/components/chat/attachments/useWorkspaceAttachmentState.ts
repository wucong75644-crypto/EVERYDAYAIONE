import { useDraftState } from '../../../hooks/useDraftSlot';
import { useCallback } from 'react';
import type { WorkspaceFile } from '../../../services/workspace';
import { categorize } from '../../../utils/fileCategory';

export function useWorkspaceAttachmentState() {
  const [workspaceFiles, setWorkspaceFiles] = useDraftState<WorkspaceFile[]>([]);

  const addWorkspaceFile = useCallback((file: WorkspaceFile) => {
    setWorkspaceFiles((current) => current.some(
      (item) => item.workspace_path === file.workspace_path,
    ) ? current : [...current, file]);
  }, [setWorkspaceFiles]);

  const removeWorkspaceFile = useCallback((workspacePath: string) => {
    setWorkspaceFiles((current) => current.filter(
      (file) => file.workspace_path !== workspacePath,
    ));
  }, [setWorkspaceFiles]);

  const consumeWorkspaceFiles = useCallback(() => setWorkspaceFiles([]), [setWorkspaceFiles]);

  const clearWorkspaceImages = useCallback(() => {
    setWorkspaceFiles((current) => current.filter((file) => categorize(file) !== 'image'));
  }, [setWorkspaceFiles]);

  const detachWorkspaceFiles = useCallback(() => {
    const snapshot = workspaceFiles;
    setWorkspaceFiles([]);
    return () => setWorkspaceFiles((current) => {
      const currentPaths = new Set(current.map((file) => file.workspace_path));
      return [
        ...snapshot.filter((file) => !currentPaths.has(file.workspace_path)),
        ...current,
      ];
    });
  }, [workspaceFiles, setWorkspaceFiles]);

  return {
    workspaceFiles,
    addWorkspaceFile,
    removeWorkspaceFile,
    consumeWorkspaceFiles,
    clearWorkspaceImages,
    detachWorkspaceFiles,
  };
}
