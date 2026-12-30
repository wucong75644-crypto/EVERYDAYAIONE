import type { SkillAssetSummary, SkillTemplateVariable } from '../services/skillAdmin';
import { scopeLabels, type SkillToolScope } from '../services/skillScope';

export function SkillScopeSummary({ metadata, assets, variables }: {
  metadata: Record<string, unknown>; assets?: SkillAssetSummary[]; variables?: Record<string, SkillTemplateVariable>;
}) {
  const scope = metadata.tool_scope as SkillToolScope | undefined;
  const required = Array.isArray(metadata.required_capabilities) ? metadata.required_capabilities : [];
  const allowed = Array.isArray(metadata.allowed_capabilities) ? metadata.allowed_capabilities : [];
  const tools = Array.isArray(metadata.allowed_tool_names) ? metadata.allowed_tool_names : [];
  const capabilities = allowed.length ? allowed : required;
  const legacy = capabilities.length
    ? '旧版能力限制 ' + capabilities.join('、') + (tools.length ? '，同时限于 ' + tools.join('、') : '')
    : metadata.tool_policy === 'platform' ? scopeLabels.inherit
    : tools.length ? `仅可使用已配置的 ${tools.length} 个工具（${tools.join('、')}）` : '不能调用工具，只能根据已有内容回答。';
  return <div className="space-y-1 break-words text-xs leading-5">
    <p>工具范围 · {scope ? scopeLabels[scope.mode] : legacy}
      {scope?.mode === 'subset' && ' · ' + scope.names.join('、')}</p>
    <p>必要能力 · {required.join('、') || '未指定'}</p>
    <p>组织、成员权限和操作审批仍然生效。</p>
    {!!assets?.length && <section aria-label="附件摘要">
      <h4 className="font-medium">附件与模板（{assets.length}）</h4>
      {assets.map(asset => <div key={asset.id}>
        <p>{asset.name} · {asset.format?.toUpperCase()} · {asset.bytes} 字节 · {asset.loading === 'on_demand' ? '按需读取' : '随正文加载'}</p>
        <p>{asset.summary}</p>
      </div>)}
    </section>}
    {variables && !!Object.keys(variables).length && <p>
      模板变量 · {Object.entries(variables).map(([name, v]) => name + ' ← ' + v.source).join('、')}
    </p>}
  </div>;
}
