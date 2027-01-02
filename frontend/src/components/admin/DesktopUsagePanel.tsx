import { useEffect, useState } from 'react';
import { listMembers } from '../../services/org';
import { desktopUsage, summary, type Period, type ReceiptGroup } from '../../services/desktopUsage';

const money = (value: number | null, scale: number) =>
  value == null ? '—' : (value / scale).toLocaleString('zh-CN', { maximumFractionDigits: scale === 1e9 ? 9 : 6 });
const control = 'rounded-lg border border-[var(--s-border-default)] bg-[var(--s-bg-primary)] px-3 py-2';

export default function DesktopUsagePanel({ orgId, userId }: { orgId: string; userId: string }) {
  const [period, setPeriod] = useState<Period>('今日');
  const [revision, refresh] = useState(0);
  return (
    <section className="space-y-4 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="mr-auto text-lg font-semibold">小蓝聊天成本</h2>
        {(['今日', '近7天', '本月'] as const).map(item => (
          <button type="button" className={control + ' aria-pressed:text-[var(--s-accent)] aria-pressed:border-current'}
            key={item} aria-pressed={item === period} onClick={() => setPeriod(item)}>{item}</button>
        ))}
        <button type="button" className={control} onClick={() => refresh(n => n + 1)}>刷新</button>
      </div>
      <p>按北京时间统计所选时段内创建的已结算聊天订单。成本只汇总有记录的订单，节省额以相同用量的无缓存费用为基准。</p>
      <Report key={JSON.stringify([orgId,userId,period,revision])} period={period} userId={userId} orgId={orgId} />
    </section>
  );
}

function Report({ period, orgId, userId }: { period: Period; orgId: string; userId: string }) {
  const [rows, setRows] = useState<ReceiptGroup[] | null>();
  const [names, setNames] = useState(new Map<string,string>());
  const [model, setModel] = useState('');
  const [user, setUser] = useState('');
  useEffect(() => {
    const ctrl = new AbortController();
    desktopUsage(period, ctrl.signal, {orgId,userId}).then(data => {
      if (ctrl.signal.aborted) return;
      setRows(data);
      if (data.length) listMembers(orgId).then(members => {
        if (!ctrl.signal.aborted) setNames(new Map(members.map(m => [String(m.user_id), m.nickname])));
      }).catch(() => { /* 离职或无法查询姓名时保留编号 */ });
    }).catch(() => { if (!ctrl.signal.aborted) setRows(null); });
    return () => ctrl.abort();
  }, [period, orgId, userId]);
  if (rows === undefined) return <p role="status">正在查询…</p>;
  if (rows === null) return <p role="alert">查询失败，请确认企业管理权限或稍后刷新。</p>;
  if (!rows.length) return <p>该时段暂无已结算聊天订单。</p>;
  const label = (id: string) => names.get(String(id)) ? names.get(String(id)) + ' · ' + id : id;
  const selected = rows.filter(r => (!model || r.model_id === model) && (!user || String(r.user_id) === user));
  const total = summary(selected);
  const negative = (r: ReturnType<typeof summary>) => (r.savedCny ?? 0) < 0 || (r.savedKie ?? 0) < 0;
  const columns = ['员工','模型','请求','命中率','覆盖率','输入','读取','写入','输出','含思考量','百炼估算（元）','节省（元）','KIE credits','节省 credits','员工积分'];
  return <>
    <div className="flex flex-wrap gap-2">
      <select aria-label="模型" className={control + ' max-w-full'} value={model} onChange={e => setModel(e.target.value)}>
        <option value="">全部模型</option>
        {[...new Set(rows.map(r => r.model_id))].map(id => <option key={id}>{id}</option>)}
      </select>
      <select aria-label="员工" className={control + ' max-w-full'} value={user} onChange={e => setUser(e.target.value)}>
        <option value="">全部员工</option>
        {[...new Set(rows.map(r => r.user_id))].map(id => <option key={id} value={id}>{label(id)}</option>)}
      </select>
    </div>
    {!selected.length ? <p>没有匹配的订单。</p> : <>
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        {[
          ['订单数', total.requests], ['员工实扣积分', total.credits], ['缓存命中率', total.hits], ['统计覆盖率', total.coverage],
          ['百炼估算成本（元）', money(total.cny, 1e9)], ['百炼估算节省（元）', money(total.savedCny, 1e9)],
          ['KIE 成本（credits）', money(total.kie, 1e6)], ['KIE 估算节省（credits）', money(total.savedKie, 1e6)],
        ].map(([title,value]) => <div key={title} className="rounded-xl bg-[var(--s-bg-primary)] p-4">
          <div className="text-[var(--s-text-secondary)]">{title}</div>
          <div className="mt-1 break-all text-lg font-semibold tabular-nums">{value ?? '—'}</div>
        </div>)}
      </div>
      {!total.comparable && <p role="status">{total.incomplete ? '部分采购成本缺失' : '无缓存对照数据不完整'}，暂不汇总节省额。</p>}
      {selected.some(r => negative(summary([r]))) && <p role="alert">部分员工模型组合的成本高于无缓存估算，请核查负节省记录。</p>}
      <div className="overflow-x-auto rounded-xl bg-[var(--s-bg-primary)]">
        <table className="w-full whitespace-nowrap text-right tabular-nums">
          <thead><tr>{columns.map(c => <th key={c} className="p-3">{c}</th>)}</tr></thead>
          <tbody>{selected.map(r => {
            const s = summary([r]);
            return <tr key={JSON.stringify([r.user_id,r.model_id,r.alias])} className="border-t border-[var(--s-border-default)]">
              {[label(r.user_id), r.alias + ' · ' + r.model_id, r.requests, s.hits, s.coverage,
                r.prompt_tokens, r.cached_tokens, r.cache_creation_input_tokens, r.completion_tokens,
                r.reasoning_tokens, money(s.cny,1e9), money(s.savedCny,1e9), money(s.kie,1e6),
                money(s.savedKie,1e6), r.credits].map((v,i) => <td key={columns[i]} className="p-3">{v ?? '—'}</td>)}
            </tr>;
          })}</tbody>
        </table>
      </div>
      <p>命中率按有统计的输入词元加权。覆盖率按提供读取统计的订单数计算。— 表示没有对应数据或不适用。</p>
    </>}
  </>;
}
