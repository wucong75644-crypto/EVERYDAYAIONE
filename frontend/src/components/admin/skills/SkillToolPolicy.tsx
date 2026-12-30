import type { DraftContent } from '../../../services/skillAdmin';
import { scopeLabels, type SkillToolScope } from '../../../services/skillScope';
import { SkillScopeSummary } from '../../SkillScopeSummary';
import { inputVariants } from '../../ui/Input';
import { Button } from '../../ui/Button';

const lines = (value: string) => value.split('\n').map(line => line.trim()).filter(Boolean);

export function SkillToolPolicy({ content, busy, onChange }: {
  content: DraftContent; busy: boolean; onChange: (value: DraftContent) => void;
}) {
  const metadata = content.catalog_metadata;
  const scope = metadata.tool_scope as SkillToolScope | undefined;
  const required = Array.isArray(metadata.required_capabilities) ? metadata.required_capabilities : [];
  const update = (next: SkillToolScope, capabilities = required) => {
    const copy = { ...metadata };
    delete copy.allowed_tool_names;
    delete copy.allowed_capabilities;
    delete copy.tool_policy;
    onChange({ ...content, catalog_metadata: { ...copy, tool_scope: next, required_capabilities: capabilities } });
  };
  return <fieldset disabled={busy} aria-label="Skill 工具权限" className="space-y-3 rounded-md border border-[var(--s-border-default)] p-3 text-sm">
    <legend className="px-1 font-medium">工具权限</legend>
    {!scope && <>
      <SkillScopeSummary metadata={metadata} />
      <p className="text-xs">保留旧版声明，选择新范围后替换原工具和能力限制。历史版本不变。</p>
      {metadata.tool_policy !== 'platform' && <Button type="button" variant="secondary" size="sm" disabled={busy}
        onClick={() => update({ mode: 'inherit' })}>改用当前会话权限</Button>}
    </>}
    <div className="flex flex-wrap gap-3">{(['inherit', 'subset', 'none'] as const).map(mode =>
      <label key={mode} className="flex items-center gap-1.5">
        <input type="radio" name="skill-tool-scope" checked={scope?.mode === mode}
          onChange={() => update(mode === 'subset'
            ? { mode, names: Array.isArray(metadata.allowed_tool_names) ? metadata.allowed_tool_names : [] }
            : { mode })} />{scopeLabels[mode]}
      </label>)}</div>
    {scope?.mode === 'subset' && <label className="block">工具标识（每行一个）
      <textarea className={inputVariants()} defaultValue={scope.names.join('\n')} placeholder="file_search"
        onChange={e => update({ mode: 'subset', names: lines(e.target.value) })} />
    </label>}
    {scope && <>
      <label className="block">必要能力（每行一个）
        <textarea className={inputVariants()} defaultValue={required.join('\n')} placeholder="workspace.file.search"
          onChange={e => update(scope, lines(e.target.value))} />
      </label>
      <p className="text-xs text-[var(--s-text-secondary)]">必要能力缺失时无法启用。填写标识不会授予权限，实际可用性由平台核验。</p>
    </>}
  </fieldset>;
}
