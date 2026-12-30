import { useState } from 'react';
import type { Catalog, Change, Ticket } from '../../services/managedMcp';

interface Props {
  ticket: Ticket;
  catalog: Catalog;
  label: string;
  retry: (ticket: Ticket, change: Change) => void;
}

export default function McpRetry({ ticket, catalog, label, retry }: Props) {
  const [selected, setSelected] = useState<string[]>([]);
  const row = catalog.instances.find(r => r.instance_id === ticket.instance_id);
  const profile = catalog.profiles.find(p => p.profile_id === ticket.profile_id);
  const { action } = ticket;
  const exact = selected.length === ticket.digests?.length && selected.every(d => ticket.digests?.includes(d));
  return <form className="mt-3 space-y-2" autoComplete="off" onSubmit={event => {
    event.preventDefault();
    switch (action) {
      case 'install':
        if (profile) retry(ticket, {action:'install', profile_id:profile.profile_id, profile_version:profile.profile_version});
        return;
      case 'rotate': {
        const input = event.currentTarget.elements.namedItem('credential') as HTMLInputElement;
        const credential = input.value;
        input.value = '';
        if (credential) retry(ticket, {action:'rotate', credential});
        return;
      }
      case 'approve':
        if (exact && row?.snapshot_digest) retry(ticket, {action:'approve', snapshot_digest:row.snapshot_digest, digests:selected});
        return;
      case 'probe': case 'discover': case 'disable': case 'enable': case 'revoke': case 'uninstall':
        retry(ticket, {action});
    }
  }}>
    <p>未查到回执，原请求仍可能到达。请核对{label}目标和版本后再决定是否重试。</p>
    <p className="text-xs">{row ? `修订 ${row.revision}` : profile?.label} · 配置版本 {row?.profile_version ?? profile?.profile_version}</p>
    {action === 'rotate' && <input name="credential" required type="password" autoComplete="new-password"
      pattern="[!-~]+" maxLength={4096} aria-label="重新输入原凭证" placeholder="重新输入原凭证"
      className="w-full rounded-lg border border-border-default bg-transparent px-3 py-2" />}
    {action === 'approve' && row && <fieldset className="min-w-0 space-y-1">
      <legend>请重新选择原批准范围。保存将替换全部批准，空范围会停用实例。</legend>
      <p className="text-xs">完整快照 {row.snapshot_digest}</p>
      {row.tools.map(tool => <label className="block" key={tool.digest}>
        <input type="checkbox" checked={selected.includes(tool.digest)} onChange={event => setSelected(event.target.checked
          ? [...selected,tool.digest] : selected.filter(d => d !== tool.digest))} />
        <bdi>{tool.remote_name}</bdi> · {ticket.digests?.includes(tool.digest) ? '原选择' : '原未选择'}
      </label>)}
    </fieldset>}
    <button type="submit" className="rounded-lg border border-border-default px-3 py-2 disabled:opacity-50"
      disabled={action === 'approve' && !exact}>同号重试{label}</button>
  </form>;
}
