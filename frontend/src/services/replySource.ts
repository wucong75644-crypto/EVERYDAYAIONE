import type { Message } from '../types/message';
import { request, type RequestOwner } from './api';
import { getMessage } from './message';
import { normalizeMessage } from '../utils/messageUtils';

const missing = '原回复与输入无法唯一对应，请重新选择原始输入后发送。';

function checked(reply: Message, user: Message) {
  if (user.role !== 'user' || reply.conversation_id !== user.conversation_id
      || (reply.reply_to_message_id && reply.reply_to_message_id !== user.id)
      || (reply.turn_id && reply.turn_id !== user.turn_id)) throw new Error(missing);
  return user;
}

/** A paginated page can resolve an explicit ID but cannot prove uniqueness. */
export function localReplySource(reply: Message, messages: Message[]) {
  if (reply.generation_params?.origin === 'chat_image') return reply;
  if (!reply.reply_to_message_id) return;
  const source = messages.find(row => row.id === reply.reply_to_message_id);
  if (source) return checked(reply, source);
}

export async function loadReplySource(reply: Message, owner: RequestOwner) {
  const { id, turn_id } = await request<{ id: string; turn_id: string }>({
    method: 'GET', expectedOwner: owner,
    url: `/conversations/${encodeURIComponent(reply.conversation_id)}/messages/${encodeURIComponent(reply.id)}/source`,
  });
  if (!id || !turn_id) throw new Error(missing);
  const user = normalizeMessage(await getMessage(reply.conversation_id, id, owner));
  if (user.id !== id || user.turn_id !== turn_id) throw new Error(missing);
  return checked(reply, user);
}
