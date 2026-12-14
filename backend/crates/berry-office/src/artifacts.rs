//! Артефакты задачи (`artifacts`, `artifact_revisions`): создание, чтение с UTF-8 усечением
//! и метаданными просмотра (`diff` / `pull_request`), версионированное редактирование `spec`
//! и история ревизий.

use berry_core::{AppError, Result};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sqlx::PgConnection;
use url::Url;
use uuid::Uuid;

use crate::contracts::{
    ArtifactKind, ERROR_INVALID_ARGUMENTS, EVENT_ARTIFACT_CREATED, EVENT_ARTIFACT_UPDATED,
};
use crate::models::{Artifact, ArtifactRevision};

/// Максимальная длина названия артефакта (ограничение колонки БД).
pub const MAX_ARTIFACT_TITLE_LENGTH: usize = 500;
/// Максимальная длина URL артефакта (ограничение колонки БД).
pub const MAX_ARTIFACT_URL_LENGTH: usize = 2048;
/// Максимальный размер содержимого редактируемого `spec`-артефакта (1 MiB).
pub const MAX_ARTIFACT_CONTENT_BYTES: usize = 1_048_576;
/// Размер содержимого по умолчанию для поверхности просмотра артефакта (64 KiB).
pub const DEFAULT_SURFACE_ARTIFACT_MAX_BYTES: usize = 65_536;
/// Обязательные ключи метаданных просмотра для артефакта вида `pull_request`.
pub const PULL_REQUEST_KEYS: &[&str] = &[
    "provider",
    "repository",
    "number",
    "url",
    "head_branch",
    "base_branch",
];

const ARTIFACT_COLUMNS: &str = "id, workspace_id, task_id, step_id, node_execution_id, kind, \
    title, content, url, version, metadata, created_at, updated_at";

const REVISION_COLUMNS: &str = "id, artifact_id, version, content, edited_by, created_at";

/// Входные параметры создания артефакта задачи.
#[derive(Debug, Clone)]
pub struct CreateArtifactInput {
    pub workspace_id: Uuid,
    pub project_id: Uuid,
    pub task_id: Uuid,
    pub step_id: Option<Uuid>,
    pub node_execution_id: Option<Uuid>,
    pub kind: ArtifactKind,
    pub title: String,
    pub content: Option<String>,
    pub url: Option<String>,
    pub metadata: Option<Value>,
    pub now: Option<DateTime<Utc>>,
}

/// Представление артефакта для поверхности просмотра: усечённое содержимое,
/// полный размер в байтах (`size` и `size_bytes`), флаг `truncated` и обогащённые метаданные.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ArtifactDetail {
    pub id: Uuid,
    pub workspace_id: Uuid,
    pub task_id: Uuid,
    pub step_id: Option<Uuid>,
    pub node_execution_id: Option<Uuid>,
    pub kind: ArtifactKind,
    pub title: String,
    pub content: Option<String>,
    pub url: Option<String>,
    pub version: i32,
    pub metadata: Value,
    pub size: usize,
    pub size_bytes: usize,
    pub truncated: bool,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Представление одной ревизии артефакта с усечением содержимого.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ArtifactRevisionView {
    pub id: Uuid,
    pub artifact_id: Uuid,
    pub version: i32,
    pub content: String,
    pub content_bytes: usize,
    pub truncated: bool,
    pub edited_by: Option<Uuid>,
    pub created_at: DateTime<Utc>,
}

/// Проверяет и нормализует название артефакта (`1..=500` символов).
pub fn validate_artifact_title(title: &str) -> Result<String> {
    let cleaned = title.trim();
    if cleaned.is_empty() {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Название артефакта не может быть пустым",
        ));
    }
    if cleaned.chars().count() > MAX_ARTIFACT_TITLE_LENGTH {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            format!("Название артефакта длиннее {MAX_ARTIFACT_TITLE_LENGTH} символов"),
        ));
    }
    Ok(cleaned.to_string())
}

/// Строго проверяет внешний URL артефакта: схемы `http:`/`https:`, непустой хост,
/// отсутствие управляющих символов и длина не более 2048 символов.
pub fn validate_external_url(raw_url: &str) -> Result<String> {
    let clean = raw_url.trim();
    if clean.chars().count() > MAX_ARTIFACT_URL_LENGTH {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            format!("Адрес артефакта длиннее {MAX_ARTIFACT_URL_LENGTH} символов"),
        ));
    }
    if clean.chars().any(|ch| (ch as u32) < 0x20 || ch == '\x7f') {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Адрес артефакта содержит недопустимые управляющие символы",
        ));
    }
    let parsed = Url::parse(clean).map_err(|_| {
        AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Адрес артефакта должен использовать схему http или https и содержать имя хоста",
        )
    })?;
    let scheme_ok = matches!(parsed.scheme(), "http" | "https");
    let host_ok = parsed.host_str().is_some_and(|h| !h.is_empty());
    if !scheme_ok || !host_ok {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Адрес артефакта должен использовать схему http или https и содержать имя хоста",
        ));
    }
    Ok(clean.to_string())
}

/// Проверяет инвариант `content IS NOT NULL OR url IS NOT NULL` и валидность URL.
pub fn validate_content_and_url(
    content: Option<&str>,
    url: Option<&str>,
) -> Result<(Option<String>, Option<String>)> {
    let clean_content = content.filter(|s| !s.trim().is_empty()).map(str::to_string);
    let clean_url = url
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(validate_external_url)
        .transpose()?;

    if clean_content.is_none() && clean_url.is_none() {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Артефакт должен содержать содержимое или адрес",
        ));
    }
    Ok((clean_content, clean_url))
}

/// Проверяет JSON-объект метаданных артефакта и валидирует `metadata.url`, если он задан.
pub fn clean_artifact_metadata(metadata: Option<&Value>) -> Result<Value> {
    let Some(raw) = metadata else {
        return Ok(Value::Object(Map::new()));
    };
    if raw.is_null() {
        return Ok(Value::Object(Map::new()));
    }
    let Some(obj) = raw.as_object() else {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Метаданные артефакта должны быть объектом с JSON-значениями",
        ));
    };
    let mut cleaned = obj.clone();
    if let Some(meta_url) = cleaned.get("url")
        && !meta_url.is_null()
    {
        let Some(s) = meta_url.as_str() else {
            return Err(AppError::validation_code(
                ERROR_INVALID_ARGUMENTS,
                "Поле metadata.url должно быть строкой с адресом http или https",
            ));
        };
        let valid = validate_external_url(s)?;
        cleaned.insert("url".to_string(), Value::String(valid));
    }
    Ok(Value::Object(cleaned))
}

/// Обрезает UTF-8 содержимое артефакта до `max_bytes` по границе символа.
///
/// Возвращает `(усечённая_строка, полный_размер_в_байтах, было_ли_усечение)`.
pub fn truncate_utf8_bytes(
    content: Option<&str>,
    max_bytes: usize,
) -> (Option<String>, usize, bool) {
    let Some(text) = content else {
        return (None, 0, false);
    };
    let limit = max_bytes.max(1);
    let total_bytes = text.len();
    if total_bytes <= limit {
        return (Some(text.to_string()), total_bytes, false);
    }
    let mut end = limit;
    while end > 0 && !text.is_char_boundary(end) {
        end -= 1;
    }
    (Some(text[..end].to_string()), total_bytes, true)
}

/// Подсчитывает число добавленных и удалённых строк в unified diff.
///
/// Служебные заголовки (`diff --git`, `index `, `--- `, `+++ `, `@@`) не учитываются.
pub fn diff_line_counts(content: Option<&str>) -> (usize, usize) {
    let Some(text) = content else {
        return (0, 0);
    };
    let mut added = 0usize;
    let mut removed = 0usize;
    for line in text.split('\n') {
        if line.starts_with("diff --git")
            || line.starts_with("index ")
            || line.starts_with("--- ")
            || line.starts_with("+++ ")
            || line.starts_with("@@")
        {
            continue;
        }
        if line.starts_with('+') {
            added += 1;
        } else if line.starts_with('-') {
            removed += 1;
        }
    }
    (added, removed)
}

/// Обогащает метаданные артефакта для поверхности просмотра (`diff` и `pull_request`).
pub fn enrich_view_metadata(
    kind: ArtifactKind,
    metadata: &Value,
    content: Option<&str>,
    url: Option<&str>,
) -> Value {
    let mut map = metadata.as_object().cloned().unwrap_or_default();
    match kind {
        ArtifactKind::Diff => {
            let (added, removed) = diff_line_counts(content);
            map.entry("added_lines".to_string())
                .or_insert_with(|| json!(added));
            map.entry("removed_lines".to_string())
                .or_insert_with(|| json!(removed));
        }
        ArtifactKind::PullRequest => {
            if map.get("url").is_none_or(Value::is_null)
                && let Some(u) = url.filter(|s| !s.is_empty())
            {
                map.insert("url".to_string(), Value::String(u.to_string()));
            }
            for &key in PULL_REQUEST_KEYS {
                map.entry(key.to_string()).or_insert(Value::Null);
            }
        }
        _ => {}
    }
    Value::Object(map)
}

/// Преобразует модель `Artifact` в `ArtifactDetail` с усечением и метаданными просмотра.
pub fn to_artifact_detail(artifact: &Artifact, max_bytes: usize) -> ArtifactDetail {
    let (content, size, truncated) = truncate_utf8_bytes(artifact.content.as_deref(), max_bytes);
    let metadata = enrich_view_metadata(
        artifact.kind,
        &artifact.metadata,
        artifact.content.as_deref(),
        artifact.url.as_deref(),
    );
    ArtifactDetail {
        id: artifact.id,
        workspace_id: artifact.workspace_id,
        task_id: artifact.task_id,
        step_id: artifact.step_id,
        node_execution_id: artifact.node_execution_id,
        kind: artifact.kind,
        title: artifact.title.clone(),
        content,
        url: artifact.url.clone(),
        version: artifact.version,
        metadata,
        size,
        size_bytes: size,
        truncated,
        created_at: artifact.created_at,
        updated_at: artifact.updated_at,
    }
}

/// Преобразует `ArtifactRevision` в `ArtifactRevisionView` с UTF-8 усечением содержимого.
pub fn to_revision_view(revision: &ArtifactRevision, max_bytes: usize) -> ArtifactRevisionView {
    let (content, content_bytes, truncated) =
        truncate_utf8_bytes(Some(revision.content.as_str()), max_bytes);
    ArtifactRevisionView {
        id: revision.id,
        artifact_id: revision.artifact_id,
        version: revision.version,
        content: content.unwrap_or_default(),
        content_bytes,
        truncated,
        edited_by: revision.edited_by,
        created_at: revision.created_at,
    }
}

/// Длина содержимого артефакта в символах (для событий и ответов тулзов без раскрытия текста).
pub fn artifact_content_length(artifact: &Artifact) -> usize {
    artifact.content.as_deref().map_or(0, |s| s.chars().count())
}

/// Создаёт артефакт задачи, сохраняет ревизию `v1` для `spec` и публикует `artifact.created`.
pub async fn create_artifact(
    conn: &mut PgConnection,
    input: CreateArtifactInput,
) -> Result<Artifact> {
    let clean_title = validate_artifact_title(&input.title)?;
    let (clean_content, clean_url) =
        validate_content_and_url(input.content.as_deref(), input.url.as_deref())?;
    let clean_meta = clean_artifact_metadata(input.metadata.as_ref())?;

    let created_at = next_artifact_created_at(conn, input.task_id, input.now).await?;
    let artifact_id = Uuid::new_v4();
    let sql = format!(
        "INSERT INTO artifacts ( \
            id, workspace_id, task_id, step_id, node_execution_id, kind, \
            title, content, url, version, metadata, created_at, updated_at \
         ) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 1, $10, $11, $11) \
         RETURNING {ARTIFACT_COLUMNS}"
    );
    let artifact: Artifact = sqlx::query_as(&sql)
        .bind(artifact_id)
        .bind(input.workspace_id)
        .bind(input.task_id)
        .bind(input.step_id)
        .bind(input.node_execution_id)
        .bind(input.kind.as_str())
        .bind(&clean_title)
        .bind(&clean_content)
        .bind(&clean_url)
        .bind(&clean_meta)
        .bind(created_at)
        .fetch_one(&mut *conn)
        .await?;

    if input.kind == ArtifactKind::Spec
        && let Some(ref spec_body) = clean_content
    {
        sqlx::query(
            "INSERT INTO artifact_revisions (id, artifact_id, version, content, edited_by, created_at) \
             VALUES ($1, $2, 1, $3, NULL, $4)",
        )
        .bind(Uuid::new_v4())
        .bind(artifact.id)
        .bind(spec_body)
        .bind(created_at)
        .execute(&mut *conn)
        .await?;
    }

    let ev = PublishInput::new(
        EVENT_ARTIFACT_CREATED,
        format!("artifact:{}:created", artifact.id),
        json!({
            "entity_type": "artifact",
            "entity_id": artifact.id.to_string(),
            "workspace_id": input.workspace_id.to_string(),
            "project_id": input.project_id.to_string(),
            "task_id": input.task_id.to_string(),
            "step_id": input.step_id.map(|s| s.to_string()),
            "node_execution_id": input.node_execution_id.map(|n| n.to_string()),
            "kind": input.kind.as_str(),
            "content_length": artifact_content_length(&artifact),
        }),
    )
    .with_workspace_id(input.workspace_id)
    .with_project_id(input.project_id)
    .with_task_id(input.task_id);
    let _ = publish_event(conn, &ev).await?;

    metrics().inc_counter("office_artifacts_total", &[("kind", input.kind.as_str())]);

    Ok(artifact)
}

/// Возвращает список артефактов задачи в порядке создания.
pub async fn list_task_artifacts(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    task_id: Uuid,
) -> Result<Vec<Artifact>> {
    let sql = format!(
        "SELECT {ARTIFACT_COLUMNS} FROM artifacts \
         WHERE task_id = $1 AND workspace_id = $2 \
         ORDER BY created_at ASC, id ASC"
    );
    let rows: Vec<Artifact> = sqlx::query_as(&sql)
        .bind(task_id)
        .bind(workspace_id)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

/// Возвращает сырую запись артефакта в рамках workspace (или 404).
pub async fn get_artifact_raw(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    artifact_id: Uuid,
) -> Result<Artifact> {
    let sql = format!(
        "SELECT {ARTIFACT_COLUMNS} FROM artifacts \
         WHERE id = $1 AND workspace_id = $2"
    );
    let row: Option<Artifact> = sqlx::query_as(&sql)
        .bind(artifact_id)
        .bind(workspace_id)
        .fetch_optional(&mut *conn)
        .await?;
    row.ok_or_else(|| AppError::not_found("Артефакт не найден"))
}

/// Возвращает артефакт с UTF-8 усечением до `max_bytes`, `size`/`size_bytes`, `truncated`
/// и метаданными просмотра (`diff` / `pull_request`).
pub async fn get_artifact(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    artifact_id: Uuid,
    max_bytes: usize,
) -> Result<ArtifactDetail> {
    let artifact = get_artifact_raw(conn, workspace_id, artifact_id).await?;
    Ok(to_artifact_detail(&artifact, max_bytes))
}

/// Редактирует `spec`-артефакт человеком (`FOR UPDATE`, `<= 1 MiB`), инкрементирует `version`,
/// записывает `ArtifactRevision` и публикует `artifact.updated`.
pub async fn update_spec_artifact(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    artifact_id: Uuid,
    content: &str,
    title: Option<&str>,
    edited_by: Option<Uuid>,
    now: Option<DateTime<Utc>>,
) -> Result<Artifact> {
    let select_sql = format!(
        "SELECT {ARTIFACT_COLUMNS} FROM artifacts \
         WHERE id = $1 AND workspace_id = $2 \
         FOR UPDATE"
    );
    let artifact: Artifact = sqlx::query_as(&select_sql)
        .bind(artifact_id)
        .bind(workspace_id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| AppError::not_found("Артефакт не найден"))?;

    if artifact.kind != ArtifactKind::Spec {
        return Err(AppError::conflict(
            "Редактирование поддерживается только для артефактов вида spec",
        ));
    }
    if content.trim().is_empty() {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            "Содержимое артефакта не может быть пустым",
        ));
    }
    if content.len() > MAX_ARTIFACT_CONTENT_BYTES {
        return Err(AppError::validation_code(
            ERROR_INVALID_ARGUMENTS,
            format!("Содержимое артефакта превышает предел {MAX_ARTIFACT_CONTENT_BYTES} байт"),
        ));
    }
    let next_title = match title {
        Some(t) => validate_artifact_title(t)?,
        None => artifact.title.clone(),
    };

    // Страхуем наличие ревизии текущей версии (если артефакт создан до включения ревизий).
    let existing_rev: Option<Uuid> = sqlx::query_scalar(
        "SELECT id FROM artifact_revisions WHERE artifact_id = $1 AND version = $2",
    )
    .bind(artifact.id)
    .bind(artifact.version)
    .fetch_optional(&mut *conn)
    .await?;
    if existing_rev.is_none()
        && let Some(ref prev_content) = artifact.content
    {
        sqlx::query(
            "INSERT INTO artifact_revisions (id, artifact_id, version, content, edited_by, created_at) \
             VALUES ($1, $2, $3, $4, NULL, $5)",
        )
        .bind(Uuid::new_v4())
        .bind(artifact.id)
        .bind(artifact.version)
        .bind(prev_content)
        .bind(artifact.updated_at)
        .execute(&mut *conn)
        .await?;
    }

    let moment = now.unwrap_or_else(Utc::now);
    let new_version = artifact.version + 1;
    let update_sql = format!(
        "UPDATE artifacts \
         SET title = $2, content = $3, version = $4, updated_at = $5 \
         WHERE id = $1 \
         RETURNING {ARTIFACT_COLUMNS}"
    );
    let updated: Artifact = sqlx::query_as(&update_sql)
        .bind(artifact.id)
        .bind(&next_title)
        .bind(content)
        .bind(new_version)
        .bind(moment)
        .fetch_one(&mut *conn)
        .await?;

    sqlx::query(
        "INSERT INTO artifact_revisions (id, artifact_id, version, content, edited_by, created_at) \
         VALUES ($1, $2, $3, $4, $5, $6)",
    )
    .bind(Uuid::new_v4())
    .bind(updated.id)
    .bind(new_version)
    .bind(content)
    .bind(edited_by)
    .bind(moment)
    .execute(&mut *conn)
    .await?;

    let project_id: Option<Uuid> = sqlx::query_scalar("SELECT project_id FROM tasks WHERE id = $1")
        .bind(updated.task_id)
        .fetch_optional(&mut *conn)
        .await?;

    let ev = PublishInput::new(
        EVENT_ARTIFACT_UPDATED,
        format!("artifact:{}:updated:v{new_version}", updated.id),
        json!({
            "entity_type": "artifact",
            "entity_id": updated.id.to_string(),
            "workspace_id": workspace_id.to_string(),
            "project_id": project_id.map(|p| p.to_string()),
            "task_id": updated.task_id.to_string(),
            "kind": updated.kind.as_str(),
            "version": new_version,
            "edited_by": edited_by.map(|u| u.to_string()),
            "content_length": content.chars().count(),
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id_opt(project_id)
    .with_task_id(updated.task_id);
    let _ = publish_event(conn, &ev).await?;

    Ok(updated)
}

/// Возвращает историю ревизий артефакта в порядке возрастания версий с пагинацией.
pub async fn list_artifact_revisions(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    artifact_id: Uuid,
    limit: i64,
    offset: i64,
) -> Result<Vec<ArtifactRevision>> {
    let _ = get_artifact_raw(conn, workspace_id, artifact_id).await?;
    let clamped_limit = limit.clamp(1, 200);
    let clamped_offset = offset.max(0);
    let sql = format!(
        "SELECT {REVISION_COLUMNS} FROM artifact_revisions \
         WHERE artifact_id = $1 \
         ORDER BY version ASC \
         LIMIT $2 OFFSET $3"
    );
    let rows: Vec<ArtifactRevision> = sqlx::query_as(&sql)
        .bind(artifact_id)
        .bind(clamped_limit)
        .bind(clamped_offset)
        .fetch_all(&mut *conn)
        .await?;
    Ok(rows)
}

async fn next_artifact_created_at(
    conn: &mut PgConnection,
    task_id: Uuid,
    explicit: Option<DateTime<Utc>>,
) -> Result<DateTime<Utc>> {
    if let Some(ts) = explicit {
        return Ok(ts);
    }
    let latest: Option<DateTime<Utc>> =
        sqlx::query_scalar("SELECT MAX(created_at) FROM artifacts WHERE task_id = $1")
            .bind(task_id)
            .fetch_one(&mut *conn)
            .await?;
    let now = Utc::now();
    match latest {
        Some(prev) => {
            let bumped = prev + chrono::Duration::microseconds(1);
            Ok(now.max(bumped))
        }
        None => Ok(now),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_artifact_url_and_content_invariants() {
        // Нужен хотя бы content или url.
        assert!(validate_content_and_url(None, None).is_err());
        assert!(validate_content_and_url(Some("   "), Some("  ")).is_err());
        assert!(validate_content_and_url(Some("spec body"), None).is_ok());
        assert!(validate_content_and_url(None, Some("https://github.com/org/repo/pull/1")).is_ok());

        // Строгий http/https, без управляющих символов и <= 2048.
        assert!(validate_external_url("http://example.com/a").is_ok());
        assert!(validate_external_url("https://example.com/a?x=1").is_ok());
        assert!(validate_external_url("javascript:alert(1)").is_err());
        assert!(validate_external_url("file:///etc/passwd").is_err());
        assert!(validate_external_url("https://").is_err());
        assert!(validate_external_url("https://example.com/a\nb").is_err());
        let too_long = format!("https://example.com/{}", "a".repeat(2040));
        assert!(validate_external_url(&too_long).is_err());

        // metadata.url тоже валидируется.
        assert!(clean_artifact_metadata(Some(&json!({"url": "ftp://bad.host"}))).is_err());
        assert!(clean_artifact_metadata(Some(&json!({"url": "https://ok.host/pr"}))).is_ok());
        assert!(clean_artifact_metadata(Some(&json!(["not-an-object"]))).is_err());
    }

    #[test]
    fn truncates_utf8_on_char_boundary_and_counts_diff_lines() {
        // Кириллица: каждый символ по 2 байта.
        let cyrillic = "Привет"; // 12 байт
        let (cut, size, truncated) = truncate_utf8_bytes(Some(cyrillic), 5);
        assert_eq!(size, 12);
        assert!(truncated);
        assert_eq!(cut.as_deref(), Some("Пр")); // 4 байта <= 5

        let (full, size2, trunc2) = truncate_utf8_bytes(Some(cyrillic), 12);
        assert_eq!(size2, 12);
        assert!(!trunc2);
        assert_eq!(full.as_deref(), Some("Привет"));

        let diff = "\
diff --git a/src/lib.rs b/src/lib.rs
index 111..222 100644
--- a/src/lib.rs
+++ b/src/lib.rs
@@ -1,3 +1,4 @@
 fn main() {
-    old();
+    new1();
+    new2();
 }";
        assert_eq!(diff_line_counts(Some(diff)), (2, 1));

        let enriched_diff = enrich_view_metadata(ArtifactKind::Diff, &json!({}), Some(diff), None);
        assert_eq!(enriched_diff["added_lines"], 2);
        assert_eq!(enriched_diff["removed_lines"], 1);

        let enriched_pr = enrich_view_metadata(
            ArtifactKind::PullRequest,
            &json!({"provider": "github", "number": 42}),
            None,
            Some("https://github.com/acme/repo/pull/42"),
        );
        assert_eq!(enriched_pr["provider"], "github");
        assert_eq!(enriched_pr["number"], 42);
        assert_eq!(enriched_pr["url"], "https://github.com/acme/repo/pull/42");
        assert!(enriched_pr["repository"].is_null());
        assert!(enriched_pr["head_branch"].is_null());
        assert!(enriched_pr["base_branch"].is_null());

        let now = Utc::now();
        let art = Artifact {
            id: Uuid::new_v4(),
            workspace_id: Uuid::new_v4(),
            task_id: Uuid::new_v4(),
            step_id: None,
            node_execution_id: None,
            kind: ArtifactKind::Diff,
            title: "Patch".to_string(),
            content: Some(diff.to_string()),
            url: None,
            version: 1,
            metadata: json!({}),
            created_at: now,
            updated_at: now,
        };
        let detail = to_artifact_detail(&art, 20);
        assert_eq!(detail.size, diff.len());
        assert_eq!(detail.size_bytes, diff.len());
        assert!(detail.truncated);
        assert_eq!(detail.metadata["added_lines"], 2);
        assert_eq!(detail.metadata["removed_lines"], 1);

        let rev = ArtifactRevision {
            id: Uuid::new_v4(),
            artifact_id: art.id,
            version: 2,
            content: "Спецификация".to_string(),
            edited_by: None,
            created_at: now,
        };
        let rev_view = to_revision_view(&rev, 8);
        assert_eq!(rev_view.content_bytes, "Спецификация".len());
        assert!(rev_view.truncated);
        assert_eq!(rev_view.content, "Спец");
    }
}
