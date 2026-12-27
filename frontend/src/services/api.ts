/**
 * API 请求基础配置
 *
 * 401 处理流程（双 Token 无感刷新）：
 * 1. 收到 401 → 调 silentRefresh() 尝试用 refresh_token 换新 token
 * 2. 刷新成功 → 用新 token 重发原请求（用户无感知）
 * 3. 凭证被明确拒绝 → logoutOnce()；临时网络/服务故障保留登录态
 * 4. 并发 401 → 第一个触发刷新，其余排队等新 token 后重发
 *
 * 429 处理流程（状态查询由同步协调器恢复，其他限流弹 toast）：
 * 1. 任务状态查询由 TaskStatusQuery 共享冷却并尊重 Retry-After
 * 2. 生成队列等其他 429 解析业务错误并弹 toast
 * 3. 此拦截器不重发生成操作，避免重复副作用
 */

import axios, { AxiosError, type AxiosInstance, type AxiosRequestConfig, type InternalAxiosRequestConfig } from 'axios';
import { toast } from 'react-hot-toast';
import type { ApiErrorResponse } from '../types/auth';
import { silentRefresh } from '../utils/tokenManager';
import { isAccessTokenExpired } from '../utils/accessToken';

// 优先使用环境变量，默认使用相对路径（适用于同域名部署）
export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || '/api';

export interface RequestOwner {
  userId: string | null;
  orgId: string | null;
}

export class ApiRequestError extends Error {
  constructor(
    public readonly code: string,
    message: string,
    public readonly status?: number,
    public readonly details?: Record<string, unknown>,
    public readonly transport: 'http' | 'timeout' | 'network' = 'http',
    public readonly sendDisposition?: 'rejected' | 'recorded_failure' | 'uncertain',
  ) {
    super(message);
    this.name = 'ApiRequestError';
  }

  get retryAfterMs(): number | undefined {
    const seconds = Number(this.details?.retry_after);
    return Number.isFinite(seconds) && seconds > 0 ? seconds * 1000 : undefined;
  }
}

export function toApiRequestError(error: unknown): ApiRequestError {
  if (error instanceof ApiRequestError) return error;
  if (axios.isAxiosError<ApiErrorResponse>(error)) {
    const apiError = error.response?.data?.error;
    if (apiError?.message) {
      return new ApiRequestError(
        apiError.code || 'API_ERROR', apiError.message,
        error.response?.status, apiError.details, 'http',
      );
    }
    if (error.code === 'ECONNABORTED' || error.code === 'ETIMEDOUT') {
      return new ApiRequestError('REQUEST_TIMEOUT', '请求超时', undefined, undefined, 'timeout');
    }
    if (!error.response) {
      return new ApiRequestError(
        'NETWORK_ERROR', error.message || '网络请求失败', undefined, undefined, 'network',
      );
    }
    return new ApiRequestError(
      'API_ERROR', error.message || '请求失败', error.response.status, undefined, 'http',
    );
  }
  return new ApiRequestError(
    'NETWORK_ERROR', error instanceof Error ? error.message : '网络请求失败',
    undefined, undefined, 'network',
  );
}

// 创建 axios 实例
const api: AxiosInstance = axios.create({
  baseURL: API_BASE_URL,
  timeout: 30000,
  headers: {
    'Content-Type': 'application/json',
  },
});

function assertRequestOwner(config?: AxiosRequestConfig, received = false) {
  const code = received ? 'SESSION_RESPONSE_CHANGED' : 'SESSION_CHANGED';
  // A queued call (including a 401 refresh) must not inherit another session.
  const expected = (config as { expectedOwner?: RequestOwner })?.expectedOwner;
  if (expected) {
    let account: string | null = null;
    try { account = JSON.parse(localStorage.getItem('user') || 'null')?.id ?? null; }
    catch { throw new ApiRequestError(code, '登录状态已改变，请重新核对。', 403); }
    if (account !== expected.userId || localStorage.getItem('current_org_id') !== expected.orgId) {
      throw new ApiRequestError(code, '账号或组织已切换，请重新核对。', 403);
    }
  }
}

// 请求拦截器：添加 token + 企业上下文 + FormData Content-Type 修正
api.interceptors.request.use(
  async (config) => {
    assertRequestOwner(config);
    let token = localStorage.getItem('access_token');
    const isRefreshRequest = config.url?.endsWith('/auth/refresh');
    if (token && !isRefreshRequest && isAccessTokenExpired(token)) {
      try {
        token = await silentRefresh();
      } catch {
        // 保留原 token，让响应拦截器按原有策略处理认证失败。
      }
    }
    assertRequestOwner(config);
    if (token) {
      config.headers.Authorization = `Bearer ${token}`;
    }
    const orgId = localStorage.getItem('current_org_id');
    if (orgId) {
      config.headers['X-Org-Id'] = orgId;
    }
    // FormData 时删除 Content-Type，让浏览器自动设置含 boundary 的 multipart header
    if (config.data instanceof FormData) {
      delete config.headers['Content-Type'];
    }
    return config;
  },
  (error) => Promise.reject(error)
);

// 响应拦截器：401 → silentRefresh → 重发 / 登出
api.interceptors.response.use(
  (response) => {
    assertRequestOwner(response.config, true);
    return response;
  },
  async (error: AxiosError<ApiErrorResponse>) => {
    const originalRequest = error.config as InternalAxiosRequestConfig & { _retry?: boolean };

    assertRequestOwner(originalRequest, true);
    if (error.response?.status === 401 && originalRequest && !originalRequest._retry) {
      originalRequest._retry = true;

      try {
        const newToken = await silentRefresh();
        // 用新 token 重发原请求
        originalRequest.headers.Authorization = `Bearer ${newToken}`;
        return api(originalRequest);
      } catch {
        // silentRefresh 仅在凭证被明确拒绝时登出，这里只需 reject
        return Promise.reject(error);
      }
    }

    // Background status reads share a retry budget; generation queue errors remain visible.
    if (error.response?.status === 429 && originalRequest?.url?.split('?')[0] !== '/tasks/pending') {
      const message = error.response?.data?.error?.message || '请求过于频繁，请稍后再试';
      toast.error(message);
    }

    // 其他错误 → 直接 reject(由调用方处理)
    return Promise.reject(error);
  }
);

/**
 * 通用请求方法
 */
export async function request<T>(config: AxiosRequestConfig & { expectedOwner?: RequestOwner }): Promise<T> {
  try {
    const response = await api.request<T>(config);
    return response.data;
  } catch (error) {
    throw toApiRequestError(error);
  }
}

export default api;
