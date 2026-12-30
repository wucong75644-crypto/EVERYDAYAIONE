import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { skillCreationService, type SkillChatProposal } from '../../../../services/skillCreation';
import SkillChatProposalCard from '../SkillChatProposalCard';

vi.mock('../../../../services/skillCreation', () => ({
  skillCreationService: {
    getChatProposal: vi.fn(), confirmChatProposal: vi.fn(), cancelChatProposal: vi.fn(),
    feedbackChatProposal: vi.fn(),
  },
}));

function makeProposal(): SkillChatProposal {
  return {
    id: 'proposal-1', skill_key: 'product-image', content_sha256: 'a'.repeat(64), version: 1,
    status: 'awaiting_confirmation',
    content: { description: '生成商品图', body: '保持产品结构。', catalog_metadata: { name: '商品图 Skill' } },
    available_targets: { personal: true, org: false, platform: false },
  };
}

describe('SkillChatProposalCard', () => {
  beforeEach(() => {
    vi.mocked(skillCreationService.getChatProposal).mockResolvedValue(makeProposal());
  });

  afterEach(() => vi.clearAllMocks());

  it('shows the default chat entry and live restrictions without changing the proposal', async () => {
    vi.mocked(skillCreationService.getChatProposal).mockResolvedValue({
      ...makeProposal(), access_preview: { image: '聊天生图未开启', warnings: ['当前账号缺少必要权限'] },
    });
    render(<SkillChatProposalCard proposalId="proposal-1" />);
    expect(await screen.findByText('使用入口 · 智能聊天')).toBeVisible();
    expect(screen.getByText('智能聊天 · 聊天生图未开启')).toBeVisible();
    expect(screen.getByText('当前账号缺少必要权限')).toBeVisible();
    expect(skillCreationService.confirmChatProposal).not.toHaveBeenCalled();
  });

  it('warns for image-only proposals and distinguishes pending organization review', async () => {
    const draft = makeProposal();
    draft.content.catalog_metadata = { task_modes: ['image-i2i'] };
    vi.mocked(skillCreationService.getChatProposal).mockResolvedValue({
      ...draft, status: 'committed', target_scope: 'org', result: { status: 'in_review' },
    });
    render(<SkillChatProposalCard proposalId="proposal-1" />);
    expect(await screen.findByText('使用入口 · 图生图')).toBeVisible();
    expect(screen.getByText(/智能聊天中无法使用/)).toBeVisible();
    expect(screen.getByText('待组织审核')).toBeVisible();
  });

  it('keeps a storage publication error visible after refreshing the proposal', async () => {
    vi.mocked(skillCreationService.confirmChatProposal).mockRejectedValue({
      response: { data: { detail: 'SKILL_STORAGE_WRITE_REJECTED' } },
    });
    render(<SkillChatProposalCard proposalId="proposal-1" />);

    fireEvent.click(await screen.findByRole('button', { name: '确认并继续' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Skill 存储当前不可写，候选已保留。请联系管理员处理后重试。',
    );
    await waitFor(() => expect(skillCreationService.getChatProposal).toHaveBeenCalledTimes(2));
    expect(screen.getByText('核对完整内容，选择 Skill 的保存范围。确认前不会保存或发布。')).toBeInTheDocument();
  });

  it.each([['scheduled', '定时任务'], ['preflight', '预检']])(
    'does not offer interactive activation or chat access for %s-only proposals',
    async (mode, label) => {
      const draft = makeProposal();
      draft.content.catalog_metadata = { execution_modes: [mode], task_modes: ['smart'] };
      vi.mocked(skillCreationService.getChatProposal).mockResolvedValue({
        ...draft, access_preview: { image: '当前可申请生图', warnings: [] },
      });
      render(<SkillChatProposalCard proposalId="proposal-1" />);
      expect(await screen.findByText('使用入口 · ' + label)).toBeVisible();
      expect(screen.getByText(/智能聊天中无法使用/)).toBeVisible();
      expect(screen.queryByText(/当前可申请生图/)).toBeNull();
      expect(screen.queryByRole('checkbox')).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: '确认并继续' }));
      await waitFor(() => expect(skillCreationService.confirmChatProposal).toHaveBeenCalled());
      expect(vi.mocked(skillCreationService.confirmChatProposal).mock.calls[0][1])
        .not.toHaveProperty('allow_model_selection');
    },
  );

  it('shows scheduled use before confirmation without publishing automatically', async () => {
    const proposal = makeProposal();
    proposal.content.catalog_metadata = { execution_modes: ['interactive', 'scheduled', 'preflight'] };
    vi.mocked(skillCreationService.getChatProposal).mockResolvedValue(proposal);
    render(<SkillChatProposalCard proposalId="proposal-1" />);
    expect(await screen.findByText(/聊天与定时任务；发布后可在任务确认表单选择固定版本/)).toBeInTheDocument();
    expect(skillCreationService.confirmChatProposal).not.toHaveBeenCalled();
  });

  it('sends explicit automatic-use consent with the same confirmation', async () => {
    vi.mocked(skillCreationService.confirmChatProposal).mockResolvedValue({
      ...makeProposal(), status: 'committed',
    });
    render(<SkillChatProposalCard proposalId="proposal-1" />);
    const checkbox = await screen.findByRole('checkbox', { name: /允许 AI/ });
    expect(checkbox).not.toBeChecked();
    fireEvent.click(checkbox);
    fireEvent.click(screen.getByRole('button', { name: '确认并继续' }));

    await waitFor(() => expect(skillCreationService.confirmChatProposal).toHaveBeenCalledExactlyOnceWith(
      'proposal-1', {
        expected_version: 1, content_sha256: 'a'.repeat(64), target_scope: 'personal',
        allow_model_selection: true,
      },
    ));
  });

  it('confirms an edit as a personal update without offering another publication scope', async () => {
    vi.mocked(skillCreationService.getChatProposal).mockResolvedValue({
      ...makeProposal(), operation: 'update', target_package_id: 'package-1',
      target_revision: 'v3', available_targets: { personal: true, org: false, platform: false },
    });
    vi.mocked(skillCreationService.confirmChatProposal).mockResolvedValue({
      proposal_id: 'proposal-1', status: 'committed', target_scope: 'personal',
      result: { message: '个人 Skill 已更新，原有版本保留。' }, replayed: false,
    });
    render(<SkillChatProposalCard proposalId="proposal-1" />);

    expect(await screen.findByText('修改目标：个人 Skill · 仅你本人')).toBeInTheDocument();
    expect(screen.queryByText('保存范围')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '确认发布更新' }));

    await waitFor(() => expect(skillCreationService.confirmChatProposal).toHaveBeenCalledWith(
      'proposal-1', {
        expected_version: 1, content_sha256: 'a'.repeat(64), target_scope: 'personal',
      },
    ));
    expect(await screen.findByText('个人 Skill 已更新，原有版本保留。')).toBeInTheDocument();
    expect(screen.getByText('已更新')).toBeInTheDocument();
  });
  it('previews scope, capabilities and server resource summaries without publishing', async () => {
    const proposal = makeProposal();
    proposal.content.catalog_metadata = { tool_scope: { mode: 'subset', names: ['file_search'] },
      required_capabilities: ['workspace.file.search'] };
    proposal.content.asset_summaries = [{ id: 'guide', name: '核对表', kind: 'reference', bytes: 77,
      summary: '逐项复查', format: 'txt', loading: 'on_demand' }];
    proposal.content.template_variables = { who: { type: 'string', source: 'actor_user_id' } };
    vi.mocked(skillCreationService.getChatProposal).mockResolvedValue(proposal);
    render(<SkillChatProposalCard proposalId="proposal-1" />);
    expect(await screen.findByText(/仅限指定工具.*file_search/)).toBeVisible();
    expect(screen.getByText(/必要能力.*workspace.file.search/)).toBeVisible();
    expect(screen.getByText(/核对表.*77 字节.*按需读取/)).toBeVisible();
    expect(screen.getByText(/who ← actor_user_id/)).toBeVisible();
    expect(skillCreationService.confirmChatProposal).not.toHaveBeenCalled();
  });

  it('prevents duplicate feedback and rejects late results after changing targets', async () => {
    vi.mocked(skillCreationService.getChatProposal).mockResolvedValue({ ...makeProposal(), status:'committed' });
    const pending = Promise.withResolvers<void>();
    vi.mocked(skillCreationService.feedbackChatProposal).mockReturnValueOnce(pending.promise);
    const view = render(<SkillChatProposalCard proposalId="proposal-1" />);
    const button = await screen.findByRole('button', { name:'有帮助' });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(skillCreationService.feedbackChatProposal).toHaveBeenCalledTimes(1);
    vi.mocked(skillCreationService.getChatProposal).mockResolvedValue({ ...makeProposal(), id:'proposal-2', status:'committed' });
    view.rerender(<SkillChatProposalCard proposalId="proposal-2" />);
    pending.resolve();
    expect(await screen.findByRole('button', { name:'有帮助' })).toHaveAttribute('aria-pressed','false');
    expect(skillCreationService.confirmChatProposal).not.toHaveBeenCalled();
  });
});

describe('personal proposal revision', () => {
  const source = { conversationId: 'c', messageId: 'm' };
  const initial = { ...makeProposal(), conversation_id: 'c' };
  const old: SkillChatProposal = { ...initial, status: 'expired', decision_reason: 'superseded' };
  const get = vi.mocked(skillCreationService.getChatProposal);
  beforeEach(() => { get.mockResolvedValue(initial); });
  afterEach(() => vi.clearAllMocks());

  it('can request an entry correction on an image-only draft before confirmation', async () => {
    get.mockResolvedValue({ ...initial, content: { ...initial.content, catalog_metadata: { task_modes: ['image-i2i'] } } });
    render(<SkillChatProposalCard {...source} proposalId={initial.id} />);
    expect(await screen.findByText(/加入智能聊天入口/)).toBeVisible();
    fireEvent.click(screen.getByText('修改这份候选'));
    expect(screen.getByLabelText('修改要求')).toBeVisible();
    expect(skillCreationService.confirmChatProposal).not.toHaveBeenCalled();
  });

  it('does not assume availability when the current policy could not be read', async () => {
    get.mockResolvedValue({ ...initial, access_preview: null, content: { ...initial.content, catalog_metadata: { task_modes: ['smart', 'video'] } } });
    render(<SkillChatProposalCard {...source} proposalId={initial.id} />);
    expect(await screen.findByText('使用入口 · 智能聊天、视频')).toBeVisible();
    expect(screen.getByText(/暂未核实当前账号/)).toBeVisible();
  });

  it('allows cancelling the edit without cancelling or confirming the candidate', async () => {
    render(<SkillChatProposalCard {...source} proposalId={initial.id} />);
    fireEvent.click(await screen.findByText('修改这份候选'));
    expect(screen.getByText('发送修改要求')).toBeDisabled();
    fireEvent.change(screen.getByLabelText('修改要求'), { target: { value: '调整步骤' } });
    fireEvent.click(screen.getByText('取消修改'));
    expect(screen.queryByLabelText('修改要求')).toBeNull();
    expect(skillCreationService.cancelChatProposal).not.toHaveBeenCalled();
    expect(skillCreationService.confirmChatProposal).not.toHaveBeenCalled();
    expect(get).toHaveBeenCalledTimes(1);
  });

  it('only submits the selected candidate and the unmodified input', async () => {
    get.mockImplementation(async id => ({...initial, id}));
    const sent = vi.fn((event: Event) => {
      (event as CustomEvent).detail.sent = Promise.resolve();
    });
    window.addEventListener('chat:replace-skill', sent);
    try {
      render(<><SkillChatProposalCard {...source} proposalId="X" /><SkillChatProposalCard {...source} proposalId="A" /></>);
      fireEvent.click((await screen.findAllByText('修改这份候选'))[1]);
      fireEvent.change(screen.getByLabelText('修改要求'), {target:{value:'加一行\n原文保留'}});
      fireEvent.click(screen.getByText('发送修改要求'));
      await waitFor(() => expect(sent).toHaveBeenCalledTimes(1));
      expect((sent.mock.calls[0][0] as CustomEvent).detail).toMatchObject({
        conversationId: 'c', text: '加一行\n原文保留',
        selection: { proposal_id: 'A', version: 1, content_sha256: 'a'.repeat(64), message_id: 'm' },
      });
      expect(screen.getAllByText('修改这份候选')).toHaveLength(2);
    } finally { window.removeEventListener('chat:replace-skill', sent); }
  });

  it('rechecks on new card display and only retires a superseded candidate', async () => {
    const a = <SkillChatProposalCard {...source} proposalId={initial.id} />;
    const view = render(<>{a}</>);
    await screen.findByText('修改这份候选');
    get.mockImplementation(async id => id === initial.id ? old : { ...initial, id });
    view.rerender(<>{a}<SkillChatProposalCard conversationId="c" messageId="new" proposalId="B" /></>);
    await screen.findByText(/此版本已失效/);
    expect(screen.getAllByText('修改这份候选')).toHaveLength(1);
  });

  it('does not report cancellation when the server rejected it', async () => {
    render(<SkillChatProposalCard {...source} proposalId={initial.id} />);
    await screen.findByText('修改这份候选');
    vi.mocked(skillCreationService.cancelChatProposal).mockResolvedValueOnce(false);
    get.mockResolvedValue(old);
    fireEvent.click(screen.getByText('取消'));
    await screen.findByText(/此版本已失效/);
    expect(screen.queryByText('已取消此候选。')).toBeNull();
  });

  it('does not dispatch against changed candidate content', async () => {
    const sent = vi.fn();
    window.addEventListener('chat:replace-skill', sent);
    try {
      render(<SkillChatProposalCard {...source} proposalId={initial.id} />);
      fireEvent.click(await screen.findByText('修改这份候选'));
      fireEvent.change(screen.getByLabelText('修改要求'), {target:{value:'调整'}});
      get.mockResolvedValue({...initial, version: 2});
      fireEvent.click(screen.getByText('发送修改要求'));
      await screen.findByText(/候选已变化/);
      expect(sent).not.toHaveBeenCalled();
    } finally { window.removeEventListener('chat:replace-skill', sent); }
  });
});

it('does not dispatch if the preflight response arrives after a newer card superseded this one', async () => {
  const sent = vi.fn();
  window.addEventListener('chat:replace-skill', sent);
  const a = { ...makeProposal(), conversation_id: 'c' };
  const get = vi.mocked(skillCreationService.getChatProposal);
  get.mockResolvedValue(a);
  try {
    const card = <SkillChatProposalCard conversationId="c" messageId="m" proposalId={a.id} />;
    const view = render(<>{card}</>);
    fireEvent.click(await screen.findByText('修改这份候选'));
    fireEvent.change(screen.getByLabelText('修改要求'), {target:{value:'调整'}});
    let resolve!: (value: SkillChatProposal) => void;
    get.mockImplementationOnce(() => new Promise(done => { resolve = done; }));
    fireEvent.click(screen.getByText('发送修改要求'));
    get.mockImplementation(async id => id === a.id ? {...a, status: 'expired', decision_reason: 'superseded'} : {...a, id});
    view.rerender(<>{card}<SkillChatProposalCard conversationId="c" messageId="new" proposalId="B" /></>);
    await screen.findByText(/此版本已失效/);
    resolve(a);
    await screen.findByText(/请核对后再发送/);
    expect(sent).not.toHaveBeenCalled();
  } finally { window.removeEventListener('chat:replace-skill', sent); }
});
