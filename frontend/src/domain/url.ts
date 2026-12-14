/**
 * Безопасная валидация внешних ссылок (D9, D13).
 *
 * Допускаются строго протоколы `http:` и `https:`: любые `javascript:`, `data:`,
 * `vbscript:`, `file:` и некорректные адреса отклоняются (возвращается `null`).
 */
export function safeExternalUrl(raw: string | null | undefined): string | null {
  if (!raw) {
    return null;
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return null;
    }
    return parsed.toString();
  } catch {
    return null;
  }
}
