/** Форматирование дат API для интерфейса. */
export function formatDateTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toLocaleString('ru-RU');
}

/** Количество токенов: разряды тысяч, без дробной части. */
export function formatTokens(value: number): string {
  return new Intl.NumberFormat('ru-RU').format(value);
}

/**
 * Стоимость с валютой: от двух до шести знаков после запятой.
 * null — цены не заданы, и стоимость не рассчитана.
 */
export function formatCost(amount: number | string | null, currency: string | null): string | null {
  if (amount === null || currency === null) {
    return null;
  }
  const value = typeof amount === 'string' ? Number(amount) : amount;
  if (Number.isNaN(value)) {
    return null;
  }
  return new Intl.NumberFormat('ru-RU', {
    style: 'currency',
    currency,
    minimumFractionDigits: 2,
    maximumFractionDigits: 6,
  }).format(value);
}
