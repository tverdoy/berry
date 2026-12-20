//! Потоковый разбор `text/event-stream` (`event:`/`data:`) с жёсткими лимитами памяти.

use std::pin::Pin;

use bytes::Bytes;
use futures::stream::{BoxStream, Stream, StreamExt};

use crate::errors::{ProviderError, ProviderErrorCode};

/// Максимальная длина одной SSE-строки в байтах (1 MiB) — защита от OOM без `\n`.
pub const MAX_SSE_LINE_BYTES: usize = 1_048_576;
/// Максимальный суммарный размер одного SSE-кадра в байтах (4 MiB).
pub const MAX_SSE_FRAME_BYTES: usize = 4_194_304;

/// Разобранный кадр SSE: опциональный тип события и склеенная полезная нагрузка `data`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SseFrame {
    pub event: Option<String>,
    pub data: String,
}

/// Инкрементальный парсер SSE с ограничением размера строки и кадра и потоковым UTF-8 декодером.
#[derive(Debug)]
pub struct SseParser {
    max_line_bytes: usize,
    max_frame_bytes: usize,
    utf8_pending: Vec<u8>,
    line_buf: String,
    current_event: Option<String>,
    current_data: Vec<String>,
    frame_bytes: usize,
}

impl Default for SseParser {
    fn default() -> Self {
        Self::new(MAX_SSE_LINE_BYTES, MAX_SSE_FRAME_BYTES)
    }
}

impl SseParser {
    /// Создаёт парсер SSE с заданными ограничениями длины строки и размера кадра.
    pub fn new(max_line_bytes: usize, max_frame_bytes: usize) -> Self {
        Self {
            max_line_bytes,
            max_frame_bytes,
            utf8_pending: Vec::with_capacity(4),
            line_buf: String::new(),
            current_event: None,
            current_data: Vec::new(),
            frame_bytes: 0,
        }
    }

    /// Подаёт очередной чанк байтов из HTTP-потока и возвращает все завершённые кадры.
    pub fn push(&mut self, chunk: &[u8]) -> Result<Vec<SseFrame>, ProviderError> {
        let decoded = self.decode_utf8_incremental(chunk);
        self.line_buf.push_str(&decoded);

        let mut frames = Vec::new();
        while let Some(idx) = self.line_buf.find('\n') {
            let mut line = self.line_buf[..idx].to_string();
            if line.ends_with('\r') {
                line.pop();
            }
            if line.len() > self.max_line_bytes {
                return Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
                    .with_message("Длина SSE-строки превысила допустимый предел"));
            }
            self.line_buf.drain(..=idx);
            if let Some(frame) = self.feed_line(&line)? {
                frames.push(frame);
            }
        }

        if self.line_buf.len() > self.max_line_bytes {
            return Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
                .with_message("Длина SSE-строки превысила допустимый предел"));
        }

        Ok(frames)
    }

    /// Завершает поток: сбрасывает незавершённые UTF-8 байты, последнюю строку и хвостовой кадр.
    pub fn finish(&mut self) -> Result<Vec<SseFrame>, ProviderError> {
        if !self.utf8_pending.is_empty() {
            let pending = std::mem::take(&mut self.utf8_pending);
            self.line_buf.push_str(&String::from_utf8_lossy(&pending));
        }

        let mut frames = Vec::new();
        while let Some(idx) = self.line_buf.find('\n') {
            let mut line = self.line_buf[..idx].to_string();
            if line.ends_with('\r') {
                line.pop();
            }
            if line.len() > self.max_line_bytes {
                return Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
                    .with_message("Длина SSE-строки превысила допустимый предел"));
            }
            self.line_buf.drain(..=idx);
            if let Some(frame) = self.feed_line(&line)? {
                frames.push(frame);
            }
        }

        if !self.line_buf.is_empty() {
            let mut tail_line = std::mem::take(&mut self.line_buf);
            if tail_line.ends_with('\r') {
                tail_line.pop();
            }
            if tail_line.len() > self.max_line_bytes {
                return Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
                    .with_message("Длина SSE-строки превысила допустимый предел"));
            }
            if let Some(frame) = self.feed_line(&tail_line)? {
                frames.push(frame);
            }
        }

        if let Some(frame) = self.flush_frame() {
            frames.push(frame);
        }

        Ok(frames)
    }

    fn feed_line(&mut self, line: &str) -> Result<Option<SseFrame>, ProviderError> {
        if line.is_empty() {
            return Ok(self.flush_frame());
        }
        if line.starts_with(':') {
            return Ok(None);
        }
        let (name, raw_val) = match line.split_once(':') {
            Some((k, v)) => (k, v),
            None => (line, ""),
        };
        let value = raw_val.strip_prefix(' ').unwrap_or(raw_val);
        match name {
            "data" => {
                self.frame_bytes = self.frame_bytes.saturating_add(value.len() + 1);
                if self.frame_bytes > self.max_frame_bytes {
                    return Err(ProviderError::new(ProviderErrorCode::ProviderProtocol)
                        .with_message("Размер SSE-кадра превысил допустимый предел"));
                }
                self.current_data.push(value.to_string());
            }
            "event" => {
                self.current_event = Some(value.to_string());
            }
            _ => {}
        }
        Ok(None)
    }

    fn flush_frame(&mut self) -> Option<SseFrame> {
        let data = self.current_data.join("\n");
        let event = self.current_event.take();
        self.current_data.clear();
        self.frame_bytes = 0;
        if data.is_empty() {
            None
        } else {
            Some(SseFrame { event, data })
        }
    }

    /// Декодирует UTF-8 инкрементально с `U+FFFD` на битых последовательностях, сохраняя
    /// неполную многобайтовую последовательность на границе чанка.
    fn decode_utf8_incremental(&mut self, chunk: &[u8]) -> String {
        if chunk.is_empty() {
            return String::new();
        }
        let mut combined;
        let mut slice: &[u8] = if self.utf8_pending.is_empty() {
            chunk
        } else {
            combined = std::mem::take(&mut self.utf8_pending);
            combined.extend_from_slice(chunk);
            &combined
        };

        let mut out = String::with_capacity(slice.len());
        while !slice.is_empty() {
            match std::str::from_utf8(slice) {
                Ok(valid) => {
                    out.push_str(valid);
                    break;
                }
                Err(err) => {
                    let valid_len = err.valid_up_to();
                    if valid_len > 0 {
                        // Безопасно: `valid_up_to()` гарантирует валидность префикса UTF-8.
                        if let Ok(prefix) = std::str::from_utf8(&slice[..valid_len]) {
                            out.push_str(prefix);
                        }
                    }
                    match err.error_len() {
                        Some(invalid_len) => {
                            out.push('\u{FFFD}');
                            slice = &slice[valid_len + invalid_len..];
                        }
                        None => {
                            // Неполный символ в конце чанка: откладываем до следующего чанка.
                            self.utf8_pending.extend_from_slice(&slice[valid_len..]);
                            break;
                        }
                    }
                }
            }
        }
        out
    }
}

/// Превращает асинхронный поток байтов в ограниченный поток кадров `SseFrame`.
pub fn parse_sse_stream<S, F>(
    chunks: S,
    max_line_bytes: usize,
    max_frame_bytes: usize,
    map_err: F,
) -> BoxStream<'static, Result<SseFrame, ProviderError>>
where
    S: Stream<Item = Result<Bytes, reqwest::Error>> + Send + 'static,
    F: Fn(reqwest::Error) -> ProviderError + Send + Sync + 'static,
{
    let state = StreamState {
        stream: Box::pin(chunks),
        parser: SseParser::new(max_line_bytes, max_frame_bytes),
        pending: std::collections::VecDeque::new(),
        done: false,
        map_err,
    };

    futures::stream::unfold(state, |mut st| async move {
        loop {
            if let Some(item) = st.pending.pop_front() {
                return Some((item, st));
            }
            if st.done {
                return None;
            }
            match st.stream.next().await {
                Some(Ok(bytes)) => match st.parser.push(&bytes) {
                    Ok(frames) => {
                        for frame in frames {
                            st.pending.push_back(Ok(frame));
                        }
                    }
                    Err(err) => {
                        st.done = true;
                        return Some((Err(err), st));
                    }
                },
                Some(Err(err)) => {
                    st.done = true;
                    return Some((Err((st.map_err)(err)), st));
                }
                None => {
                    st.done = true;
                    match st.parser.finish() {
                        Ok(frames) => {
                            for frame in frames {
                                st.pending.push_back(Ok(frame));
                            }
                        }
                        Err(err) => return Some((Err(err), st)),
                    }
                }
            }
        }
    })
    .boxed()
}

struct StreamState<F> {
    stream: Pin<Box<dyn Stream<Item = Result<Bytes, reqwest::Error>> + Send>>,
    parser: SseParser,
    pending: std::collections::VecDeque<Result<SseFrame, ProviderError>>,
    done: bool,
    map_err: F,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_crlf_comments_multiline_data_and_split_utf8() {
        let mut parser = SseParser::default();
        // Кириллица "Привет" разбита посередине UTF-8 символа между чанками.
        let full =
            "event: delta\r\n: keepalive\r\ndata: Привет\r\ndata: мир\r\n\r\ndata: [DONE]\n\n";
        let raw = full.as_bytes();
        let split_at = full.find("Привет").unwrap() + 1; // середина двухбайтового символа 'П'

        let mut frames = Vec::new();
        frames.extend(parser.push(&raw[..split_at]).unwrap());
        frames.extend(parser.push(&raw[split_at..]).unwrap());
        frames.extend(parser.finish().unwrap());

        assert_eq!(frames.len(), 2);
        assert_eq!(frames[0].event.as_deref(), Some("delta"));
        assert_eq!(frames[0].data, "Привет\nмир");
        assert_eq!(frames[1].event, None);
        assert_eq!(frames[1].data, "[DONE]");
    }

    #[test]
    fn enforces_max_line_bytes_and_max_frame_bytes() {
        let mut line_parser = SseParser::new(16, 1024);
        let err = line_parser.push(b"data: 12345678901234567890").unwrap_err();
        assert_eq!(err.code, ProviderErrorCode::ProviderProtocol);

        let mut frame_parser = SseParser::new(1024, 20);
        let err2 = frame_parser
            .push(b"data: 1234567890\ndata: 12345678901\n\n")
            .unwrap_err();
        assert_eq!(err2.code, ProviderErrorCode::ProviderProtocol);
    }

    #[test]
    fn flushes_unterminated_tail_frame_on_finish() {
        let mut parser = SseParser::default();
        assert!(
            parser
                .push(b"event: message_stop\ndata: {\"type\":\"message_stop\"}")
                .unwrap()
                .is_empty()
        );
        let tail = parser.finish().unwrap();
        assert_eq!(tail.len(), 1);
        assert_eq!(tail[0].event.as_deref(), Some("message_stop"));
        assert_eq!(tail[0].data, "{\"type\":\"message_stop\"}");
    }
}
