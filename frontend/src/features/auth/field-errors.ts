/** Раскладка ошибки API по полям формы: сообщение привязывается к нужному полю. */

export interface FieldErrorMap {
  [field: string]: string | undefined;
}

export interface FieldMarker {
  key: string;
  /** Фрагмент текста ошибки, по которому определяется поле. */
  marker: string;
}

/** Возвращает ошибку для каждого поля, чей маркер найден в сообщении. */
export function mapErrorToFields(message: string, fields: FieldMarker[]): FieldErrorMap {
  const result: FieldErrorMap = {};
  const lower = message.toLowerCase();
  for (const field of fields) {
    if (lower.includes(field.marker.toLowerCase())) {
      result[field.key] = message;
    }
  }
  return result;
}
