export type SkillToolScope = { mode: 'inherit' | 'none' } | { mode: 'subset'; names: string[] };
export const scopeLabels = { inherit: '继承当前执行环境权限', subset: '仅限指定工具', none: '禁用工具' };

export function scopeError(metadata: Record<string, unknown>) {
  const scope = metadata.tool_scope as SkillToolScope | undefined;
  if (!scope) return '';
  const required = metadata.required_capabilities as string[] | undefined;
  if (scope.mode === 'none' && required?.length) return '禁用工具前请清空必要能力。';
  if (scope.mode === 'subset') {
    if (!scope.names.length) return '请至少指定一个工具。';
    if (scope.names.some(name => !/^[a-zA-Z0-9_-]{1,200}$/.test(name))) return '工具标识仅支持字母、数字、下划线和连字符。';
    if (new Set(scope.names).size !== scope.names.length) return '请移除重复的工具标识。';
  }
  if (required?.some(key => !/^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$/.test(key))) return '请填写完整的必要能力标识，例如 workspace.file.search。';
  return '';
}
