//! Envelope-шифрование секретов at rest: AES-256-GCM с поддержкой ротации ключей (`v2` и чтение `v1`).
//!
//! 100% битовая совместимость с форматом `backend/app/core/crypto.py`:
//! - v2: `v2.<kid>.<dek_nonce>.<wrapped_dek>.<data_nonce>.<ciphertext>`
//! - v1: `v1.<dek_nonce>.<wrapped_dek>.<data_nonce>.<ciphertext>`
//!
//! Бинарные поля закодированы в url-safe base64 без padding (`URL_SAFE_NO_PAD`).

use std::collections::HashMap;

use aes_gcm::{
    Aes256Gcm, Nonce,
    aead::{Aead, KeyInit, Payload},
};
use base64::{
    Engine,
    engine::general_purpose::{URL_SAFE, URL_SAFE_NO_PAD},
};
use once_cell::sync::Lazy;
use rand::RngCore;
use regex::Regex;
use uuid::Uuid;

use crate::errors::{AppError, Result};

const KEY_BYTES: usize = 32;
const NONCE_BYTES: usize = 12;

static KID_RE: Lazy<Regex> = Lazy::new(|| Regex::new(r"^[A-Za-z0-9_-]{1,32}$").expect("kid regex"));
static B64_RE: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"^[A-Za-z0-9_-]+={0,2}$").expect("b64 regex"));

/// Кольцо мастер-ключей AES-256-GCM (`BERRY_MASTER_KEYS` + опциональный `BERRY_MASTER_KEY`).
#[derive(Clone)]
pub struct CryptoKeyring {
    active_kid: String,
    keys: HashMap<String, [u8; KEY_BYTES]>,
    order: Vec<String>,
}

impl std::fmt::Debug for CryptoKeyring {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("CryptoKeyring")
            .field("active_kid", &self.active_kid)
            .field("kids", &self.order)
            .finish()
    }
}

impl CryptoKeyring {
    /// Загружает кольцо мастер-ключей из `BERRY_MASTER_KEYS` и/или `BERRY_MASTER_KEY`.
    pub fn from_raw(master_keys: Option<&str>, master_key: Option<&str>) -> Result<Self> {
        let mut keys = HashMap::new();
        let mut order = Vec::new();

        if let Some(raw_ring) = master_keys.map(str::trim).filter(|s| !s.is_empty()) {
            for entry in raw_ring.split(',') {
                let entry = entry.trim();
                if entry.is_empty() {
                    continue;
                }
                let (kid, key_raw) = entry.split_once(':').ok_or_else(|| {
                    AppError::validation(
                        "BERRY_MASTER_KEYS должен иметь формат kid1:key1,kid2:key2",
                    )
                })?;
                let kid = kid.trim();
                if !KID_RE.is_match(kid) {
                    return Err(AppError::validation(format!(
                        "Некорректный идентификатор ключа kid: '{kid}'"
                    )));
                }
                if keys.contains_key(kid) {
                    return Err(AppError::validation(format!(
                        "Дублирующийся идентификатор ключа kid: '{kid}'"
                    )));
                }
                let key = parse_master_key(key_raw.trim())?;
                keys.insert(kid.to_string(), key);
                order.push(kid.to_string());
            }
        }

        if let Some(raw_single) = master_key.map(str::trim).filter(|s| !s.is_empty()) {
            let key = parse_master_key(raw_single)?;
            if !keys.contains_key("default") {
                keys.insert("default".to_string(), key);
                order.push("default".to_string());
            }
        }

        let active_kid = order.first().cloned().ok_or_else(|| {
            AppError::validation(
                "Не задан мастер-ключ шифрования (BERRY_MASTER_KEYS или BERRY_MASTER_KEY)",
            )
        })?;

        Ok(Self {
            active_kid,
            keys,
            order,
        })
    }

    /// Возвращает активный `kid`, используемый для новых шифрований.
    pub fn active_kid(&self) -> &str {
        &self.active_kid
    }

    /// Генерирует новый случайный 32-байтовый ключ в url-safe base64.
    pub fn generate_key_b64() -> String {
        let mut bytes = [0u8; KEY_BYTES];
        rand::rngs::OsRng.fill_bytes(&mut bytes);
        URL_SAFE_NO_PAD.encode(bytes)
    }

    /// Шифрует секрет в формате `v2.<kid>.<dek_nonce>.<wrapped_dek>.<data_nonce>.<ciphertext>`.
    pub fn encrypt(&self, plaintext: &str, aad: &str) -> Result<String> {
        let master = self
            .keys
            .get(&self.active_kid)
            .ok_or_else(|| AppError::internal("Активный мастер-ключ не найден"))?;

        let mut dek = [0u8; KEY_BYTES];
        let mut dek_nonce = [0u8; NONCE_BYTES];
        let mut data_nonce = [0u8; NONCE_BYTES];
        let mut rng = rand::rngs::OsRng;
        rng.fill_bytes(&mut dek);
        rng.fill_bytes(&mut dek_nonce);
        rng.fill_bytes(&mut data_nonce);

        let dek_aad = format!("berry:dek:{aad}");
        let data_aad = format!("berry:data:{aad}");

        let master_cipher = Aes256Gcm::new_from_slice(master)
            .map_err(|_| AppError::internal("Ошибка инициализации мастер-ключа"))?;
        let wrapped_dek = master_cipher
            .encrypt(
                Nonce::from_slice(&dek_nonce),
                Payload {
                    msg: &dek,
                    aad: dek_aad.as_bytes(),
                },
            )
            .map_err(|_| AppError::internal("Ошибка оборачивания DEK"))?;

        let data_cipher = Aes256Gcm::new_from_slice(&dek)
            .map_err(|_| AppError::internal("Ошибка инициализации DEK"))?;
        let ciphertext = data_cipher
            .encrypt(
                Nonce::from_slice(&data_nonce),
                Payload {
                    msg: plaintext.as_bytes(),
                    aad: data_aad.as_bytes(),
                },
            )
            .map_err(|_| AppError::internal("Ошибка шифрования секрета"))?;

        Ok(format!(
            "v2.{}.{}.{}.{}.{}",
            self.active_kid,
            URL_SAFE_NO_PAD.encode(dek_nonce),
            URL_SAFE_NO_PAD.encode(wrapped_dek),
            URL_SAFE_NO_PAD.encode(data_nonce),
            URL_SAFE_NO_PAD.encode(ciphertext),
        ))
    }

    /// Расшифровывает секрет форматов `v2` или `v1` с поддержкой `legacy_v1_aad`.
    pub fn decrypt(
        &self,
        envelope: &str,
        aad: &str,
        legacy_v1_aad: Option<&str>,
    ) -> Result<String> {
        let parts: Vec<&str> = envelope.split('.').collect();
        match parts.as_slice() {
            [
                "v2",
                kid,
                dek_nonce_b64,
                wrapped_dek_b64,
                data_nonce_b64,
                ct_b64,
            ] => {
                let master = self.keys.get(*kid).ok_or_else(|| {
                    AppError::secret_decryption_failed(format!(
                        "Не найден мастер-ключ с kid '{kid}'"
                    ))
                })?;
                if let Ok(plain) = decrypt_with_key(
                    master,
                    dek_nonce_b64,
                    wrapped_dek_b64,
                    data_nonce_b64,
                    ct_b64,
                    aad,
                ) {
                    return Ok(plain);
                }
                if let Some(legacy) = legacy_v1_aad
                    && let Ok(plain) = decrypt_with_key(
                        master,
                        dek_nonce_b64,
                        wrapped_dek_b64,
                        data_nonce_b64,
                        ct_b64,
                        legacy,
                    )
                {
                    return Ok(plain);
                }
                Err(AppError::secret_decryption_failed(
                    "Не удалось расшифровать секрет v2",
                ))
            }
            ["v1", dek_nonce_b64, wrapped_dek_b64, data_nonce_b64, ct_b64] => {
                let mut candidate_aads = vec![aad];
                if let Some(legacy) = legacy_v1_aad
                    && legacy != aad
                {
                    candidate_aads.push(legacy);
                }
                for kid in &self.order {
                    if let Some(master) = self.keys.get(kid) {
                        for candidate_aad in &candidate_aads {
                            if let Ok(plain) = decrypt_with_key(
                                master,
                                dek_nonce_b64,
                                wrapped_dek_b64,
                                data_nonce_b64,
                                ct_b64,
                                candidate_aad,
                            ) {
                                return Ok(plain);
                            }
                        }
                    }
                }
                Err(AppError::secret_decryption_failed(
                    "Не удалось расшифровать секрет v1",
                ))
            }
            _ => Err(AppError::secret_decryption_failed(
                "Неподдерживаемый формат зашифрованного секрета",
            )),
        }
    }

    /// Возвращает `kid` конверта, если это `v2`, либо `None` для `v1`/невалидного формата.
    pub fn envelope_kid(envelope: &str) -> Option<&str> {
        let mut iter = envelope.split('.');
        if iter.next()? == "v2" {
            iter.next()
        } else {
            None
        }
    }

    /// Проверяет, зашифрован ли секрет уже текущим `active_kid` и целевым `aad`.
    pub fn is_up_to_date(&self, envelope: &str, aad: &str) -> bool {
        if Self::envelope_kid(envelope) != Some(self.active_kid.as_str()) {
            return false;
        }
        self.decrypt(envelope, aad, None).is_ok()
    }
}

/// Строит структурированный v2 AAD: `ws:<ws>|proj:<proj или ->|<entity_type>:<entity_id>`.
pub fn build_secret_aad(
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    entity_type: &str,
    entity_id: Uuid,
) -> String {
    let proj = project_id
        .map(|id| id.to_string())
        .unwrap_or_else(|| "-".to_string());
    format!("ws:{workspace_id}|proj:{proj}|{entity_type}:{entity_id}")
}

/// Разбирает 32-байтовый мастер-ключ из 64-символьного hex или url-safe base64.
pub fn parse_master_key(raw: &str) -> Result<[u8; KEY_BYTES]> {
    let trimmed = raw.trim();
    if trimmed.len() == 64 && trimmed.bytes().all(|b| b.is_ascii_hexdigit()) {
        let decoded = hex::decode(trimmed)
            .map_err(|_| AppError::validation("Некорректный hex-формат мастер-ключа"))?;
        let arr: [u8; KEY_BYTES] = decoded
            .try_into()
            .map_err(|_| AppError::validation("Мастер-ключ должен быть длиной 32 байта"))?;
        return Ok(arr);
    }
    if !B64_RE.is_match(trimmed) {
        return Err(AppError::validation(
            "Мастер-ключ должен быть 64-символьным hex или url-safe base64 (32 байта)",
        ));
    }
    let decoded = URL_SAFE_NO_PAD
        .decode(trimmed)
        .or_else(|_| URL_SAFE.decode(trimmed))
        .map_err(|_| AppError::validation("Некорректный base64 мастер-ключа"))?;
    decoded
        .try_into()
        .map_err(|_| AppError::validation("Мастер-ключ должен быть длиной ровно 32 байта"))
}

fn decode_b64_part(raw: &str) -> Result<Vec<u8>> {
    URL_SAFE_NO_PAD
        .decode(raw)
        .or_else(|_| URL_SAFE.decode(raw))
        .map_err(|_| AppError::secret_decryption_failed("Повреждённое base64-поле секрета"))
}

fn decrypt_with_key(
    master: &[u8; KEY_BYTES],
    dek_nonce_b64: &str,
    wrapped_dek_b64: &str,
    data_nonce_b64: &str,
    ct_b64: &str,
    aad: &str,
) -> Result<String> {
    let dek_nonce = decode_b64_part(dek_nonce_b64)?;
    let wrapped_dek = decode_b64_part(wrapped_dek_b64)?;
    let data_nonce = decode_b64_part(data_nonce_b64)?;
    let ciphertext = decode_b64_part(ct_b64)?;

    if dek_nonce.len() != NONCE_BYTES || data_nonce.len() != NONCE_BYTES {
        return Err(AppError::secret_decryption_failed(
            "Некорректная длина nonce",
        ));
    }

    let dek_aad = format!("berry:dek:{aad}");
    let data_aad = format!("berry:data:{aad}");

    let master_cipher = Aes256Gcm::new_from_slice(master)
        .map_err(|_| AppError::secret_decryption_failed("Некорректный мастер-ключ"))?;
    let dek = master_cipher
        .decrypt(
            Nonce::from_slice(&dek_nonce),
            Payload {
                msg: &wrapped_dek,
                aad: dek_aad.as_bytes(),
            },
        )
        .map_err(|_| AppError::secret_decryption_failed("Ошибка распаковки DEK"))?;

    if dek.len() != KEY_BYTES {
        return Err(AppError::secret_decryption_failed("Некорректная длина DEK"));
    }
    let data_cipher = Aes256Gcm::new_from_slice(&dek)
        .map_err(|_| AppError::secret_decryption_failed("Некорректный DEK"))?;
    let plain = data_cipher
        .decrypt(
            Nonce::from_slice(&data_nonce),
            Payload {
                msg: &ciphertext,
                aad: data_aad.as_bytes(),
            },
        )
        .map_err(|_| AppError::secret_decryption_failed("Ошибка расшифровки полезной нагрузки"))?;

    String::from_utf8(plain).map_err(|_| {
        AppError::secret_decryption_failed("Секрет не является валидной строкой UTF-8")
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roundtrip_and_key_rotation() {
        let k1 = CryptoKeyring::generate_key_b64();
        let k2 = CryptoKeyring::generate_key_b64();
        let ring1 = CryptoKeyring::from_raw(Some(&format!("k1:{k1}")), None).unwrap();
        let aad = build_secret_aad(Uuid::new_v4(), None, "model_provider", Uuid::new_v4());

        let ct = ring1.encrypt("sk-live-secret-1234", &aad).unwrap();
        assert!(ct.starts_with("v2.k1."));
        assert_eq!(
            ring1.decrypt(&ct, &aad, None).unwrap(),
            "sk-live-secret-1234"
        );
        assert!(ring1.decrypt(&ct, "wrong-aad", None).is_err());

        // Ротация: k2 активен, k1 остаётся для чтения старых секретов
        let ring2 = CryptoKeyring::from_raw(Some(&format!("k2:{k2},k1:{k1}")), None).unwrap();
        assert_eq!(ring2.active_kid(), "k2");
        assert_eq!(
            ring2.decrypt(&ct, &aad, None).unwrap(),
            "sk-live-secret-1234"
        );
        assert!(!ring2.is_up_to_date(&ct, &aad));

        let ct2 = ring2.encrypt("sk-live-secret-1234", &aad).unwrap();
        assert!(ct2.starts_with("v2.k2."));
        assert!(ring2.is_up_to_date(&ct2, &aad));
    }

    #[test]
    fn hex_key_and_v1_compat() {
        let hex_key = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
        let ring = CryptoKeyring::from_raw(None, Some(hex_key)).unwrap();
        assert_eq!(ring.active_kid(), "default");
        let ct_v2 = ring.encrypt("hello", "legacy:1").unwrap();
        // Имитация v1 конверта (убираем kid из 6 частей -> 5 частей с префиксом v1)
        let parts: Vec<&str> = ct_v2.split('.').collect();
        let ct_v1 = format!("v1.{}.{}.{}.{}", parts[2], parts[3], parts[4], parts[5]);
        assert_eq!(
            ring.decrypt(&ct_v1, "ws:x|proj:-|model_provider:1", Some("legacy:1"))
                .unwrap(),
            "hello"
        );
    }
}
