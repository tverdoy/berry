//! CLI-операции ротации и перешифрования секретов (`berry crypto rewrap` / `keygen`).
//!
//! Атомарно переупаковывает секреты `model_providers`, `project_repositories` и `mcp_servers`
//! на активный `kid` из `BERRY_MASTER_KEYS` в формат `v2` с каноническим AAD в одной транзакции БД.
//! Открытые значения и шифротексты никогда не выводятся и не логируются.

use berry_agent::{provider_legacy_v1_aad, provider_proxy_v2_aad, provider_v2_aad};
use berry_core::{CryptoKeyring, Database, Result, Settings};
use berry_tools::{env_aad, headers_aad, repository_aad, webhook_secret_aad};
use chrono::Utc;
use serde::Serialize;
use sqlx::PgConnection;
use uuid::Uuid;

/// Сводка счётчиков перешифрования секретов (без раскрытия значений).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct RewrapSummary {
    pub active_kid: String,
    pub rewrapped: u64,
    pub skipped: u64,
    pub model_providers_rewrapped: u64,
    pub project_repositories_rewrapped: u64,
    pub mcp_servers_rewrapped: u64,
}

#[derive(sqlx::FromRow)]
struct ProviderSecretRow {
    id: Uuid,
    workspace_id: Uuid,
    encrypted_key: String,
    encrypted_proxy_url: Option<String>,
}

#[derive(sqlx::FromRow)]
struct RepoSecretRow {
    id: Uuid,
    encrypted_token: Option<String>,
    webhook_secret_encrypted: Option<String>,
}

#[derive(sqlx::FromRow)]
struct McpSecretRow {
    id: Uuid,
    encrypted_headers: Option<String>,
    encrypted_env: Option<String>,
}

/// Проверяет один конверт секрета и при необходимости перешифровывает его активным `kid` и целевым `aad`.
///
/// Возвращает `Ok(None)`, если секрет уже актуален и `force == false`,
/// либо `Ok(Some(new_envelope))` после переупаковки.
pub fn rewrap_envelope(
    keyring: &CryptoKeyring,
    envelope: &str,
    aad: &str,
    legacy_v1_aad: Option<&str>,
    force: bool,
) -> Result<Option<String>> {
    if !force && keyring.is_up_to_date(envelope, aad) {
        return Ok(None);
    }
    let plaintext = keyring.decrypt(envelope, aad, legacy_v1_aad)?;
    let updated = keyring.encrypt(&plaintext, aad)?;
    Ok(Some(updated))
}

/// Перешифровывает все секреты в `model_providers`, `project_repositories` и `mcp_servers`
/// в рамках переданного соединения/транзакции PostgreSQL.
pub async fn rewrap_all_secrets(
    conn: &mut PgConnection,
    keyring: &CryptoKeyring,
    force: bool,
) -> Result<RewrapSummary> {
    let mut summary = RewrapSummary {
        active_kid: keyring.active_kid().to_string(),
        ..RewrapSummary::default()
    };
    let now = Utc::now();

    // 1. Ключи и опциональные прокси провайдеров моделей.
    let providers: Vec<ProviderSecretRow> = sqlx::query_as(
        "SELECT id, workspace_id, encrypted_key, encrypted_proxy_url \
         FROM model_providers \
         ORDER BY id ASC \
         FOR UPDATE",
    )
    .fetch_all(&mut *conn)
    .await?;

    for row in providers {
        let mut next_key = row.encrypted_key;
        let mut next_proxy = row.encrypted_proxy_url;
        let mut changed = false;

        let key_aad = provider_v2_aad(row.workspace_id, row.id);
        let legacy_aad = provider_legacy_v1_aad(row.id);
        if let Some(rewrapped) =
            rewrap_envelope(keyring, &next_key, &key_aad, Some(&legacy_aad), force)?
        {
            next_key = rewrapped;
            changed = true;
            summary.rewrapped += 1;
            summary.model_providers_rewrapped += 1;
        } else {
            summary.skipped += 1;
        }

        match next_proxy.as_deref().filter(|s| !s.is_empty()) {
            Some(proxy_env) => {
                let proxy_aad = provider_proxy_v2_aad(row.workspace_id, row.id);
                if let Some(rewrapped) =
                    rewrap_envelope(keyring, proxy_env, &proxy_aad, None, force)?
                {
                    next_proxy = Some(rewrapped);
                    changed = true;
                    summary.rewrapped += 1;
                    summary.model_providers_rewrapped += 1;
                } else {
                    summary.skipped += 1;
                }
            }
            None => {
                summary.skipped += 1;
            }
        }

        if changed {
            sqlx::query(
                "UPDATE model_providers \
                 SET encrypted_key = $2, encrypted_proxy_url = $3, updated_at = $4 \
                 WHERE id = $1",
            )
            .bind(row.id)
            .bind(&next_key)
            .bind(&next_proxy)
            .bind(now)
            .execute(&mut *conn)
            .await?;
        }
    }

    // 2. Токены и секреты вебхуков репозиториев проектов.
    let repos: Vec<RepoSecretRow> = sqlx::query_as(
        "SELECT id, encrypted_token, webhook_secret_encrypted \
         FROM project_repositories \
         ORDER BY id ASC \
         FOR UPDATE",
    )
    .fetch_all(&mut *conn)
    .await?;

    for row in repos {
        let mut next_token = row.encrypted_token;
        let mut next_webhook = row.webhook_secret_encrypted;
        let mut changed = false;

        match next_token.as_deref().filter(|s| !s.is_empty()) {
            Some(token_env) => {
                let aad = repository_aad(row.id);
                if let Some(rewrapped) = rewrap_envelope(keyring, token_env, &aad, None, force)? {
                    next_token = Some(rewrapped);
                    changed = true;
                    summary.rewrapped += 1;
                    summary.project_repositories_rewrapped += 1;
                } else {
                    summary.skipped += 1;
                }
            }
            None => {
                summary.skipped += 1;
            }
        }

        match next_webhook.as_deref().filter(|s| !s.is_empty()) {
            Some(wh_env) => {
                let aad = webhook_secret_aad(row.id);
                if let Some(rewrapped) = rewrap_envelope(keyring, wh_env, &aad, None, force)? {
                    next_webhook = Some(rewrapped);
                    changed = true;
                    summary.rewrapped += 1;
                    summary.project_repositories_rewrapped += 1;
                } else {
                    summary.skipped += 1;
                }
            }
            None => {
                summary.skipped += 1;
            }
        }

        if changed {
            sqlx::query(
                "UPDATE project_repositories \
                 SET encrypted_token = $2, webhook_secret_encrypted = $3, updated_at = $4 \
                 WHERE id = $1",
            )
            .bind(row.id)
            .bind(&next_token)
            .bind(&next_webhook)
            .bind(now)
            .execute(&mut *conn)
            .await?;
        }
    }

    // 3. Заголовки и переменные окружения MCP-серверов.
    let servers: Vec<McpSecretRow> = sqlx::query_as(
        "SELECT id, encrypted_headers, encrypted_env \
         FROM mcp_servers \
         ORDER BY id ASC \
         FOR UPDATE",
    )
    .fetch_all(&mut *conn)
    .await?;

    for row in servers {
        let mut next_headers = row.encrypted_headers;
        let mut next_env = row.encrypted_env;
        let mut changed = false;

        match next_headers.as_deref().filter(|s| !s.is_empty()) {
            Some(hdr_env) => {
                let aad = headers_aad(row.id);
                if let Some(rewrapped) = rewrap_envelope(keyring, hdr_env, &aad, None, force)? {
                    next_headers = Some(rewrapped);
                    changed = true;
                    summary.rewrapped += 1;
                    summary.mcp_servers_rewrapped += 1;
                } else {
                    summary.skipped += 1;
                }
            }
            None => {
                summary.skipped += 1;
            }
        }

        match next_env.as_deref().filter(|s| !s.is_empty()) {
            Some(env_ct) => {
                let aad = env_aad(row.id);
                if let Some(rewrapped) = rewrap_envelope(keyring, env_ct, &aad, None, force)? {
                    next_env = Some(rewrapped);
                    changed = true;
                    summary.rewrapped += 1;
                    summary.mcp_servers_rewrapped += 1;
                } else {
                    summary.skipped += 1;
                }
            }
            None => {
                summary.skipped += 1;
            }
        }

        if changed {
            sqlx::query(
                "UPDATE mcp_servers \
                 SET encrypted_headers = $2, encrypted_env = $3, updated_at = $4 \
                 WHERE id = $1",
            )
            .bind(row.id)
            .bind(&next_headers)
            .bind(&next_env)
            .bind(now)
            .execute(&mut *conn)
            .await?;
        }
    }

    Ok(summary)
}

/// Запускает транзакционное перешифрование всех секретов в БД и печатает только счётчики.
pub async fn run_crypto_rewrap(
    db: &Database,
    settings: &Settings,
    force: bool,
) -> Result<RewrapSummary> {
    let keyring = settings.keyring()?;
    let mut tx = db.pool().begin().await?;
    let summary = rewrap_all_secrets(&mut tx, &keyring, force).await?;
    tx.commit().await?;

    println!(
        "rewrap завершён (active_kid={}): перешифровано={} (model_providers={}, project_repositories={}, mcp_servers={}), пропущено={}",
        summary.active_kid,
        summary.rewrapped,
        summary.model_providers_rewrapped,
        summary.project_repositories_rewrapped,
        summary.mcp_servers_rewrapped,
        summary.skipped,
    );

    Ok(summary)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rewrap_envelope_upgrades_v1_and_old_kid_and_respects_force() {
        let k1 = CryptoKeyring::generate_key_b64();
        let k2 = CryptoKeyring::generate_key_b64();
        let ring_old = CryptoKeyring::from_raw(Some(&format!("k1:{k1}")), None).unwrap();
        let ring_rotated =
            CryptoKeyring::from_raw(Some(&format!("k2:{k2},k1:{k1}")), None).unwrap();

        let ws_id = Uuid::new_v4();
        let provider_id = Uuid::new_v4();
        let v2_aad = provider_v2_aad(ws_id, provider_id);
        let legacy_aad = provider_legacy_v1_aad(provider_id);

        // Имитация v1 конверта с legacy AAD.
        let tmp_v2 = ring_old
            .encrypt("sk-live-secret-9999", &legacy_aad)
            .unwrap();
        let parts: Vec<&str> = tmp_v2.split('.').collect();
        let v1_envelope = format!("v1.{}.{}.{}.{}", parts[2], parts[3], parts[4], parts[5]);

        // Переупаковка v1 + legacy AAD -> v2 + k2 + v2_aad.
        let upgraded = rewrap_envelope(
            &ring_rotated,
            &v1_envelope,
            &v2_aad,
            Some(&legacy_aad),
            false,
        )
        .unwrap()
        .expect("v1 envelope must be upgraded");
        assert!(upgraded.starts_with("v2.k2."));
        assert_eq!(
            ring_rotated.decrypt(&upgraded, &v2_aad, None).unwrap(),
            "sk-live-secret-9999"
        );

        // Повтор без --force пропускается.
        let skipped =
            rewrap_envelope(&ring_rotated, &upgraded, &v2_aad, Some(&legacy_aad), false).unwrap();
        assert!(skipped.is_none());

        // С --force перешифровывается заново новым DEK/nonce.
        let forced = rewrap_envelope(&ring_rotated, &upgraded, &v2_aad, Some(&legacy_aad), true)
            .unwrap()
            .expect("force rewrap must produce fresh ciphertext");
        assert!(forced.starts_with("v2.k2."));
        assert_ne!(forced, upgraded);
        assert_eq!(
            ring_rotated.decrypt(&forced, &v2_aad, None).unwrap(),
            "sk-live-secret-9999"
        );
    }

    #[test]
    fn rewrap_envelope_rotates_repo_and_mcp_aads() {
        let k1 = CryptoKeyring::generate_key_b64();
        let k2 = CryptoKeyring::generate_key_b64();
        let ring1 = CryptoKeyring::from_raw(Some(&format!("k1:{k1}")), None).unwrap();
        let ring2 = CryptoKeyring::from_raw(Some(&format!("k2:{k2},k1:{k1}")), None).unwrap();

        let id = Uuid::new_v4();
        for (secret, aad) in [
            ("ghp_eval_token_12345", repository_aad(id)),
            ("whsec_eval_secret_67890", webhook_secret_aad(id)),
            (r#"{"Authorization":"Bearer tok"}"#, headers_aad(id)),
            (r#"{"API_TOKEN":"secret"}"#, env_aad(id)),
        ] {
            let ct1 = ring1.encrypt(secret, &aad).unwrap();
            let ct2 = rewrap_envelope(&ring2, &ct1, &aad, None, false)
                .unwrap()
                .expect("old kid must rotate");
            assert!(ct2.starts_with("v2.k2."));
            assert_eq!(ring2.decrypt(&ct2, &aad, None).unwrap(), secret);
        }
    }
}
