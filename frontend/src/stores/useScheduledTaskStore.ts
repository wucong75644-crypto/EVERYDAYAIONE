/**
 * 定时任务状态管理（Zustand）
 *
 * 设计文档: docs/document/UI_定时任务面板设计.md §七
 */
import { create } from 'zustand';
import type {
  ScheduledTask,
  ScheduledTaskDraft,
  TaskRun,
  CreateTaskDto,
  UpdateTaskDto,
} from '../types/scheduledTask';
import { scheduledTaskService } from '../services/scheduledTask';
import { logger } from '../utils/logger';

type ViewMode = 'default' | 'mine' | 'dept';

interface ScheduledTaskState {
  tasks: ScheduledTask[];
  loading: boolean;
  error: string | null;

  /** 当前视图模式 */
  viewMode: ViewMode;
  /** 视图模式为 dept 时的部门 ID */
  viewDeptId: string | null;

  /** 当前展开/编辑的任务 ID */
  expandedTaskId: string | null;

  /** 执行历史缓存 (task_id → runs) */
  runs: Record<string, TaskRun[]>;

  // ── Actions ──
  fetchTasks: (options?: { quiet?: boolean }) => Promise<void>;
  setViewMode: (mode: ViewMode, deptId?: string) => void;
  setExpandedTaskId: (id: string | null) => void;

  createTask: (dto: CreateTaskDto) => Promise<ScheduledTask | null>;
  /** 返回待确认的修订草稿；确认前不修改运行中的任务。 */
  updateTask: (id: string, dto: UpdateTaskDto) => Promise<ScheduledTaskDraft | null>;
  deleteTask: (id: string) => Promise<boolean>;

  pauseTask: (id: string) => Promise<boolean>;
  resumeTask: (id: string) => Promise<boolean>;
  runTaskNow: (id: string) => Promise<boolean>;

  fetchRuns: (taskId: string) => Promise<void>;

  // ── 乐观更新 ──
  optimisticAdd: (task: ScheduledTask) => void;
  optimisticRemove: (id: string) => void;
  optimisticUpdate: (id: string, partial: Partial<ScheduledTask>) => void;

  /** 清除（退出登录时） */
  clear: () => void;
}

// 拒绝在换身份、换视图或删除后迟到的响应，避免重新展示已失效的正文。
let listRequest = 0;
const historyRequests = new Map<string, symbol>();

export const useScheduledTaskStore = create<ScheduledTaskState>((set, get) => ({
  tasks: [],
  loading: false,
  error: null,
  viewMode: 'default',
  viewDeptId: null,
  expandedTaskId: null,
  runs: {},

  fetchTasks: async (options) => {
    const request = ++listRequest;
    if (!options?.quiet) set({ loading: true, error: null });
    try {
      const { viewMode, viewDeptId } = get();
      const tasks = await scheduledTaskService.list(viewMode, viewDeptId || undefined);
      if (request !== listRequest) return;
      const visible = new Set(tasks.map((task) => task.id));
      for (const id of historyRequests.keys()) if (!visible.has(id)) historyRequests.delete(id);
      set((state) => ({
        tasks, loading: false, error: null,
        expandedTaskId: state.expandedTaskId && visible.has(state.expandedTaskId) ? state.expandedTaskId : null,
        runs: Object.fromEntries(Object.entries(state.runs).filter(([id]) => visible.has(id))),
      }));
    } catch (error) {
      if (request !== listRequest) return;
      historyRequests.clear();
      logger.error('scheduled-task', 'fetchTasks failed', error);
      set({ tasks: [], runs: {}, expandedTaskId: null, error: '加载定时任务失败', loading: false });
    }
  },

  setViewMode: (mode, deptId) => {
    historyRequests.clear();
    set({ viewMode: mode, viewDeptId: deptId || null, tasks: [], runs: {}, expandedTaskId: null });
    get().fetchTasks();
  },

  setExpandedTaskId: (id) => set({ expandedTaskId: id }),

  createTask: async (dto) => {
    try {
      const task = await scheduledTaskService.create(dto);
      get().optimisticAdd(task);
      return task;
    } catch (error) {
      logger.error('scheduled-task', 'createTask failed', error);
      return null;
    }
  },

  updateTask: async (id, dto) => {
    try {
      return await scheduledTaskService.update(id, dto);
    } catch (error) {
      logger.error('scheduled-task', 'updateTask failed', error);
      return null;
    }
  },

  deleteTask: async (id) => {
    try {
      const change = await scheduledTaskService.delete(id);
      if (change.status !== 'applied' || change.operation !== 'delete'
        || change.resource_type !== 'scheduled_task' || change.resource_id !== id) return false;
      get().optimisticRemove(id);
      return true;
    } catch (error) {
      logger.error('scheduled-task', 'deleteTask failed', error);
      return false;
    }
  },

  pauseTask: async (id) => {
    get().optimisticUpdate(id, { status: 'paused' });
    try {
      await scheduledTaskService.pause(id);
      return true;
    } catch (error) {
      logger.error('scheduled-task', 'pauseTask failed', error);
      // 回滚
      get().fetchTasks();
      return false;
    }
  },

  resumeTask: async (id) => {
    get().optimisticUpdate(id, { status: 'active' });
    try {
      await scheduledTaskService.resume(id);
      // 重拉以同步 next_run_at
      const task = await scheduledTaskService.get(id);
      get().optimisticUpdate(id, task);
      return true;
    } catch (error) {
      logger.error('scheduled-task', 'resumeTask failed', error);
      get().fetchTasks();
      return false;
    }
  },

  runTaskNow: async (id) => {
    try {
      await scheduledTaskService.runNow(id);
      // 标记为执行中
      get().optimisticUpdate(id, { status: 'running' });
      return true;
    } catch (error) {
      logger.error('scheduled-task', 'runTaskNow failed', error);
      return false;
    }
  },

  fetchRuns: async (taskId) => {
    if (!get().tasks.some((task) => task.id === taskId)) return;
    const token = Symbol();
    historyRequests.set(taskId, token);
    try {
      const rows = await scheduledTaskService.listRuns(taskId);
      if (historyRequests.get(taskId) !== token) return;
      if (rows.some((row) => 'archived_at' in row)) {
        get().optimisticRemove(taskId);
        return;
      }
      const runs = rows.filter((run): run is TaskRun => run.task_id === taskId && !('archived_at' in run));
      set((state) => ({ runs: { ...state.runs, [taskId]: runs } }));
    } catch (error) {
      if (historyRequests.get(taskId) !== token) return;
      const runs = { ...get().runs };
      delete runs[taskId];
      set({ runs, expandedTaskId: null });
      logger.error('scheduled-task', 'fetchRuns failed', error);
    } finally {
      if (historyRequests.get(taskId) === token) historyRequests.delete(taskId);
    }
  },

  optimisticAdd: (task) => {
    set((state) => ({ tasks: [task, ...state.tasks] }));
  },

  optimisticRemove: (id) => {
    listRequest++;
    historyRequests.delete(id);
    const runs = { ...get().runs };
    delete runs[id];
    set((state) => ({
      runs, loading: false,
      tasks: state.tasks.filter((t) => t.id !== id),
      expandedTaskId: state.expandedTaskId === id ? null : state.expandedTaskId,
    }));
  },

  optimisticUpdate: (id, partial) => {
    set((state) => ({
      tasks: state.tasks.map((t) => (t.id === id ? { ...t, ...partial } : t)),
    }));
  },

  clear: () => {
    listRequest++;
    historyRequests.clear();
    set({
      tasks: [],
      loading: false,
      error: null,
      viewMode: 'default',
      viewDeptId: null,
      expandedTaskId: null,
      runs: {},
    });
  },
}));
