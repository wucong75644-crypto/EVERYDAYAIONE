import { useDraftScope, useDraftState } from './useDraftSlot';
/**
 * 图片上传 Hook
 *
 * 处理图片选择、上传、预览和删除（支持多图片）
 */

import { uploadImageFile } from '../services/upload';
import { pickOriginalImageUrl, toDisplayThumbnailUrl, toOriginalImageUrl } from '../utils/imageUrlRules';
import { logger } from '../utils/logger';
import type { QuotedImageInput } from '../components/chat/attachments/ChatAttachment.types';

export interface UploadedImage {
  id: string; // 唯一标识
  /** 统一聊天附件顺序（由 useChatAttachments 分配）。 */
  sequence?: number;
  file: File;
  preview: string; // ObjectURL 预览（本地 blob:// URL，性能优于 base64）；引用图直接用 CDN URL
  url: string | null; // 上传后的公网URL
  original_url?: string;
  thumbnail_url?: string;
  preview_url?: string;
  download_url?: string;
  asset_id?: string;
  source_message_id?: string;
  source_content_index?: number;
  source_task_id?: string;
  isUploading: boolean;
  error: string | null;
  isQuoted?: boolean; // 是否为引用图片（来自 AI 生成图片的引用，无需上传）
  // 工作区双写后由后端返回，前端构造 ImagePart 时透传给消息
  workspace_path?: string;
  name?: string;
  mime_type?: string;
  size?: number;
}

export function useImageUpload() {
  const [images, setImages] = useDraftState<UploadedImage[]>([]);
  const owner = useDraftScope()?.owner;
  const [uploadError, setUploadError] = useDraftState<string | null>(null, false);

  // 文件校验常量
  const DEFAULT_MAX_FILE_SIZE = 10 * 1024 * 1024; // 10MB（默认）
  const ALLOWED_TYPES = ['image/jpeg', 'image/jpg', 'image/png', 'image/webp'];

  /**
   * 校验单个文件
   */
  const validateFile = (file: File, maxFileSizeMB?: number): string | null => {
    const maxFileSize = maxFileSizeMB ? maxFileSizeMB * 1024 * 1024 : DEFAULT_MAX_FILE_SIZE;

    if (file.size > maxFileSize) {
      const sizeMB = maxFileSizeMB || 10;
      return `图片大小不能超过 ${sizeMB}MB`;
    }
    if (!ALLOWED_TYPES.includes(file.type)) {
      return '仅支持 JPG、PNG、WebP 格式的图片';
    }
    return null;
  };

  /**
   * 处理图片文件列表
   */
  const handleImageFiles = async (
    files: FileList | File[],
    maxImages?: number,
    maxFileSizeMB?: number,
    sequenceByFile?: ReadonlyMap<File, number>,
  ) => {
    const fileArray = Array.from(files);

    // 清除之前的错误
    setUploadError(null);

    // 检查数量限制
    const currentCount = images.length;
    const newCount = fileArray.length;
    const totalCount = currentCount + newCount;

    if (maxImages && totalCount > maxImages) {
      setUploadError(`最多只能上传 ${maxImages} 张图片，当前已有 ${currentCount} 张`);
      return;
    }

    // 校验所有文件
    for (const file of fileArray) {
      const error = validateFile(file, maxFileSizeMB);
      if (error) {
        setUploadError(error);
        return;
      }
    }

    // 为每个文件创建记录并开始上传
    const newImages: UploadedImage[] = fileArray.map((file) => ({
      id: `${Date.now()}-${Math.random()}`,
      sequence: sequenceByFile?.get(file),
      file,
      preview: '', // 稍后填充
      url: null,
      isUploading: true,
      error: null,
    }));

    setImages((prev) => [...prev, ...newImages]);

    // 逐个处理图片（读取预览 + 上传）
    for (const newImage of newImages) {
      try {
        // 使用 ObjectURL（性能优于 base64，内存占用更小）
        const preview = URL.createObjectURL(newImage.file);

        // 更新预览（立即显示）
        setImages((prev) =>
          prev.map((img) => (img.id === newImage.id ? { ...img, preview } : img))
        );

        // 使用 FormData 上传到服务器（避免 base64 编码 33% 体积膨胀）
        const uploadResult = await uploadImageFile(newImage.file, owner);

        // 预加载 CDN 图片，确保发送消息时图片已在浏览器缓存中
        new Image().src = uploadResult.url;

        // 更新URL和状态（透传后端返回的 workspace_path/name/mime_type/size）
        setImages((prev) =>
          prev.map((img) =>
            img.id === newImage.id
              ? {
                  ...img,
                  url: toOriginalImageUrl(uploadResult.url),
                  original_url: pickOriginalImageUrl(uploadResult.original_url, uploadResult.url),
                  thumbnail_url: uploadResult.thumbnail_url,
                  preview_url: pickOriginalImageUrl(uploadResult.preview_url, uploadResult.original_url, uploadResult.download_url, uploadResult.url),
                  download_url: pickOriginalImageUrl(uploadResult.download_url, uploadResult.original_url, uploadResult.preview_url, uploadResult.url),
                  isUploading: false,
                  workspace_path: uploadResult.workspace_path,
                  name: uploadResult.name,
                  mime_type: uploadResult.mime_type,
                  size: uploadResult.size,
                }
              : img
          )
        );
      } catch (error) {
        logger.error('imageUpload', '图片上传失败', error);
        setImages((prev) =>
          prev.map((img) =>
            img.id === newImage.id
              ? { ...img, isUploading: false, error: '上传失败' }
              : img
          )
        );
      }
    }
  };

  /**
   * 处理图片选择（从文件输入框）
   */
  const handleImageSelect = async (
    e: React.ChangeEvent<HTMLInputElement>,
    maxImages?: number,
    maxFileSizeMB?: number
  ) => {
    const files = e.target.files;
    if (!files || files.length === 0) return;

    await handleImageFiles(files, maxImages, maxFileSizeMB);

    // 清空 input 以允许重复选择同一文件
    e.target.value = '';
  };

  /**
   * 处理拖拽上传
   */
  const handleImageDrop = async (files: FileList, maxImages?: number, maxFileSizeMB?: number) => {
    await handleImageFiles(files, maxImages, maxFileSizeMB);
  };

  /**
   * 处理粘贴上传
   */
  const handleImagePaste = async (e: ClipboardEvent, maxImages?: number, maxFileSizeMB?: number) => {
    const items = e.clipboardData?.items;
    if (!items) return;

    const imageFiles: File[] = [];
    for (let i = 0; i < items.length; i++) {
      const item = items[i];
      if (item.type.indexOf('image') !== -1) {
        const file = item.getAsFile();
        if (file) imageFiles.push(file);
      }
    }

    if (imageFiles.length > 0) {
      e.preventDefault();
      await handleImageFiles(imageFiles, maxImages, maxFileSizeMB);
    }
  };

  /**
   * 移除单张图片
   */
  const handleRemoveImage = (imageId: string) => {
    setImages((prev) => {
      const imageToRemove = prev.find((img) => img.id === imageId);
      // 清理 ObjectURL 防止内存泄漏
      if (imageToRemove?.preview.startsWith('blob:')) {
        URL.revokeObjectURL(imageToRemove.preview);
      }
      return prev.filter((img) => img.id !== imageId);
    });
    setUploadError(null);
  };

  /**
   * 移除所有图片
   */
  const handleRemoveAllImages = () => {
    // 提取需要释放的 URL（在清空状态之前）
    const urlsToRevoke = images.map((img) => img.preview).filter((url) => url.startsWith('blob:'));

    // 清空状态，让 UI 立即响应（输入框变空）
    setImages([]);
    setUploadError(null);

    // 延迟释放内存（30秒后），确保消息列表中的图片已经渲染完成
    if (urlsToRevoke.length > 0) {
      setTimeout(() => {
        urlsToRevoke.forEach((url) => {
          URL.revokeObjectURL(url);
          logger.debug('imageUpload', 'Revoked ObjectURL', url.slice(0, 50));
        });
      }, 30000); // 30秒延迟
    }
  };

  /** 提交时暂时移出图片；返回的函数可在明确拒绝时无损合并恢复。 */
  const detachImagesForSubmission = (): (() => void) => {
    const snapshot = images;
    setImages([]);
    setUploadError(null);
    const urlsToRevoke = snapshot
      .map((image) => image.preview)
      .filter((url) => url.startsWith('blob:'));
    const cleanupTimer = urlsToRevoke.length > 0
      ? window.setTimeout(() => urlsToRevoke.forEach(URL.revokeObjectURL), 30000)
      : undefined;

    return () => {
      if (cleanupTimer !== undefined) window.clearTimeout(cleanupTimer);
      setImages((current) => {
        const currentIds = new Set(current.map((image) => image.id));
        return [...snapshot.filter((image) => !currentIds.has(image.id)), ...current];
      });
    };
  };

  /**
   * 添加引用图片（已有 CDN URL，无需上传）
   * - 支持多张引用图，同一 URL 不重复添加
   * - 引用图 preview 可使用缩略图，url/original_url 始终使用原图
   */
  const addQuotedImage = (input: QuotedImageInput | string, legacyThumbnailUrl?: string) => {
    const quotedInput: QuotedImageInput = typeof input === 'string'
      ? { url: input, thumbnailUrl: legacyThumbnailUrl }
      : input;
    const originalUrl = toOriginalImageUrl(quotedInput.url);
    if (!originalUrl) {
      setUploadError('无法引用缩略图，请打开原图后再引用');
      return;
    }
    setImages((prev) => {
      // Display URLs rotate and may be shared by multiple message blocks.
      const duplicate = prev.some(img => {
        if (!img.isQuoted || img.asset_id !== quotedInput.assetId ||
            img.source_message_id !== quotedInput.sourceMessageId ||
            img.source_content_index !== quotedInput.sourceContentIndex ||
            img.source_task_id !== quotedInput.sourceTaskId) return false;
        return Boolean(quotedInput.assetId || (quotedInput.sourceMessageId &&
          Number.isInteger(quotedInput.sourceContentIndex)));
      });
      if (duplicate) return prev;
      const quotedImage: UploadedImage = {
        id: `quoted-${crypto.randomUUID()}`,
        file: new File([], 'quoted-image'),
        preview: toDisplayThumbnailUrl(quotedInput.thumbnailUrl, originalUrl),
        url: originalUrl,
        original_url: originalUrl,
        thumbnail_url: quotedInput.thumbnailUrl,
        preview_url: originalUrl,
        download_url: originalUrl,
        asset_id: quotedInput.assetId,
        source_message_id: quotedInput.sourceMessageId,
        source_content_index: quotedInput.sourceContentIndex,
        source_task_id: quotedInput.sourceTaskId,
        sequence: quotedInput.sequence,
        workspace_path: quotedInput.workspacePath,
        name: quotedInput.name,
        mime_type: quotedInput.mimeType,
        size: quotedInput.size,
        isUploading: false,
        error: null,
        isQuoted: true,
      };
      // 引用图放在最前面
      return [quotedImage, ...prev];
    });
    setUploadError(null);
  };

  /**
   * 清除上传错误
   */
  const clearUploadError = () => {
    setUploadError(null);
  };

  // 计算派生状态
  const isUploading = images.some((img) => img.isUploading);
  const hasImages = images.length > 0;
  const hasQuotedImage = images.some((img) => img.isQuoted);

  return {
    images, // 所有图片记录
    isUploading, // 是否有图片正在上传
    uploadError, // 上传错误信息
    hasImages, // 是否有图片
    hasQuotedImage, // 是否有引用图片
    handleImageSelect, // 文件选择处理
    handleImageDrop, // 拖拽上传处理
    handleImagePaste, // 粘贴上传处理
    handleImageFiles, // 通用 File[] 入口（供 InputArea handleUnifiedFiles 统一分流后调用）
    handleRemoveImage, // 移除单张图片
    handleRemoveAllImages, // 移除所有图片
    detachImagesForSubmission, // 提交事务：立即移出并支持明确拒绝恢复
    addQuotedImage, // 添加引用图片
    clearUploadError, // 清除错误
  };
}
