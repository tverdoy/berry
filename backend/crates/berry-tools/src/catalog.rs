//! Каталог всех 20 базовых встроенных тулзов `berry-tools`: кодирование, файловая система,
//! `shell_exec`, `git_*` и `subagent_spawn`.
//!
//! Во всех JSON Schema параметрах `additionalProperties: false`: неизвестный аргумент
//! отклоняется `jsonschema` Draft 2020-12 с кодом `invalid_arguments`.

use berry_agent::{ToolKind, ToolMode, ToolSpec};
use serde::{Deserialize, Serialize};
use serde_json::json;

/// Имя тулза выполнения команд в песочнице.
pub const SHELL_EXEC_TOOL_NAME: &str = "shell_exec";
/// Имя тулза порождения саб-агента.
pub const SUBAGENT_TOOL_NAME: &str = "subagent_spawn";

/// Категория (группа) тулза для каталога и UI.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolCategory {
    Coding,
    Filesystem,
    Shell,
    Git,
    Subagent,
    Mcp,
    Domain,
}

impl ToolCategory {
    /// Строковое имя категории тулза.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Coding => "coding",
            Self::Filesystem => "filesystem",
            Self::Shell => "shell",
            Self::Git => "git",
            Self::Subagent => "subagent",
            Self::Mcp => "mcp",
            Self::Domain => "domain",
        }
    }
}

/// Определяет категорию/группу тулза по его имени и виду.
pub fn tool_category(name: &str, kind: ToolKind) -> ToolCategory {
    if kind == ToolKind::Mcp || name.starts_with("mcp__") {
        return ToolCategory::Mcp;
    }
    if kind == ToolKind::Subagent || name == SUBAGENT_TOOL_NAME {
        return ToolCategory::Subagent;
    }
    match name {
        "read_file" | "edit_file" | "apply_patch" | "write_file" | "delete_file" | "move_file"
        | "glob_files" | "grep_search" => ToolCategory::Coding,
        "fs_read" | "fs_list" | "fs_search" | "fs_write" => ToolCategory::Filesystem,
        "shell_exec" => ToolCategory::Shell,
        "git_status" | "git_diff" | "git_log" | "git_commit" | "git_push" | "git_open_pr" => {
            ToolCategory::Git
        }
        _ => ToolCategory::Domain,
    }
}

/// Спецификация тулза `read_file`.
pub fn read_file_spec() -> ToolSpec {
    ToolSpec {
        name: "read_file".to_string(),
        description: "Прочитать файл рабочей копии с нумерацией строк и поддержкой диапазона \
                      `offset_line`/`limit_lines` без молчаливого усечения больших файлов."
            .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Путь к файлу относительно корня рабочей копии."
                },
                "offset_line": {
                    "type": "integer",
                    "minimum": 1,
                    "default": 1,
                    "description": "Начальный номер строки (1-based)."
                },
                "limit_lines": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 2000,
                    "default": 200,
                    "description": "Максимальное число строк в ответе."
                }
            },
            "required": ["path"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: true,
    }
}

/// Спецификация тулза `edit_file`.
pub fn edit_file_spec() -> ToolSpec {
    ToolSpec {
        name: "edit_file".to_string(),
        description: "Точечно заменить точное вхождение `old_string` на `new_string` в файле \
                      рабочей копии без перезаписи всего файла."
            .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Путь к файлу относительно корня рабочей копии."
                },
                "old_string": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Точный фрагмент текста для замены."
                },
                "new_string": {
                    "type": "string",
                    "description": "Новый текст вместо `old_string`."
                },
                "replace_all": {
                    "type": "boolean",
                    "default": false,
                    "description": "Заменить все вхождения вместо одного уникального."
                }
            },
            "required": ["path", "old_string", "new_string"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: false,
    }
}

/// Спецификация тулза `apply_patch`.
pub fn apply_patch_spec() -> ToolSpec {
    ToolSpec {
        name: "apply_patch".to_string(),
        description: "Применить unified diff к одному или нескольким файлам рабочей копии."
            .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "diff": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Текст патча в формате unified diff."
                }
            },
            "required": ["diff"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: false,
    }
}

/// Спецификация тулза `write_file`.
pub fn write_file_spec() -> ToolSpec {
    ToolSpec {
        name: "write_file".to_string(),
        description: "Создать новый или полностью перезаписать файл рабочей копии.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Путь к файлу относительно корня рабочей копии."
                },
                "content": {
                    "type": "string",
                    "description": "Полное содержимое файла."
                }
            },
            "required": ["path", "content"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: false,
    }
}

/// Спецификация тулза `delete_file`.
pub fn delete_file_spec() -> ToolSpec {
    ToolSpec {
        name: "delete_file".to_string(),
        description: "Удалить регулярный файл рабочей копии.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Путь к удаляемому файлу относительно корня рабочей копии."
                }
            },
            "required": ["path"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: false,
    }
}

/// Спецификация тулза `move_file`.
pub fn move_file_spec() -> ToolSpec {
    ToolSpec {
        name: "move_file".to_string(),
        description: "Переместить или переименовать файл внутри рабочей копии.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "src": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Исходный путь относительно корня рабочей копии."
                },
                "dst": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Целевой путь относительно корня рабочей копии."
                }
            },
            "required": ["src", "dst"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: false,
    }
}

/// Спецификация тулза `glob_files`.
pub fn glob_files_spec() -> ToolSpec {
    ToolSpec {
        name: "glob_files".to_string(),
        description: "Найти файлы по glob-шаблону с учётом `.gitignore` и пропуском `.git`."
            .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Glob-шаблон поиска (например, `**/*.py`)."
                },
                "path": {
                    "type": "string",
                    "default": ".",
                    "description": "Каталог поиска относительно корня рабочей копии."
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "default": 200,
                    "description": "Максимум найденных путей."
                }
            },
            "required": ["pattern"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: true,
    }
}

/// Спецификация тулза `grep_search`.
pub fn grep_search_spec() -> ToolSpec {
    ToolSpec {
        name: "grep_search".to_string(),
        description: "Найти совпадения по регулярному выражению в текстовых файлах рабочей копии \
                      с учётом `.gitignore` и защитой от ReDoS."
            .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Регулярное выражение для поиска."
                },
                "path": {
                    "type": "string",
                    "default": ".",
                    "description": "Каталог или файл поиска относительно корня рабочей копии."
                },
                "glob": {
                    "type": "string",
                    "description": "Опциональный glob-фильтр имён файлов (например, `*.py`)."
                },
                "case_insensitive": {
                    "type": "boolean",
                    "default": false,
                    "description": "Искать без учёта регистра."
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "default": 100,
                    "description": "Максимум совпадений в ответе."
                }
            },
            "required": ["pattern"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: true,
    }
}

/// Спецификация тулза `fs_read` (v1-совместимый псевдоним).
pub fn fs_read_spec() -> ToolSpec {
    ToolSpec {
        name: "fs_read".to_string(),
        description: "Прочитать файл рабочей копии песочницы.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Путь к файлу относительно корня рабочей копии."
                }
            },
            "required": ["path"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: true,
    }
}

/// Спецификация тулза `fs_list` (v1-совместимый псевдоним).
pub fn fs_list_spec() -> ToolSpec {
    ToolSpec {
        name: "fs_list".to_string(),
        description: "Перечислить содержимое каталога рабочей копии песочницы.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Каталог относительно корня рабочей копии.",
                    "default": "."
                }
            },
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: true,
    }
}

/// Спецификация тулза `fs_search` (v1-совместимый псевдоним).
pub fn fs_search_spec() -> ToolSpec {
    ToolSpec {
        name: "fs_search".to_string(),
        description: "Найти в текстовых файлах рабочей копии песочницы совпадения с регулярным \
                      выражением."
            .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Регулярное выражение для поиска."
                },
                "path": {
                    "type": "string",
                    "description": "Каталог для поиска относительно корня рабочей копии.",
                    "default": "."
                },
                "max_results": {
                    "type": "integer",
                    "description": "Максимум совпадений в ответе.",
                    "default": 100
                }
            },
            "required": ["pattern"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: true,
    }
}

/// Спецификация тулза `fs_write` (v1-совместимый псевдоним).
pub fn fs_write_spec() -> ToolSpec {
    ToolSpec {
        name: "fs_write".to_string(),
        description: "Создать или перезаписать файл рабочей копии песочницы.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Путь к файлу относительно корня рабочей копии."
                },
                "content": {
                    "type": "string",
                    "description": "Содержимое файла."
                }
            },
            "required": ["path", "content"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: false,
    }
}

/// Спецификация тулза `shell_exec`.
pub fn shell_exec_spec() -> ToolSpec {
    ToolSpec {
        name: SHELL_EXEC_TOOL_NAME.to_string(),
        description: "Выполнить команду в изолированном контейнере песочницы с раздельными \
                      `stdout`/`stderr`, потоковым выводом и таймаутом 1..600 секунд."
            .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Команда для выполнения в контейнере песочницы."
                },
                "cwd": {
                    "type": "string",
                    "description": "Рабочий каталог относительно корня рабочей копии."
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 600,
                    "description": "Предел времени команды (1..600с); по умолчанию BERRY_SANDBOX_EXEC_TIMEOUT_SECONDS."
                }
            },
            "required": ["command"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: false,
    }
}

/// Спецификация тулза `git_status`.
pub fn git_status_spec() -> ToolSpec {
    ToolSpec {
        name: "git_status".to_string(),
        description: "Показать состояние рабочей копии: изменённые и новые файлы.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {},
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: true,
    }
}

/// Спецификация тулза `git_diff`.
pub fn git_diff_spec() -> ToolSpec {
    ToolSpec {
        name: "git_diff".to_string(),
        description: "Показать изменения рабочей копии.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Ограничить diff указанным путём."
                },
                "cached": {
                    "type": "boolean",
                    "description": "Показать staged-изменения вместо рабочих.",
                    "default": false
                }
            },
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: true,
    }
}

/// Спецификация тулза `git_log`.
pub fn git_log_spec() -> ToolSpec {
    ToolSpec {
        name: "git_log".to_string(),
        description: "Показать последние коммиты ветки песочницы.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Сколько коммитов показать.",
                    "default": 20
                }
            },
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: true,
    }
}

/// Спецификация тулза `git_commit`.
pub fn git_commit_spec() -> ToolSpec {
    ToolSpec {
        name: "git_commit".to_string(),
        description: "Зафиксировать изменения ветки песочницы коммитом: выборочно по `paths` \
                      или все изменения рабочей копии, если `paths` не указан."
            .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Текст коммита."
                },
                "paths": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "Список путей для выборочного коммита (опционально)."
                }
            },
            "required": ["message"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: false,
    }
}

/// Спецификация тулза `git_push`.
pub fn git_push_spec() -> ToolSpec {
    ToolSpec {
        name: "git_push".to_string(),
        description: "Опубликовать ветку агента (`berry/*`) в удалённый репозиторий.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {},
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::ApprovalRequired,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: false,
    }
}

/// Спецификация тулза `git_open_pr`.
pub fn git_open_pr_spec() -> ToolSpec {
    ToolSpec {
        name: "git_open_pr".to_string(),
        description: "Опубликовать ветку агента и открыть или обновить pull request.".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Заголовок pull request."
                },
                "body": {
                    "type": "string",
                    "description": "Описание pull request."
                },
                "base": {
                    "type": "string",
                    "description": "Ветка-приёмник; по умолчанию ветка из настроек репозитория проекта."
                },
                "draft": {
                    "type": "boolean",
                    "default": false,
                    "description": "Открыть pull request в статусе черновика."
                }
            },
            "required": ["title"],
            "additionalProperties": false
        }),
        kind: ToolKind::Builtin,
        default_mode: ToolMode::ApprovalRequired,
        approval_mandatory: false,
        requires_sandbox: true,
        read_only: false,
    }
}

/// Спецификация тулза `subagent_spawn`.
pub fn subagent_spawn_spec() -> ToolSpec {
    ToolSpec {
        name: SUBAGENT_TOOL_NAME.to_string(),
        description: "Породить саб-агента: отдельный диалог с урезанным набором тулзов, который \
                      решает задачу и возвращает ответ. Вложенное порождение запрещено."
            .to_string(),
        parameters: json!({
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Задание саб-агента: что именно ему нужно сделать."
                },
                "allowed_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Тулзы, доступные саб-агенту. Если список не задан, доступны тулзы родителя без порождения саб-агентов."
                }
            },
            "required": ["task"],
            "additionalProperties": false
        }),
        kind: ToolKind::Subagent,
        default_mode: ToolMode::Allowed,
        approval_mandatory: false,
        requires_sandbox: false,
        read_only: false,
    }
}

/// Возвращает полный список всех 20 встроенных спецификаций базового каталога `berry-tools`.
pub fn core_builtin_specs() -> Vec<ToolSpec> {
    vec![
        read_file_spec(),
        edit_file_spec(),
        apply_patch_spec(),
        write_file_spec(),
        delete_file_spec(),
        move_file_spec(),
        glob_files_spec(),
        grep_search_spec(),
        fs_read_spec(),
        fs_list_spec(),
        fs_search_spec(),
        fs_write_spec(),
        shell_exec_spec(),
        git_status_spec(),
        git_diff_spec(),
        git_log_spec(),
        git_commit_spec(),
        git_push_spec(),
        git_open_pr_spec(),
        subagent_spawn_spec(),
    ]
}

/// Ищет встроенную спецификацию по имени тулза.
pub fn find_core_spec(name: &str) -> Option<ToolSpec> {
    core_builtin_specs().into_iter().find(|s| s.name == name)
}

#[cfg(test)]
mod tests {
    use std::collections::HashSet;

    use super::*;

    #[test]
    fn catalog_contains_exact_20_core_tools_with_valid_schemas_and_defaults() {
        let specs = core_builtin_specs();
        assert_eq!(specs.len(), 20);

        let names: HashSet<&str> = specs.iter().map(|s| s.name.as_str()).collect();
        assert_eq!(names.len(), 20);

        let expected = [
            "read_file",
            "edit_file",
            "apply_patch",
            "write_file",
            "delete_file",
            "move_file",
            "glob_files",
            "grep_search",
            "fs_read",
            "fs_list",
            "fs_search",
            "fs_write",
            "shell_exec",
            "git_status",
            "git_diff",
            "git_log",
            "git_commit",
            "git_push",
            "git_open_pr",
            "subagent_spawn",
        ];
        for name in expected {
            assert!(names.contains(name), "missing tool {name}");
        }

        for spec in &specs {
            // Все схемы валидны для JSON Schema Draft 2020-12 и имеют additionalProperties: false.
            assert_eq!(
                spec.parameters.get("additionalProperties"),
                Some(&json!(false)),
                "tool {} must forbid additionalProperties",
                spec.name
            );
            assert!(
                jsonschema::draft202012::new(&spec.parameters).is_ok(),
                "invalid schema for tool {}",
                spec.name
            );

            // Проверка default_mode: approval_required только у git_push и git_open_pr.
            if matches!(spec.name.as_str(), "git_push" | "git_open_pr") {
                assert_eq!(spec.default_mode, ToolMode::ApprovalRequired);
            } else {
                assert_eq!(spec.default_mode, ToolMode::Allowed);
            }

            if spec.name == "subagent_spawn" {
                assert_eq!(spec.kind, ToolKind::Subagent);
                assert!(!spec.requires_sandbox);
            } else {
                assert_eq!(spec.kind, ToolKind::Builtin);
                assert!(spec.requires_sandbox);
            }
        }

        assert_eq!(
            tool_category("read_file", ToolKind::Builtin),
            ToolCategory::Coding
        );
        assert_eq!(
            tool_category("fs_read", ToolKind::Builtin),
            ToolCategory::Filesystem
        );
        assert_eq!(
            tool_category("shell_exec", ToolKind::Builtin),
            ToolCategory::Shell
        );
        assert_eq!(
            tool_category("git_push", ToolKind::Builtin),
            ToolCategory::Git
        );
        assert_eq!(
            tool_category("subagent_spawn", ToolKind::Subagent),
            ToolCategory::Subagent
        );
        assert_eq!(
            tool_category("mcp__srv__tool", ToolKind::Mcp),
            ToolCategory::Mcp
        );
    }
}
