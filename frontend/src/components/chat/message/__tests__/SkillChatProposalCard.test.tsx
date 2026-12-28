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
