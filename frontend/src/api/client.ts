/**
 * HTTP-клиент berry.
 *
 * Единая точка запросов: cookie-сессия, автоматическая подстановка CSRF-токена
 * для изменяющих методов и единый разбор ошибок в ApiError. Молчаливых
 * проглатываний ошибок нет — вызывающий код всегда получает ApiError.
 */

export type HttpMethod = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';

const MUTATING_METHODS: ReadonlySet<HttpMethod> = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
const CSRF_COOKIE_NAME = 'berry_csrf';

export interface ApiErrorInit {
  status: number;
  code: string;
  message: string;
  details?: Record<string, unknown>;
  correlationId?: string | null;
  /** Ошибки по именам полей: приходят из валидации тела запроса. */
  fieldErrors?: Record<string, string>;
}

/** Ошибка API: код, сообщение, детали и correlation_id для диагностики. */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown>;
  readonly correlationId: string | null;
  readonly fieldErrors: Record<string, string>;

  constructor(init: ApiErrorInit) {
    super(init.message);
    this.name = 'ApiError';
    this.status = init.status;
    this.code = init.code;
    this.details = init.details ?? {};
    this.correlationId = init.correlationId ?? null;
    this.fieldErrors = init.fieldErrors ?? {};
  }
}

let csrfToken: string | null = null;
let unauthorizedHandler: (() => void) | null = null;

/** Регистрирует глобальный обработчик 401 (сброс сессии в SessionProvider). */
export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

/** Вызывает зарегистрированный обработчик 401 (используется REST- и SSE-клиентами). */
export function notifyUnauthorized(): void {
  unauthorizedHandler?.();
}

/** Сохраняет CSRF-токен сессии: ответы входа и /api/auth/me. */
export function setCsrfToken(token: string | null): void {
  csrfToken = token;
}

/** Возвращает CSRF-токен: из состояния сессии, иначе из читаемой cookie. */
export function getCsrfToken(): string | null {
  if (csrfToken) {
    return csrfToken;
  }
  return readCookie(CSRF_COOKIE_NAME);
}

export interface ApiRequestOptions {
  method?: HttpMethod;
  body?: unknown;
  signal?: AbortSignal;
  query?: Record<string, string | number | boolean | undefined | null>;
  /** Токен не нужен для неаутентифицированных запросов (вход, bootstrap, регистрация). */
  requiresCsrf?: boolean;
}

/** Выполняет запрос к API и возвращает разобранный ответ. */
export async function apiRequest<T>(path: string, options: ApiRequestOptions = {}): Promise<T> {
  const method = options.method ?? 'GET';
  const headers: Record<string, string> = { Accept: 'application/json' };

  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json';
  }
  if (MUTATING_METHODS.has(method) && options.requiresCsrf !== false) {
    const token = getCsrfToken();
    if (!token) {
      throw new ApiError({
        status: 0,
        code: 'csrf_token_missing',
        message: 'Сессия не инициализирована: войдите заново.',
      });
    }
    headers['X-CSRF-Token'] = token;
  }

  const url = `/api${path}${buildQuery(options.query)}`;

  let response: Response;
  try {
    response = await fetch(url, {
      method,
      headers,
      credentials: 'include',
      signal: options.signal,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
    });
  } catch (cause) {
    // Отмена запроса через AbortController не является сетевой ошибкой (D13).
    if (
      (typeof DOMException !== 'undefined' &&
        cause instanceof DOMException &&
        cause.name === 'AbortError') ||
      (cause instanceof Error && cause.name === 'AbortError')
    ) {
      throw cause;
    }
    throw new ApiError({
      status: 0,
      code: 'network_error',
      message: 'Сервер недоступен. Проверьте, что API запущен.',
    });
  }

  if (response.status === 204) {
    return undefined as T;
  }

  const raw = await response.text();
  const payload = parseJson(raw);

  if (!response.ok) {
    const apiError = toApiError(response.status, payload);
    if (
      response.status === 401 &&
      unauthorizedHandler &&
      !path.startsWith('/auth/login') &&
      !path.startsWith('/auth/me')
    ) {
      unauthorizedHandler();
    }
    throw apiError;
  }

  return payload as T;
}

/** Ошибка конкретного поля из ответа API: undefined, если поля в ответе не было. */
export function apiFieldError(error: unknown, field: string): string | undefined {
  if (error instanceof ApiError) {
    return error.fieldErrors[field];
  }
  return undefined;
}

/** Текст ошибки для показа пользователю. */
export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    return error.message;
  }
  if (error instanceof Error) {
    return error.message;
  }
  return 'Неизвестная ошибка';
}

function readCookie(name: string): string | null {
  if (typeof document === 'undefined') {
    return null;
  }
  const prefix = `${name}=`;
  for (const part of document.cookie.split(';')) {
    const trimmed = part.trim();
    if (trimmed.startsWith(prefix)) {
      return decodeURIComponent(trimmed.slice(prefix.length));
    }
  }
  return null;
}

function buildQuery(query: ApiRequestOptions['query']): string {
  if (!query) {
    return '';
  }
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === '') {
      continue;
    }
    params.set(key, String(value));
  }
  const text = params.toString();
  return text ? `?${text}` : '';
}

function parseJson(raw: string): unknown {
  if (!raw) {
    return null;
  }
  try {
    return JSON.parse(raw) as unknown;
  } catch {
    return null;
  }
}

function readRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null ? (value as Record<string, unknown>) : null;
}

function toApiError(status: number, payload: unknown): ApiError {
  const body = readRecord(payload);
  const error = body ? readRecord(body['error']) : null;
  if (!error && body && body['detail'] !== undefined) {
    // Валидация тела запроса: FastAPI отвечает списком detail, а не конвертом error.
    const detail = parseValidationDetail(body['detail']);
    return new ApiError({
      status,
      code: 'validation_error',
      message: detail.message,
      details: { detail: body['detail'] },
      fieldErrors: detail.fieldErrors,
    });
  }
  if (error) {
    const code = typeof error['code'] === 'string' ? error['code'] : defaultCode(status);
    const message =
      typeof error['message'] === 'string' ? error['message'] : defaultMessage(status);
    const details = readRecord(error['details']) ?? {};
    const correlationId =
      typeof error['correlation_id'] === 'string' ? error['correlation_id'] : null;
    return new ApiError({
      status,
      code,
      message,
      details,
      correlationId,
      fieldErrors: parseFieldErrors(details['errors']),
    });
  }
  return new ApiError({ status, code: defaultCode(status), message: defaultMessage(status) });
}

interface ValidationDetail {
  message: string;
  fieldErrors: Record<string, string>;
}

/** Ошибки по полям из списка ошибок валидации: конверт error.details.errors или detail. */
function parseFieldErrors(errors: unknown): Record<string, string> {
  const fieldErrors: Record<string, string> = {};
  const items = Array.isArray(errors) ? errors : [];

  for (const item of items) {
    const record = readRecord(item);
    if (!record) {
      continue;
    }
    const message = typeof record['msg'] === 'string' ? record['msg'] : 'Некорректное значение';
    const loc = record['loc'];
    if (Array.isArray(loc) && loc.length > 0) {
      const field = loc[loc.length - 1];
      if (typeof field === 'string') {
        fieldErrors[field] = message;
      }
    }
  }

  return fieldErrors;
}

/** Преобразует список detail из валидации запроса в сообщение и ошибки по полям. */
function parseValidationDetail(detail: unknown): ValidationDetail {
  const messages: string[] = [];
  const items = Array.isArray(detail) ? detail : [detail];

  for (const item of items) {
    const record = readRecord(item);
    if (record && typeof record['msg'] === 'string') {
      messages.push(record['msg']);
    }
  }

  const suffix = messages.length > 0 ? `: ${messages.join('; ')}` : '';
  return {
    message: `Некорректные данные запроса${suffix}`,
    fieldErrors: parseFieldErrors(detail),
  };
}

function defaultCode(status: number): string {
  switch (status) {
    case 400:
      return 'validation_error';
    case 401:
      return 'authentication_error';
    case 403:
      return 'permission_denied';
    case 404:
      return 'not_found';
    case 409:
      return 'conflict';
    case 422:
      return 'validation_error';
    case 429:
      return 'rate_limited';
    default:
      return 'internal_error';
  }
}

function defaultMessage(status: number): string {
  switch (status) {
    case 400:
      return 'Некорректные данные';
    case 401:
      return 'Требуется аутентификация';
    case 403:
      return 'Недостаточно прав';
    case 404:
      return 'Не найдено';
    case 409:
      return 'Конфликт состояния';
    case 422:
      return 'Некорректные данные запроса';
    case 429:
      return 'Слишком много попыток';
    default:
      return 'Внутренняя ошибка сервера';
  }
}
