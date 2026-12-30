import { describe, expect, it } from 'vitest';
import { parseContentPart, parseContentParts } from '../../schemas/messageProtocol';
import type { ToolStepPart } from '../../types/message';
import { projectToolSteps, restoreToolSteps } from '../toolStepProjection';

const preview = { type: 'tool_step', tool_call_id: 'one', tool_name: 'search', status: 'running' } as const;
const receipt = (source_ref: string, status: ToolStepPart['status'] = 'completed'): ToolStepPart => ({
  ...preview, status, output: 'equal',
  business_facts: { business_status: 'unknown', coverage: 'unknown', dispatch: 'started', source_ref },
});

describe('tool step projection', () => {
  it('upgrades an unbound preview and keeps other running sources and tools separate', () => {
    const other = { ...receipt('a'), tool_name: 'other' };
    const blocks = [preview, receipt('a', 'running'), receipt('b'), receipt('a'), receipt('a'), other];
    expect(restoreToolSteps(blocks)).toEqual([receipt('a'), receipt('b'), other]);
    expect([...projectToolSteps(blocks).keys()]).toEqual([0, 2, 5]);
  });

  it('keeps repeated independent tables, preserving historical source positions', () => {
    const table = { type: 'text', text: '|A|B|\n|---|---|\n|a|b|\n' } as const;
    const blocks = [receipt('a'), table, receipt('a'), table, receipt('b')];
    const history = parseContentParts(blocks);
    expect(history).toEqual(blocks);
    expect([...projectToolSteps(history).keys()]).toEqual([0, 4]);
    expect(restoreToolSteps(history)).toEqual([receipt('a'), table, table, receipt('b')]);
  });

  it('narrows earlier and later replays without exposing restricted values', () => {
    const restricted = { ...receipt('a'), input: 'secret', code: 'secret', summary: 'secret', output: 'secret',
      business_facts: { ...receipt('a').business_facts, restricted: true } };
    const history = parseContentParts([{ ...receipt('a'), output: 'secret' }, restricted, receipt('b')]);
    const malformed = parseContentParts([receipt('a'), { ...restricted, output: { private: true } }]);
    expect(JSON.stringify(malformed)).not.toMatch(/secret|equal|private/);
    expect(JSON.stringify(history)).not.toMatch(/secret|equal|source_ref/);
    expect(restoreToolSteps(history)).toHaveLength(1);
    const notice = '操作已结束。仅显示当前可核实的工作区条目。';
    expect(parseContentPart({ ...restricted, output: notice + '\nsecret' })).toMatchObject({ output: notice });
  });

  it('preserves missing and unrecognized status as unknown', () => {
    for (const status of [undefined, null, 'unrecognized']) {
      expect(projectToolSteps([{ ...preview, status } as ToolStepPart]).get(0)?.status).toBe('unknown');
      expect(parseContentPart({ ...preview, status })).toMatchObject({ status: 'unknown' });
    }
  });
});
