import { expect, it } from 'vitest';
import { groupChatImages } from '../chatImageDisplay';
import { normalizeMessage } from '../../../../utils/messageUtils';
const image = (id: string, status = 'pending') => normalizeMessage({
  id, conversation_id: 'c1', role: 'assistant', status,
  content: [{ type: 'image', url: status === 'completed' ? `${id}.png` : null }],
  generation_params: { origin: 'chat_image', type: 'image', task_id: `task-${id}` },
});
it('groups six pending, completed and failed children in original order', () => {
  const messages = ['pending', 'completed', 'failed', 'pending', 'completed', 'pending']
    .map((status, i) => image(String(i), status));
  const groups = groupChatImages(messages);
  expect(groups).toHaveLength(1);
  expect(groups[0].map(message => message.id)).toEqual(['0', '1', '2', '3', '4', '5']);
  expect(groups[0][2].status).toBe('failed');
});
it('never combines images across user requests or ordinary replies', () => {
  const user = normalizeMessage({ id: 'user', conversation_id: 'c1', role: 'user', content: '再生成' });
  const reply = normalizeMessage({ id: 'reply', conversation_id: 'c1', role: 'assistant', content: '方案' });
  expect(groupChatImages([image('a'), image('b'), user, image('c'), reply, image('d')])
    .map(group => group.map(message => message.id))).toEqual([['a', 'b'], ['user'], ['c'], ['reply'], ['d']]);
});
