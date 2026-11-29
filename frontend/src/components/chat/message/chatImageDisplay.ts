import type { Message } from '../../../types/message';

export function isChatImage(message: Message): boolean {
  return message.role === 'assistant' && message.generation_params?.origin === 'chat_image';
}

/** Only consecutive image children are grouped; user turns and other outputs are barriers. */
export function groupChatImages(messages: Message[]): Message[][] {
  const groups: Message[][] = [];
  for (const message of messages) {
    const last = groups.at(-1);
    if (isChatImage(message) && last && isChatImage(last[0])) last.push(message);
    else groups.push([message]);
  }
  return groups;
}
