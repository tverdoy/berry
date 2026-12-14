//! Проводной протокол JSON-lines RPC и структурированные ошибки агента песочницы.

use std::fmt;
use std::io::Write;
use std::sync::Mutex;

use serde::de::DeserializeOwned;
use serde::{Deserialize, Deserializer, Serialize};

/// Выход пути за границы рабочей копии, симлинк или попытка доступа к `.git`.
pub const ERR_PATH_OUTSIDE_WORKSPACE: &str = "path_outside_workspace";
/// Цель не является обычным регулярным файлом (каталог, FIFO, сокет, устройство).
pub const ERR_NOT_A_REGULAR_FILE: &str = "not_a_regular_file";
/// Запрошенный файл или каталог не найден.
pub const ERR_FILE_NOT_FOUND: &str = "file_not_found";
/// Превышен допустимый размер файла для чтения или записи.
pub const ERR_FILE_TOO_LARGE: &str = "file_too_large";
/// Фрагмент `old_text` не найден при редактировании файла.
pub const ERR_EDIT_NOT_FOUND: &str = "edit_not_found";
/// Фрагмент `old_text` встречается более одного раза без `replace_all=true`.
pub const ERR_EDIT_AMBIGUOUS: &str = "edit_ambiguous";
/// Не удалось разобрать или применить unified diff патч.
pub const ERR_PATCH_FAILED: &str = "patch_failed";
/// Некорректные аргументы запроса или невалидный JSON.
pub const ERR_INVALID_ARGUMENTS: &str = "invalid_arguments";
/// Ошибка исполнения команды git.
pub const ERR_GIT_FAILED: &str = "git_failed";
/// В индексе git нет изменений для коммита.
pub const ERR_GIT_NOTHING_TO_COMMIT: &str = "git_nothing_to_commit";
/// Ошибка выполнения операции ввода-вывода или запуска команды.
pub const ERR_EXEC_FAILED: &str = "exec_failed";
/// Запрошена неизвестная операция RPC.
pub const ERR_UNKNOWN_OP: &str = "unknown_op";

/// Структурированная ошибка операции агента песочницы.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AgentError {
    /// Машиночитаемый код ошибки протокола.
    pub code: &'static str,
    /// Человекочитаемое описание ошибки.
    pub message: String,
}

impl AgentError {
    /// Создаёт новую ошибку агента с указанным кодом и сообщением.
    pub fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

impl fmt::Display for AgentError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for AgentError {}

/// Один JSON-RPC запрос, прочитанный из stdin.
#[derive(Debug, Deserialize)]
pub struct Request {
    /// Необязательный идентификатор запроса, эхо-возвращаемый в ответе и чанках.
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub id: String,
    /// Имя операции RPC (`read_file`, `shell_exec`, `cancel` и т.д.).
    #[serde(default, deserialize_with = "deserialize_null_default")]
    pub op: String,
    /// Вложенный объект параметров (если отсутствует или `null`, декодируется плоский запрос).
    #[serde(default)]
    pub params: Option<serde_json::Value>,
}

/// Финальный JSON-ответ операции агента.
#[derive(Debug, Serialize)]
pub struct ResultResponse<T: Serialize> {
    /// Тип события протокола (`"result"`).
    #[serde(rename = "type")]
    pub event_type: &'static str,
    /// Идентификатор запроса (опускается, если пустой).
    #[serde(skip_serializing_if = "str::is_empty")]
    pub id: String,
    /// Признак успешного завершения операции.
    pub ok: bool,
    /// Полезная нагрузка успешного ответа.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<T>,
    /// Код ошибки при `ok == false`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error_code: Option<&'static str>,
    /// Текст ошибки при `ok == false`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// Промежуточный чанк потокового вывода `shell_exec`.
#[derive(Debug, Serialize)]
pub struct ChunkEvent<'a> {
    /// Тип события протокола (`"chunk"`).
    #[serde(rename = "type")]
    pub event_type: &'static str,
    /// Идентификатор запроса (опускается, если пустой).
    #[serde(skip_serializing_if = "str::is_empty")]
    pub id: &'a str,
    /// Имя потока вывода (`"stdout"` или `"stderr"`).
    pub stream: &'a str,
    /// Фрагмент текста UTF-8.
    pub data: &'a str,
}

/// Потокобезопасный писатель JSON-строк (NDJSON) в выходной поток.
pub struct JsonLineWriter<W: Write + Send> {
    writer: Mutex<W>,
}

impl<W: Write + Send> JsonLineWriter<W> {
    /// Создаёт новый потокобезопасный писатель NDJSON поверх `writer`.
    pub fn new(writer: W) -> Self {
        Self {
            writer: Mutex::new(writer),
        }
    }

    /// Сериализует произвольное значение в одну JSON-строку и сбрасывает буфер.
    pub fn write_json<V: Serialize>(&self, value: &V) -> std::io::Result<()> {
        let mut buf = serde_json::to_vec(value)
            .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
        buf.push(b'\n');
        let mut guard = self
            .writer
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        guard.write_all(&buf)?;
        guard.flush()
    }

    /// Пишет успешный финальный ответ операции.
    pub fn write_result<T: Serialize>(&self, id: &str, result: &T) -> std::io::Result<()> {
        let resp = ResultResponse {
            event_type: "result",
            id: id.to_string(),
            ok: true,
            result: Some(result),
            error_code: None,
            error: None,
        };
        self.write_json(&resp)
    }

    /// Пишет ответ с ошибкой агента.
    pub fn write_error(&self, id: &str, err: &AgentError) -> std::io::Result<()> {
        let resp: ResultResponse<()> = ResultResponse {
            event_type: "result",
            id: id.to_string(),
            ok: false,
            result: None,
            error_code: Some(err.code),
            error: Some(err.message.clone()),
        };
        self.write_json(&resp)
    }

    /// Пишет промежуточный чанк потокового вывода `shell_exec`.
    pub fn write_chunk(&self, id: &str, stream: &str, data: &str) -> std::io::Result<()> {
        let ev = ChunkEvent {
            event_type: "chunk",
            id,
            stream,
            data,
        };
        self.write_json(&ev)
    }
}

/// Декодирует параметры операции из `req.params` либо из плоского JSON-объекта запроса.
pub fn decode_params<T: DeserializeOwned>(raw_line: &[u8], req: &Request) -> Result<T, AgentError> {
    match &req.params {
        Some(val) if !val.is_null() => serde_json::from_value(val.clone()).map_err(|e| {
            AgentError::new(ERR_INVALID_ARGUMENTS, format!("invalid parameters: {e}"))
        }),
        _ => serde_json::from_slice(raw_line).map_err(|e| {
            AgentError::new(ERR_INVALID_ARGUMENTS, format!("invalid parameters: {e}"))
        }),
    }
}

/// Десериализатор, преобразующий явный JSON `null` в значение по умолчанию `T::default()`.
pub fn deserialize_null_default<'de, D, T>(deserializer: D) -> Result<T, D::Error>
where
    T: Default + Deserialize<'de>,
    D: Deserializer<'de>,
{
    let opt = Option::deserialize(deserializer)?;
    Ok(opt.unwrap_or_default())
}
