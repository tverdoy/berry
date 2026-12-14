//! Составной курсор журнала событий `(txid, seq)` и строгая ASCII-валидация (v2, D10).

use std::fmt;
use std::str::FromStr;

use berry_core::AppError;
use serde::{Deserialize, Serialize};

/// Монотонный составной курсор журнала событий `(txid, seq)`.
#[derive(
    Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Default, Serialize, Deserialize,
)]
pub struct EventCursor {
    /// 64-битный идентификатор транзакции PostgreSQL (`xid8`).
    pub txid: u64,
    /// Монотонный последовательный номер события (`events.seq`).
    pub seq: i64,
}

/// Нулевой курсор начала журнала (`0:0`).
pub const ZERO_CURSOR: EventCursor = EventCursor { txid: 0, seq: 0 };

impl EventCursor {
    /// Создаёт составной курсор из `(txid, seq)`.
    pub const fn new(txid: u64, seq: i64) -> Self {
        Self { txid, seq }
    }

    /// Возвращает `true`, если курсор равен `ZERO_CURSOR`.
    pub const fn is_zero(self) -> bool {
        self.txid == 0 && self.seq == 0
    }

    /// Сериализует курсор в канонический формат `<txid>:<seq>`.
    pub fn format(&self) -> String {
        format!("{}:{}", self.txid, self.seq)
    }

    /// Разбирает композитный курсор `<txid>:<seq>` строго из ASCII-цифр `[0-9]+:[0-9]+`.
    ///
    /// Отклоняет не-ASCII цифры (например, надстрочные символы `²` или арабско-индийские цифры),
    /// знаки `+`/`-`, лишние двоеточия и переполнения целых чисел.
    pub fn parse(raw: &str) -> Option<Self> {
        let value = raw.trim();
        let (txid_part, seq_part) = value.split_once(':')?;
        if txid_part.is_empty()
            || seq_part.is_empty()
            || !txid_part.bytes().all(|b| b.is_ascii_digit())
            || !seq_part.bytes().all(|b| b.is_ascii_digit())
        {
            return None;
        }
        let txid = txid_part.parse::<u64>().ok()?;
        let seq = seq_part.parse::<i64>().ok()?;
        Some(Self { txid, seq })
    }
}

impl fmt::Display for EventCursor {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}:{}", self.txid, self.seq)
    }
}

impl FromStr for EventCursor {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        Self::parse(s).ok_or_else(|| {
            AppError::validation(
                "Некорректный курсор события: ожидается '<txid>:<seq>' в ASCII-цифрах",
            )
        })
    }
}

/// Разбирает неотрицательное целое `i64` строго из ASCII-цифр `[0-9]+`.
///
/// Используется для обратной совместимости со скалярным заголовком `Last-Event-ID: <seq>`.
pub fn parse_ascii_int(raw: &str) -> Option<i64> {
    let value = raw.trim();
    if value.is_empty() || !value.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    value.parse::<i64>().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_and_display_roundtrip() {
        let cursor = EventCursor::parse("123456:789").expect("valid cursor");
        assert_eq!(cursor, EventCursor::new(123456, 789));
        assert_eq!(cursor.to_string(), "123456:789");
        assert_eq!(cursor.format(), "123456:789");
        assert_eq!(
            "  0:0 \n".parse::<EventCursor>().expect("zero"),
            ZERO_CURSOR
        );
        assert!(ZERO_CURSOR.is_zero());
        assert!(!cursor.is_zero());
    }

    #[test]
    fn strict_ascii_validation_rejects_malformed_inputs() {
        assert_eq!(EventCursor::parse(""), None);
        assert_eq!(EventCursor::parse("123"), None);
        assert_eq!(EventCursor::parse(":123"), None);
        assert_eq!(EventCursor::parse("123:"), None);
        assert_eq!(EventCursor::parse("1:2:3"), None);
        assert_eq!(EventCursor::parse("-1:2"), None);
        assert_eq!(EventCursor::parse("1:-2"), None);
        assert_eq!(EventCursor::parse("+1:2"), None);
        assert_eq!(EventCursor::parse("1 :2"), None);
        assert_eq!(EventCursor::parse("1: 2"), None);
        // Надстрочные и не-ASCII цифры отклоняются строго.
        assert_eq!(EventCursor::parse("1²:2"), None);
        assert_eq!(EventCursor::parse("1:٢"), None);
        assert_eq!(EventCursor::parse("١:2"), None);
        // Переполнение u64 / i64.
        assert_eq!(EventCursor::parse("99999999999999999999999999:1"), None);
        assert_eq!(EventCursor::parse("1:9223372036854775808"), None);

        assert_eq!(parse_ascii_int("42"), Some(42));
        assert_eq!(parse_ascii_int("  0 "), Some(0));
        assert_eq!(parse_ascii_int("-1"), None);
        assert_eq!(parse_ascii_int("2²"), None);
        assert_eq!(parse_ascii_int("١٢"), None);
    }

    #[test]
    fn ordering_is_lexicographical_by_txid_then_seq() {
        let a = EventCursor::new(10, 1);
        let b = EventCursor::new(10, 2);
        let c = EventCursor::new(11, 1);
        assert!(ZERO_CURSOR < a);
        assert!(a < b);
        assert!(b < c);
    }

    #[test]
    fn serde_roundtrip() {
        let cursor = EventCursor::new(9876543210, 42);
        let json = serde_json::to_string(&cursor).expect("serialize");
        let restored: EventCursor = serde_json::from_str(&json).expect("deserialize");
        assert_eq!(restored, cursor);
    }
}
