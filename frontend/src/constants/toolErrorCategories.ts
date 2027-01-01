/** Public tool_step categories only. Never fall back to raw upstream text. */
export const toolErrorCategories = {
  access: '访问权限', arguments: '调用参数', budget: '可用额度', cancelled: '操作取消',
  confirmation: '操作确认', duplicate: '重复调用', execution: '工具执行', policy: '执行规则',
  submission: '请求提交', task: '任务状态', timeout: '执行超时', uncertain: '结果待核实',
  verification: '结果校验',
} as const;

export type ToolErrorCategory = keyof typeof toolErrorCategories;
export const isToolErrorCategory = (value: unknown): value is ToolErrorCategory =>
  typeof value === 'string' && Object.hasOwn(toolErrorCategories, value);
