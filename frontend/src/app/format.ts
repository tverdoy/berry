/**
 * Длительность вызова в миллисекундах: миллисекунды или секунды с дробной частью.
 * null — длительность неизвестна.
 */
export function formatDuration(value: number | null | undefined): string | null {
  if (value === null || value === undefined || !Number.isFinite(value) || value < 0) {
    return null;
  }
  if (value < 1000) {
    return `${Math.round(value)} мс`;
  }
  return `${(value / 1000).toFixed(1).replace('.', ',')} с`;
}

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

/**
 * Относительное время для живых интерфейсов: «только что», «5 мин назад», «вчера».
 * Старше недели — дата.
 */
export function formatRelative(value: string, now: number = Date.now()): string {
  const date = new Date(value);
  const time = date.getTime();
  if (Number.isNaN(time)) {
    return value;
  }
  const seconds = Math.round((now - time) / 1000);
  if (seconds < 45) return 'только что';
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} мин назад`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} ч назад`;
  const days = Math.round(hours / 24);
  if (days === 1) return 'вчера';
  if (days < 7) return `${days} дн назад`;
  return date.toLocaleDateString('ru-RU');
}

/** Число с подписью в нужной форме: 1 задача, 3 задачи, 5 задач. */
export function plural(count: number, one: string, few: string, many: string): string {
  const mod10 = count % 10;
  const mod100 = count % 100;
  if (mod10 === 1 && mod100 !== 11) return `${count} ${one}`;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return `${count} ${few}`;
  return `${count} ${many}`;
}
