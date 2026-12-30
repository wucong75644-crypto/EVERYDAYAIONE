/** Display-only values. The original operation stays on the server. */
const hidden = '••••';
const credential = /password|passwd|passphrase|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization|cookie|credential|signature|session[_-]?id|(?:^|[_-])(?:pwd|auth|jwt|otp|pin|cvv)$|密码|密钥|令牌|验证码/i;
const account = /connection[_-]?id|account|user[_-]?name|email|phone|mobile|账号|帐号|手机号|邮箱/i;

function mask(value: string): string {
  if (!value || value === hidden || /^.••••.{1,3}$/u.test(value)) return value;
  const chars = Array.from(value);
  return chars.length < 3 ? hidden : chars[0] + hidden + chars.slice(chars.length > 6 ? -3 : -1).join('');
}

export function redactConfirmationText(text: string): string {
  return text
    .replace(/(https?:\/\/)[^/\s?#]*@/gi, '$1••••@')
    .replace(/(https?:\/\/[^\s?#]+)[?#][^\s]*/gi, '$1?••••')
    .replace(/\b(?:sk-[a-z0-9_-]{12,}|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b/gi, hidden)
    .replace(/\b(bearer|basic)\s+\S+/gi, '$1 ••••')
    .replace(/((?:password|passwd|passphrase|pwd|secret|token|jwt|session[_-]?id|private[_-]?key|api[_-]?key|access[_-]?key|authorization|cookie|credential|signature|密码|密钥|令牌|验证码)["']?\s*[:=：]\s*)("[^"]*"|'[^']*'|[^,;，；\s]+)/gi, '$1••••')
    .replace(/((?:connection[_-]?id|account(?:[_-]?id)?|user[_-]?name|账号|帐号)["']?\s*[:=：]\s*)["']?([^"',;，；\s]+)/gi,
      (_, prefix, value) => prefix + mask(value))
    .replace(/[\w.+-]{1,128}@[\w.-]{1,253}\.[a-z]{2,}|\b1[3-9]\d{9}\b/gi, mask);
}

export function redactConfirmationArguments(args: Record<string, unknown>): Record<string, unknown> {
  const path = new WeakSet<object>();
  function clean(value: unknown, key: string, personal = false): unknown {
    if (credential.test(key) && !(key === 'auth' && value && typeof value === 'object')) return hidden;
    const sensitive = personal || account.test(key);
    if (value && typeof value === 'object') {
      if (path.has(value)) throw new TypeError('Circular argument');
      path.add(value);
      const result = Array.isArray(value)
        ? value.map(item => clean(item, '', sensitive))
        : Object.fromEntries(Object.entries(value).map(([name, item]) => [
          redactConfirmationText(name), clean(item, name, sensitive),
        ]));
      path.delete(value);
      return result;
    }
    if (sensitive && value != null) return mask(String(value));
    return typeof value === 'string' ? redactConfirmationText(value) : value;
  }
  return Object.fromEntries(Object.entries(args).map(([key, value]) => {
    const name = redactConfirmationText(key);
    try {
      return [name, clean(value, key)];
    } catch {
      return [name, '[无法显示的结构化数据]'];
    }
  }));
}
