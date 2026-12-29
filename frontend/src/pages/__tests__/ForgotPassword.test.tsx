import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import ForgotPassword from '../ForgotPassword';
import { ApiRequestError, request } from '../../services/api';

vi.mock('../../services/api', async (original) => ({
  ...await original<typeof import('../../services/api')>(), request: vi.fn(),
}));

describe('忘记密码', () => {
  it('仅在提交新密码时核销一次，验证码过期后可以重填', async () => {
    render(<MemoryRouter><ForgotPassword /></MemoryRouter>);
    const fill = (label: string, value: string) =>
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }));
    const phone = '13800000000';
    const password = 'Reset1234';
    fill('手机号', phone);
    fill('验证码', '123456');
    click('下一步');
    expect(request).not.toHaveBeenCalled();
    fill('新密码', password);
    fill('确认新密码', password);
    vi.mocked(request).mockRejectedValueOnce(new ApiRequestError('INVALID', '验证码已过期'));
    click('重置密码');
    expect(await screen.findByText('验证码已过期')).toBeInTheDocument();
    click('返回修改手机号或验证码');
    expect(screen.getByLabelText('验证码')).toHaveValue('');
    fill('验证码', '654321');
    click('下一步');
    expect(screen.getByLabelText('新密码')).toHaveValue('');
    fill('新密码', password);
    fill('确认新密码', password);
    vi.mocked(request).mockResolvedValueOnce({});
    click('重置密码');
    expect(await screen.findByText('密码重置成功')).toBeInTheDocument();
    expect(request).toHaveBeenCalledTimes(2);
    for (const [index, code] of ['123456', '654321'].entries()) {
      expect(request).toHaveBeenNthCalledWith(index + 1, {
        method: 'POST', url: '/auth/reset-password', data: { phone, code, new_password: password },
      });
    }
  });
});
