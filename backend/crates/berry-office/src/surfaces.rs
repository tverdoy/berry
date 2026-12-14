//! Реестр поверхностей интерфейса (`SurfaceDescriptor`): единый список из 10 поверхностей
//! для backend API, тулза `open_surface` и клиентского роутера.

use std::collections::{BTreeMap, HashSet};

use berry_core::{AppError, Result};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::contracts::{
    ACTION_APPROVAL_READ, ACTION_ARTIFACT_READ, ACTION_COO_READ, ACTION_IMP_READ,
    ACTION_QUESTION_READ, ACTION_TASK_READ, ACTION_TOOL_READ, ACTION_WORKFLOW_READ,
    ERROR_INVALID_SURFACE,
};

/// Область данных поверхности: проект.
pub const SURFACE_SCOPE_PROJECT: &str = "project";
/// Область данных поверхности: workspace.
pub const SURFACE_SCOPE_WORKSPACE: &str = "workspace";

/// Плейсхолдеры маршрутов поверхностей (совпадают с клиентским роутером).
pub const PLACEHOLDER_WORKSPACE: &str = "{workspaceId}";
pub const PLACEHOLDER_PROJECT: &str = "{projectId}";
pub const PLACEHOLDER_TASK: &str = "{taskId}";
pub const PLACEHOLDER_ARTIFACT: &str = "{artifactId}";
pub const PLACEHOLDER_IMP: &str = "{impId}";

/// Допустимые разделы поверхности `settings` (`?section=...`).
pub const SETTINGS_SECTIONS: &[&str] = &[
    "general",
    "tools",
    "roles",
    "playbooks",
    "environment",
    "repository",
    "mcp",
    "providers",
];

/// Описание одной поверхности интерфейса в реестре.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub struct SurfaceDescriptor {
    pub key: &'static str,
    #[serde(skip_serializing)]
    pub title: &'static str,
    pub scope: &'static str,
    pub route: &'static str,
    #[serde(skip_serializing)]
    pub shell_path: &'static str,
    #[serde(rename = "read_permission")]
    pub required_action: &'static str,
    pub params: &'static [&'static str],
    #[serde(skip_serializing)]
    pub optional_params: &'static [&'static str],
}

/// Все 10 канонических поверхностей `berry`.
pub const SURFACE_DESCRIPTORS: &[SurfaceDescriptor] = &[
    SurfaceDescriptor {
        key: "board",
        title: "Доска задач",
        scope: SURFACE_SCOPE_PROJECT,
        route: "/workspaces/{workspaceId}/projects/{projectId}/board",
        shell_path: "board",
        required_action: ACTION_TASK_READ,
        params: &[],
        optional_params: &[],
    },
    SurfaceDescriptor {
        key: "task",
        title: "Задача",
        scope: SURFACE_SCOPE_PROJECT,
        route: "/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}",
        shell_path: "tasks/{taskId}",
        required_action: ACTION_TASK_READ,
        params: &["task_id"],
        optional_params: &[],
    },
    SurfaceDescriptor {
        key: "workflow",
        title: "Граф воркфлоу",
        scope: SURFACE_SCOPE_PROJECT,
        route: "/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}/workflow",
        shell_path: "tasks/{taskId}/workflow",
        required_action: ACTION_WORKFLOW_READ,
        params: &["task_id"],
        optional_params: &[],
    },
    SurfaceDescriptor {
        key: "artifact",
        title: "Артефакт",
        scope: SURFACE_SCOPE_PROJECT,
        route: "/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}/artifacts/{artifactId}",
        shell_path: "tasks/{taskId}/artifacts/{artifactId}",
        required_action: ACTION_ARTIFACT_READ,
        params: &["task_id", "artifact_id"],
        optional_params: &[],
    },
    SurfaceDescriptor {
        key: "questions",
        title: "Очередь вопросов",
        scope: SURFACE_SCOPE_WORKSPACE,
        route: "/workspaces/{workspaceId}/projects/{projectId}/queues/questions",
        shell_path: "queues/questions",
        required_action: ACTION_QUESTION_READ,
        params: &[],
        optional_params: &[],
    },
    SurfaceDescriptor {
        key: "approvals",
        title: "Очередь подтверждений",
        scope: SURFACE_SCOPE_WORKSPACE,
        route: "/workspaces/{workspaceId}/projects/{projectId}/queues/approvals",
        shell_path: "queues/approvals",
        required_action: ACTION_APPROVAL_READ,
        params: &[],
        optional_params: &[],
    },
    SurfaceDescriptor {
        key: "settings",
        title: "Настройки проекта",
        scope: SURFACE_SCOPE_PROJECT,
        route: "/workspaces/{workspaceId}/projects/{projectId}/settings",
        shell_path: "settings",
        required_action: ACTION_TOOL_READ,
        params: &[],
        optional_params: &["section"],
    },
    SurfaceDescriptor {
        key: "coo",
        title: "Метрики и находки",
        scope: SURFACE_SCOPE_PROJECT,
        route: "/workspaces/{workspaceId}/projects/{projectId}/coo",
        shell_path: "coo",
        required_action: ACTION_COO_READ,
        params: &[],
        optional_params: &[],
    },
    SurfaceDescriptor {
        key: "improvements",
        title: "Предложения улучшения",
        scope: SURFACE_SCOPE_PROJECT,
        route: "/workspaces/{workspaceId}/projects/{projectId}/improvements",
        shell_path: "improvements",
        required_action: ACTION_IMP_READ,
        params: &[],
        optional_params: &[],
    },
    SurfaceDescriptor {
        key: "improvement",
        title: "Предложение улучшения",
        scope: SURFACE_SCOPE_PROJECT,
        route: "/workspaces/{workspaceId}/projects/{projectId}/improvements/{impId}",
        shell_path: "improvements/{impId}",
        required_action: ACTION_IMP_READ,
        params: &["imp_id"],
        optional_params: &[],
    },
];

/// Ключи всех 10 поверхностей реестра.
pub const SURFACE_KEYS: &[&str] = &[
    "board",
    "task",
    "workflow",
    "artifact",
    "questions",
    "approvals",
    "settings",
    "coo",
    "improvements",
    "improvement",
];

/// Возвращает описание поверхности по ключу (`None` для неизвестной поверхности).
pub fn surface_descriptor(key: &str) -> Option<&'static SurfaceDescriptor> {
    SURFACE_DESCRIPTORS.iter().find(|d| d.key == key)
}

/// Проверяет, зарегистрирован ли ключ поверхности в реестре.
pub fn is_surface_key(key: &str) -> bool {
    surface_descriptor(key).is_some()
}

/// Строит deep-link путь поверхности по её ключу и параметрам.
pub fn surface_path(
    key: &str,
    workspace_id: Uuid,
    project_id: Uuid,
    task_id: Option<&str>,
    artifact_id: Option<&str>,
    imp_id: Option<&str>,
    section: Option<&str>,
) -> Option<String> {
    let desc = surface_descriptor(key)?;
    let mut path = desc
        .route
        .replace(PLACEHOLDER_WORKSPACE, &workspace_id.to_string())
        .replace(PLACEHOLDER_PROJECT, &project_id.to_string())
        .replace(PLACEHOLDER_TASK, task_id.unwrap_or(""))
        .replace(PLACEHOLDER_ARTIFACT, artifact_id.unwrap_or(""))
        .replace(PLACEHOLDER_IMP, imp_id.unwrap_or(""));

    if key == "settings"
        && let Some(sec) = section.map(str::trim).filter(|s| !s.is_empty())
    {
        path.push_str("?section=");
        path.push_str(sec);
    }
    Some(path)
}

/// Проверенный запрос открытия поверхности (`open_surface`) с готовым deep-link и параметрами.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ValidatedSurfaceOpen {
    pub surface: String,
    pub path: String,
    pub params: BTreeMap<String, String>,
    pub required_action: String,
    pub task_id: Option<Uuid>,
    pub artifact_id: Option<Uuid>,
    pub imp_id: Option<Uuid>,
    pub section: Option<String>,
}

/// Проверяет ключ поверхности, обязательные/опциональные параметры и строит deep-link.
///
/// При любом расхождении (неизвестная поверхность, лишние/отсутствующие параметры,
/// некорректный UUID или неизвестная секция настроек) возвращает ошибку с кодом `invalid_surface`.
pub fn validate_surface_open(
    surface: &str,
    raw_params: Option<&Value>,
    workspace_id: Uuid,
    project_id: Uuid,
) -> Result<ValidatedSurfaceOpen> {
    let clean_surface = surface.trim();
    let Some(desc) = surface_descriptor(clean_surface) else {
        let label = if clean_surface.is_empty() {
            "(пусто)"
        } else {
            clean_surface
        };
        return Err(AppError::validation_code(
            ERROR_INVALID_SURFACE,
            format!("Неизвестная поверхность: {label}"),
        ));
    };

    let empty_map = serde_json::Map::new();
    let params_obj = match raw_params {
        None | Some(Value::Null) => &empty_map,
        Some(Value::Object(map)) => map,
        Some(_) => {
            return Err(AppError::validation_code(
                ERROR_INVALID_SURFACE,
                "Параметры поверхности должны быть объектом",
            ));
        }
    };

    let allowed: HashSet<&str> = desc
        .params
        .iter()
        .chain(desc.optional_params.iter())
        .copied()
        .collect();
    let mut unknown: Vec<&str> = params_obj
        .keys()
        .map(String::as_str)
        .filter(|k| !allowed.contains(k))
        .collect();
    if !unknown.is_empty() {
        unknown.sort_unstable();
        return Err(AppError::validation_code(
            ERROR_INVALID_SURFACE,
            format!("Неизвестные параметры поверхности: {}", unknown.join(", ")),
        ));
    }

    let mut resolved = BTreeMap::new();
    let mut task_id = None;
    let mut artifact_id = None;
    let mut imp_id = None;
    let mut section = None;

    for &required_name in desc.params {
        let raw = params_obj.get(required_name);
        let value = extract_non_empty_param(raw).ok_or_else(|| {
            AppError::validation_code(
                ERROR_INVALID_SURFACE,
                format!("Поверхность требует параметр {required_name}"),
            )
        })?;
        match required_name {
            "task_id" => {
                let parsed = parse_surface_uuid(value, "task_id")?;
                task_id = Some(parsed);
                resolved.insert("task_id".to_string(), parsed.to_string());
            }
            "artifact_id" => {
                let parsed = parse_surface_uuid(value, "artifact_id")?;
                artifact_id = Some(parsed);
                resolved.insert("artifact_id".to_string(), parsed.to_string());
            }
            "imp_id" => {
                let parsed = parse_surface_uuid(value, "imp_id")?;
                imp_id = Some(parsed);
                resolved.insert("imp_id".to_string(), parsed.to_string());
            }
            other => {
                resolved.insert(other.to_string(), value.to_string());
            }
        }
    }

    for &opt_name in desc.optional_params {
        let Some(value) = extract_non_empty_param(params_obj.get(opt_name)) else {
            continue;
        };
        if opt_name == "section" {
            if !SETTINGS_SECTIONS.contains(&value) {
                return Err(AppError::validation_code(
                    ERROR_INVALID_SURFACE,
                    format!("Неизвестный раздел настроек: {value}"),
                ));
            }
            section = Some(value.to_string());
            resolved.insert("section".to_string(), value.to_string());
        } else {
            resolved.insert(opt_name.to_string(), value.to_string());
        }
    }

    let path = surface_path(
        clean_surface,
        workspace_id,
        project_id,
        resolved.get("task_id").map(String::as_str),
        resolved.get("artifact_id").map(String::as_str),
        resolved.get("imp_id").map(String::as_str),
        resolved.get("section").map(String::as_str),
    )
    .ok_or_else(|| {
        AppError::validation_code(
            ERROR_INVALID_SURFACE,
            format!("Неизвестная поверхность: {clean_surface}"),
        )
    })?;

    Ok(ValidatedSurfaceOpen {
        surface: clean_surface.to_string(),
        path,
        params: resolved,
        required_action: desc.required_action.to_string(),
        task_id,
        artifact_id,
        imp_id,
        section,
    })
}

fn extract_non_empty_param(raw: Option<&Value>) -> Option<&str> {
    raw.and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

fn parse_surface_uuid(raw: &str, field: &str) -> Result<Uuid> {
    Uuid::parse_str(raw).map_err(|_| {
        AppError::validation_code(
            ERROR_INVALID_SURFACE,
            format!("Некорректный идентификатор {field}"),
        )
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn registry_has_all_ten_surfaces_and_serializes_read_permission() {
        assert_eq!(SURFACE_DESCRIPTORS.len(), 10);
        assert_eq!(SURFACE_KEYS.len(), 10);
        for key in SURFACE_KEYS {
            assert!(is_surface_key(key));
            let desc = surface_descriptor(key).unwrap();
            let serialized = serde_json::to_value(desc).unwrap();
            assert_eq!(serialized["key"], *key);
            assert_eq!(serialized["read_permission"], desc.required_action);
        }

        let settings = surface_descriptor("settings").unwrap();
        assert_eq!(settings.optional_params, &["section"]);
        assert_eq!(settings.required_action, ACTION_TOOL_READ);
        assert_eq!(
            surface_descriptor("questions").unwrap().scope,
            SURFACE_SCOPE_WORKSPACE
        );
        assert_eq!(
            surface_descriptor("approvals").unwrap().scope,
            SURFACE_SCOPE_WORKSPACE
        );
    }

    #[test]
    fn validate_surface_open_checks_params_sections_and_paths() {
        let ws = Uuid::new_v4();
        let proj = Uuid::new_v4();
        let task = Uuid::new_v4();
        let art = Uuid::new_v4();
        let imp = Uuid::new_v4();

        let board = validate_surface_open("board", None, ws, proj).unwrap();
        assert_eq!(
            board.path,
            format!("/workspaces/{ws}/projects/{proj}/board")
        );
        assert!(board.params.is_empty());

        let artifact = validate_surface_open(
            "artifact",
            Some(&json!({"task_id": task.to_string(), "artifact_id": art.to_string()})),
            ws,
            proj,
        )
        .unwrap();
        assert_eq!(
            artifact.path,
            format!("/workspaces/{ws}/projects/{proj}/tasks/{task}/artifacts/{art}")
        );
        assert_eq!(artifact.task_id, Some(task));
        assert_eq!(artifact.artifact_id, Some(art));

        let settings =
            validate_surface_open("settings", Some(&json!({"section": "playbooks"})), ws, proj)
                .unwrap();
        assert_eq!(
            settings.path,
            format!("/workspaces/{ws}/projects/{proj}/settings?section=playbooks")
        );

        let improvement = validate_surface_open(
            "improvement",
            Some(&json!({"imp_id": imp.to_string()})),
            ws,
            proj,
        )
        .unwrap();
        assert_eq!(
            improvement.path,
            format!("/workspaces/{ws}/projects/{proj}/improvements/{imp}")
        );

        // Ошибки должны нести код `invalid_surface`.
        let unknown_err = validate_surface_open("nonexistent", None, ws, proj).unwrap_err();
        assert_eq!(unknown_err.code, ERROR_INVALID_SURFACE);

        let missing_err = validate_surface_open("task", Some(&json!({})), ws, proj).unwrap_err();
        assert_eq!(missing_err.code, ERROR_INVALID_SURFACE);

        let extra_err = validate_surface_open(
            "board",
            Some(&json!({"task_id": task.to_string()})),
            ws,
            proj,
        )
        .unwrap_err();
        assert_eq!(extra_err.code, ERROR_INVALID_SURFACE);

        let bad_section =
            validate_surface_open("settings", Some(&json!({"section": "hacked"})), ws, proj)
                .unwrap_err();
        assert_eq!(bad_section.code, ERROR_INVALID_SURFACE);

        let bad_uuid = validate_surface_open(
            "workflow",
            Some(&json!({"task_id": "not-a-uuid"})),
            ws,
            proj,
        )
        .unwrap_err();
        assert_eq!(bad_uuid.code, ERROR_INVALID_SURFACE);
    }
}
