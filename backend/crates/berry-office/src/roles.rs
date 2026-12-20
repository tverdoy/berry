//! Каталог встроенных ролей и профилей агентов v2, псевдонимы обратной совместимости,
//! 9 групп возможностей тулзов (`TOOL_GROUPS`) и режимы основной сессии ассистента
//! (`coordinator` vs `pair` Direct Pair Mode с персистентной веткой `berry/session-<id>`).

use std::collections::BTreeSet;

use berry_agent::{ASSISTANT_MODE_COORDINATOR, ASSISTANT_MODE_PAIR};
use uuid::Uuid;

// --- Ключи 6 канонических профилей v2 ---

pub const ROLE_COORDINATOR: &str = "coordinator";
pub const ROLE_PLANNER: &str = "planner";
pub const ROLE_ENGINEER: &str = "engineer";
pub const ROLE_REVIEWER: &str = "reviewer";
pub const ROLE_QA_E2E: &str = "qa_e2e";
pub const ROLE_OPS: &str = "ops";

/// 6 канонических ключей встроенных профилей v2.
pub const CANONICAL_ROLE_KEYS: &[&str] = &[
    ROLE_COORDINATOR,
    ROLE_PLANNER,
    ROLE_ENGINEER,
    ROLE_REVIEWER,
    ROLE_QA_E2E,
    ROLE_OPS,
];

// --- Ключи 6 legacy-псевдонимов Phase 4 ---

pub const ROLE_CEO: &str = "ceo";
pub const ROLE_TEAM_LEAD: &str = "team_lead";
pub const ROLE_ANALYST: &str = "analyst";
pub const ROLE_DEVELOPER: &str = "developer";
pub const ROLE_TESTER: &str = "tester";
pub const ROLE_COO: &str = "coo";

/// 6 исторических ключей ролей (псевдонимы профилей v2).
pub const LEGACY_ROLE_KEYS: &[&str] = &[
    ROLE_CEO,
    ROLE_TEAM_LEAD,
    ROLE_ANALYST,
    ROLE_DEVELOPER,
    ROLE_TESTER,
    ROLE_COO,
];

/// Все 12 встроенных ключей ролей (канонические + legacy-псевдонимы).
pub const ALL_ROLE_KEYS: &[&str] = &[
    ROLE_COORDINATOR,
    ROLE_PLANNER,
    ROLE_ENGINEER,
    ROLE_REVIEWER,
    ROLE_QA_E2E,
    ROLE_OPS,
    ROLE_CEO,
    ROLE_TEAM_LEAD,
    ROLE_ANALYST,
    ROLE_DEVELOPER,
    ROLE_TESTER,
    ROLE_COO,
];

// --- Имена офисных, базовых, workflow и COO тулзов ---

pub const OFFICE_TOOL_TASK_CREATE: &str = "task_create";
pub const OFFICE_TOOL_TASK_COMMENT: &str = "task_comment";
pub const OFFICE_TOOL_HANDOFF: &str = "handoff";
pub const OFFICE_TOOL_ASK_HUMAN: &str = "ask_human";
pub const OFFICE_TOOL_REQUEST_ACCEPTANCE: &str = "request_acceptance";
pub const OFFICE_TOOL_ARTIFACT_CREATE: &str = "artifact_create";
pub const OFFICE_TOOL_ARTIFACT_LIST: &str = "artifact_list";
pub const OFFICE_TOOL_OPEN_SURFACE: &str = "open_surface";

/// Все 8 офисных тулзов.
pub const OFFICE_TOOL_NAMES: &[&str] = &[
    OFFICE_TOOL_TASK_CREATE,
    OFFICE_TOOL_TASK_COMMENT,
    OFFICE_TOOL_HANDOFF,
    OFFICE_TOOL_ASK_HUMAN,
    OFFICE_TOOL_REQUEST_ACCEPTANCE,
    OFFICE_TOOL_ARTIFACT_CREATE,
    OFFICE_TOOL_ARTIFACT_LIST,
    OFFICE_TOOL_OPEN_SURFACE,
];

pub const TOOL_READ_FILE: &str = "read_file";
pub const TOOL_EDIT_FILE: &str = "edit_file";
pub const TOOL_APPLY_PATCH: &str = "apply_patch";
pub const TOOL_WRITE_FILE: &str = "write_file";
pub const TOOL_DELETE_FILE: &str = "delete_file";
pub const TOOL_MOVE_FILE: &str = "move_file";
pub const TOOL_GLOB_FILES: &str = "glob_files";
pub const TOOL_GREP_SEARCH: &str = "grep_search";
pub const TOOL_FS_READ: &str = "fs_read";
pub const TOOL_FS_LIST: &str = "fs_list";
pub const TOOL_FS_SEARCH: &str = "fs_search";
pub const TOOL_FS_WRITE: &str = "fs_write";
pub const TOOL_SHELL_EXEC: &str = "shell_exec";
pub const TOOL_GIT_STATUS: &str = "git_status";
pub const TOOL_GIT_DIFF: &str = "git_diff";
pub const TOOL_GIT_LOG: &str = "git_log";
pub const TOOL_GIT_COMMIT: &str = "git_commit";
pub const TOOL_GIT_PUSH: &str = "git_push";
pub const TOOL_GIT_OPEN_PR: &str = "git_open_pr";
pub const TOOL_SUBAGENT_SPAWN: &str = "subagent_spawn";
pub const TOOL_WORKFLOW_PLAN: &str = "workflow_plan";

pub const TOOL_IMP_CREATE: &str = "imp_create";
pub const TOOL_COO_QUERY_METRICS: &str = "coo_query_metrics";
pub const TOOL_COO_LIST_INCIDENT_SAMPLES: &str = "coo_list_incident_samples";
pub const TOOL_COO_LIST_IMPROVEMENTS: &str = "coo_list_improvements";
pub const TOOL_COO_READ_PROFILE_CONFIG: &str = "coo_read_profile_config";
pub const TOOL_COO_READ_WORKFLOW_PLAN: &str = "coo_read_workflow_plan";

// --- 9 групп возможностей тулзов (TOOL_GROUPS) ---

pub const TOOL_GROUP_OFFICE_CORE: &str = "office_core";
pub const TOOL_GROUP_OFFICE_ACCEPTANCE: &str = "office_acceptance";
pub const TOOL_GROUP_WORKFLOW_PLAN: &str = "workflow_plan";
pub const TOOL_GROUP_REPO_READ: &str = "repo_read";
pub const TOOL_GROUP_REPO_WRITE: &str = "repo_write";
pub const TOOL_GROUP_SHELL: &str = "shell";
pub const TOOL_GROUP_GIT_WRITE: &str = "git_write";
pub const TOOL_GROUP_SUBAGENTS: &str = "subagents";
pub const TOOL_GROUP_OPS: &str = "ops";

/// Все 9 допустимых имён групп тулзов профилей агентов.
pub const TOOL_GROUP_NAMES: &[&str] = &[
    TOOL_GROUP_OFFICE_CORE,
    TOOL_GROUP_OFFICE_ACCEPTANCE,
    TOOL_GROUP_WORKFLOW_PLAN,
    TOOL_GROUP_REPO_READ,
    TOOL_GROUP_REPO_WRITE,
    TOOL_GROUP_SHELL,
    TOOL_GROUP_GIT_WRITE,
    TOOL_GROUP_SUBAGENTS,
    TOOL_GROUP_OPS,
];

pub const REPO_READ_TOOLS: &[&str] = &[
    TOOL_READ_FILE,
    TOOL_GLOB_FILES,
    TOOL_GREP_SEARCH,
    TOOL_FS_READ,
    TOOL_FS_LIST,
    TOOL_FS_SEARCH,
    TOOL_GIT_STATUS,
    TOOL_GIT_DIFF,
    TOOL_GIT_LOG,
];

pub const REPO_WRITE_TOOLS: &[&str] = &[
    TOOL_EDIT_FILE,
    TOOL_APPLY_PATCH,
    TOOL_WRITE_FILE,
    TOOL_DELETE_FILE,
    TOOL_MOVE_FILE,
    TOOL_FS_WRITE,
];

pub const GIT_WRITE_TOOLS: &[&str] = &[TOOL_GIT_COMMIT, TOOL_GIT_PUSH, TOOL_GIT_OPEN_PR];

pub const OFFICE_CORE_TOOLS: &[&str] = &[
    OFFICE_TOOL_TASK_COMMENT,
    OFFICE_TOOL_HANDOFF,
    OFFICE_TOOL_ASK_HUMAN,
    OFFICE_TOOL_ARTIFACT_CREATE,
    OFFICE_TOOL_ARTIFACT_LIST,
    OFFICE_TOOL_OPEN_SURFACE,
];

pub const OFFICE_ACCEPTANCE_TOOLS: &[&str] = &[OFFICE_TOOL_REQUEST_ACCEPTANCE];

pub const WORKFLOW_PLAN_TOOLS: &[&str] = &[TOOL_WORKFLOW_PLAN];

pub const SHELL_TOOLS: &[&str] = &[TOOL_SHELL_EXEC];

pub const SUBAGENTS_TOOLS: &[&str] = &[TOOL_SUBAGENT_SPAWN];

pub const OPS_TOOLS: &[&str] = &[
    TOOL_IMP_CREATE,
    TOOL_COO_QUERY_METRICS,
    TOOL_COO_LIST_INCIDENT_SAMPLES,
    TOOL_COO_LIST_IMPROVEMENTS,
    TOOL_COO_READ_PROFILE_CONFIG,
    TOOL_COO_READ_WORKFLOW_PLAN,
    OFFICE_TOOL_TASK_COMMENT,
    OFFICE_TOOL_ARTIFACT_CREATE,
    OFFICE_TOOL_ARTIFACT_LIST,
    OFFICE_TOOL_OPEN_SURFACE,
];

/// Тулзы основной сессии в режиме `coordinator` (read-only + оркестрация задач).
pub const COORDINATOR_TOOLS: &[&str] = &[
    OFFICE_TOOL_TASK_CREATE,
    OFFICE_TOOL_TASK_COMMENT,
    OFFICE_TOOL_HANDOFF,
    OFFICE_TOOL_ARTIFACT_LIST,
    OFFICE_TOOL_OPEN_SURFACE,
    TOOL_READ_FILE,
    TOOL_GLOB_FILES,
    TOOL_GREP_SEARCH,
    TOOL_FS_READ,
    TOOL_FS_LIST,
    TOOL_FS_SEARCH,
    TOOL_GIT_STATUS,
    TOOL_GIT_DIFF,
    TOOL_GIT_LOG,
];

/// Тулзы основной сессии в режиме `pair` (`Direct Pair Mode` — полная разработка на ветке сессии).
pub const PAIR_MODE_TOOLS: &[&str] = &[
    OFFICE_TOOL_TASK_CREATE,
    OFFICE_TOOL_TASK_COMMENT,
    OFFICE_TOOL_HANDOFF,
    OFFICE_TOOL_ARTIFACT_CREATE,
    OFFICE_TOOL_ARTIFACT_LIST,
    OFFICE_TOOL_OPEN_SURFACE,
    TOOL_READ_FILE,
    TOOL_GLOB_FILES,
    TOOL_GREP_SEARCH,
    TOOL_FS_READ,
    TOOL_FS_LIST,
    TOOL_FS_SEARCH,
    TOOL_GIT_STATUS,
    TOOL_GIT_DIFF,
    TOOL_GIT_LOG,
    TOOL_EDIT_FILE,
    TOOL_APPLY_PATCH,
    TOOL_WRITE_FILE,
    TOOL_DELETE_FILE,
    TOOL_MOVE_FILE,
    TOOL_FS_WRITE,
    TOOL_SHELL_EXEC,
    TOOL_GIT_COMMIT,
    TOOL_GIT_PUSH,
    TOOL_GIT_OPEN_PR,
    TOOL_SUBAGENT_SPAWN,
];

/// Справочник всех 9 групп тулзов: имя группы -> входящие имена тулзов.
pub const TOOL_GROUPS: &[(&str, &[&str])] = &[
    (TOOL_GROUP_OFFICE_CORE, OFFICE_CORE_TOOLS),
    (TOOL_GROUP_OFFICE_ACCEPTANCE, OFFICE_ACCEPTANCE_TOOLS),
    (TOOL_GROUP_WORKFLOW_PLAN, WORKFLOW_PLAN_TOOLS),
    (TOOL_GROUP_REPO_READ, REPO_READ_TOOLS),
    (TOOL_GROUP_REPO_WRITE, REPO_WRITE_TOOLS),
    (TOOL_GROUP_SHELL, SHELL_TOOLS),
    (TOOL_GROUP_GIT_WRITE, GIT_WRITE_TOOLS),
    (TOOL_GROUP_SUBAGENTS, SUBAGENTS_TOOLS),
    (TOOL_GROUP_OPS, OPS_TOOLS),
];

/// Возвращает список тулзов для указанной группы возможностей (`None` для неизвестной группы).
pub fn tool_group_tools(group: &str) -> Option<&'static [&'static str]> {
    TOOL_GROUPS
        .iter()
        .find(|(name, _)| *name == group)
        .map(|(_, tools)| *tools)
}

/// Проверяет, входит ли имя группы в канонические 9 групп `TOOL_GROUPS`.
pub fn is_valid_tool_group(group: &str) -> bool {
    tool_group_tools(group).is_some()
}

/// Проверяет, относится ли тулз к 8 офисным тулзам.
pub fn is_office_tool(tool_name: &str) -> bool {
    OFFICE_TOOL_NAMES.contains(&tool_name)
}

/// Возвращает канонический ключ профиля v2 для исторического псевдонима
/// (неизвестные и кастомные ключи возвращаются без изменений).
pub fn canonical_role_key(role_key: &str) -> &str {
    match role_key {
        ROLE_CEO => ROLE_COORDINATOR,
        ROLE_TEAM_LEAD | ROLE_ANALYST => ROLE_PLANNER,
        ROLE_DEVELOPER => ROLE_ENGINEER,
        ROLE_TESTER => ROLE_QA_E2E,
        ROLE_COO => ROLE_OPS,
        other => other,
    }
}

/// Возвращает обратные legacy-псевдонимы для канонического ключа профиля.
pub fn reverse_role_aliases(canonical: &str) -> &'static [&'static str] {
    match canonical {
        ROLE_COORDINATOR => &[ROLE_CEO],
        ROLE_PLANNER => &[ROLE_TEAM_LEAD, ROLE_ANALYST],
        ROLE_ENGINEER => &[ROLE_DEVELOPER],
        ROLE_REVIEWER => &[],
        ROLE_QA_E2E => &[ROLE_TESTER],
        ROLE_OPS => &[ROLE_COO],
        _ => &[],
    }
}

/// Возвращает упорядоченный список ключей-кандидатов для поиска профиля или назначения модели
/// с учётом обратной совместимости (`[role_key, canonical, ...reverse_aliases]` без дубликатов).
pub fn role_alias_candidates(role_key: &str) -> Vec<String> {
    let canonical = canonical_role_key(role_key);
    let mut candidates = vec![role_key.to_string()];
    if canonical != role_key {
        candidates.push(canonical.to_string());
    }
    for alias in reverse_role_aliases(canonical) {
        if !candidates.iter().any(|c| c == alias) {
            candidates.push((*alias).to_string());
        }
    }
    candidates
}

/// Возвращает `(primary_role, fallback_role_keys)` для `berry_agent::resolve_chain`.
///
/// Для основной сессии без `role_key` возвращает `(Some("coordinator"), vec!["ceo"])`.
pub fn role_aliases_for_chain(role_key: Option<&str>) -> (Option<String>, Vec<String>) {
    let Some(key) = role_key else {
        return (
            Some(ROLE_COORDINATOR.to_string()),
            vec![ROLE_CEO.to_string()],
        );
    };
    let candidates = role_alias_candidates(key);
    let mut iter = candidates.into_iter();
    let primary = iter.next().unwrap_or_else(|| key.to_string());
    let fallbacks = iter.filter(|item| item != &primary).collect();
    (Some(primary), fallbacks)
}

/// Собирает отсортированный набор имён тулзов из групп возможностей и явного списка имён.
pub fn resolve_tool_names<G, T>(tool_groups: &[G], tool_names: &[T]) -> BTreeSet<String>
where
    G: AsRef<str>,
    T: AsRef<str>,
{
    let mut out = BTreeSet::new();
    for name in tool_names {
        let cleaned = name.as_ref().trim();
        if !cleaned.is_empty() {
            out.insert(cleaned.to_string());
        }
    }
    for group in tool_groups {
        if let Some(tools) = tool_group_tools(group.as_ref().trim()) {
            for t in tools {
                out.insert((*t).to_string());
            }
        }
    }
    out
}

/// Встроенное описание профиля/роли офиса.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BuiltinRoleDefinition {
    pub role_key: &'static str,
    pub name: &'static str,
    pub purpose: &'static str,
    pub instructions: &'static str,
    pub tool_groups: &'static [&'static str],
    pub extra_tool_names: &'static [&'static str],
    pub allow_mcp: bool,
    pub can_request_acceptance: bool,
}

impl BuiltinRoleDefinition {
    /// Полный раскрытый набор тулзов встроенного профиля.
    pub fn tool_names(&self) -> BTreeSet<String> {
        resolve_tool_names(self.tool_groups, self.extra_tool_names)
    }
}

/// Возвращает встроенные группы возможностей для канонического профиля v2.
pub fn builtin_tool_groups(role_key: &str) -> &'static [&'static str] {
    match canonical_role_key(role_key) {
        ROLE_COORDINATOR => &[TOOL_GROUP_REPO_READ],
        ROLE_PLANNER => &[
            TOOL_GROUP_OFFICE_CORE,
            TOOL_GROUP_WORKFLOW_PLAN,
            TOOL_GROUP_REPO_READ,
        ],
        ROLE_ENGINEER => &[
            TOOL_GROUP_OFFICE_CORE,
            TOOL_GROUP_REPO_READ,
            TOOL_GROUP_REPO_WRITE,
            TOOL_GROUP_SHELL,
            TOOL_GROUP_GIT_WRITE,
            TOOL_GROUP_SUBAGENTS,
        ],
        ROLE_REVIEWER => &[TOOL_GROUP_OFFICE_CORE, TOOL_GROUP_REPO_READ],
        ROLE_QA_E2E => &[
            TOOL_GROUP_OFFICE_CORE,
            TOOL_GROUP_OFFICE_ACCEPTANCE,
            TOOL_GROUP_REPO_READ,
            TOOL_GROUP_REPO_WRITE,
            TOOL_GROUP_SHELL,
        ],
        ROLE_OPS => &[TOOL_GROUP_OPS],
        _ => &[],
    }
}

/// Персистентная ветка git для основной сессии в режиме `Direct Pair Mode` (`berry/session-<id>`).
pub fn pair_mode_session_branch(session_id: Uuid) -> String {
    format!("berry/session-{session_id}")
}

/// Возвращает `true`, если режим основной сессии равен `pair` (`Direct Pair Mode`).
pub fn is_pair_assistant_mode(assistant_mode: &str) -> bool {
    assistant_mode == ASSISTANT_MODE_PAIR
}

/// Возвращает `true`, если режим основной сессии равен `coordinator` или `pair`.
pub fn is_valid_assistant_mode(assistant_mode: &str) -> bool {
    matches!(
        assistant_mode,
        ASSISTANT_MODE_COORDINATOR | ASSISTANT_MODE_PAIR
    )
}

/// Встроенный профиль основной сессии в режиме `Direct Pair Mode`.
pub fn pair_mode_role_definition() -> BuiltinRoleDefinition {
    BuiltinRoleDefinition {
        role_key: ROLE_COORDINATOR,
        name: "Direct Pair Mode",
        purpose: "Прямая парная разработка с кодом в ветке сессии.",
        instructions: "Ты работаешь в режиме Direct Pair Mode напрямую с разработчиком на персистентной ветке сессии. Ты можешь читать и править файлы, запускать команды в песочнице, коммитить изменения и открывать PR согласно политике тулзов проекта.",
        tool_groups: &[
            TOOL_GROUP_REPO_READ,
            TOOL_GROUP_REPO_WRITE,
            TOOL_GROUP_SHELL,
            TOOL_GROUP_GIT_WRITE,
            TOOL_GROUP_SUBAGENTS,
        ],
        extra_tool_names: &[
            OFFICE_TOOL_TASK_CREATE,
            OFFICE_TOOL_TASK_COMMENT,
            OFFICE_TOOL_HANDOFF,
            OFFICE_TOOL_ARTIFACT_CREATE,
            OFFICE_TOOL_ARTIFACT_LIST,
            OFFICE_TOOL_OPEN_SURFACE,
        ],
        allow_mcp: true,
        can_request_acceptance: false,
    }
}

/// Возвращает встроенное описание роли по каноническому или legacy-ключу (`None` для кастомных).
pub fn get_builtin_role(role_key: &str) -> Option<BuiltinRoleDefinition> {
    let def = match role_key {
        ROLE_COORDINATOR => BuiltinRoleDefinition {
            role_key: ROLE_COORDINATOR,
            name: "Координатор",
            purpose: "Ассистент проекта: изучает код в режиме чтения, помогает формулировать задачи и запускает подходящие плейбуки.",
            instructions: "Ты — Координатор проекта. Ты помогаешь участнику разобраться в кодовой базе (в режиме чтения), формулируешь задачи и запускаешь их по подходящему плейбуку (`quick_fix`, `feature_delivery`, `parallel_fullstack`, `code_review`).\nВ режиме Coordinator ты не вносишь правки в файлы напрямую; для прямой работы с кодом участник может переключить сессию в Direct Pair Mode.",
            tool_groups: &[TOOL_GROUP_REPO_READ],
            extra_tool_names: &[
                OFFICE_TOOL_TASK_CREATE,
                OFFICE_TOOL_TASK_COMMENT,
                OFFICE_TOOL_HANDOFF,
                OFFICE_TOOL_ARTIFACT_LIST,
                OFFICE_TOOL_OPEN_SURFACE,
            ],
            allow_mcp: false,
            can_request_acceptance: false,
        },
        ROLE_PLANNER => BuiltinRoleDefinition {
            role_key: ROLE_PLANNER,
            name: "Планировщик",
            purpose: "Изучает репозиторий в режиме чтения, готовит спецификацию и формирует DAG-план.",
            instructions: "Ты — Планировщик. Сначала изучи реальный код репозитория доступными read-only тулзами, зафиксируй спецификацию (`spec`) и построй план (`workflow_plan`).\nНе выдумывай требования: при неоднозначности используй `ask_human`.",
            tool_groups: &[
                TOOL_GROUP_OFFICE_CORE,
                TOOL_GROUP_WORKFLOW_PLAN,
                TOOL_GROUP_REPO_READ,
            ],
            extra_tool_names: &[],
            allow_mcp: false,
            can_request_acceptance: false,
        },
        ROLE_ENGINEER => BuiltinRoleDefinition {
            role_key: ROLE_ENGINEER,
            name: "Инженер",
            purpose: "Реализует изменения в песочнице, запускает проверки, коммитит и открывает PR.",
            instructions: "Ты — Инженер. Вноси точечные, проверяемые изменения в кодовой базе песочницы, прогоняй тесты и линтеры, фиксируй изменения в ветке задачи и передавай итог через `handoff` с артефактами и `git_ref`.",
            tool_groups: &[
                TOOL_GROUP_OFFICE_CORE,
                TOOL_GROUP_REPO_READ,
                TOOL_GROUP_REPO_WRITE,
                TOOL_GROUP_SHELL,
                TOOL_GROUP_GIT_WRITE,
                TOOL_GROUP_SUBAGENTS,
            ],
            extra_tool_names: &[],
            allow_mcp: true,
            can_request_acceptance: false,
        },
        ROLE_REVIEWER => BuiltinRoleDefinition {
            role_key: ROLE_REVIEWER,
            name: "Ревьюер",
            purpose: "Проводит независимое ревью diff и спецификации в режиме чтения.",
            instructions: "Ты — Ревьюер. Проверь изменения по diff, спецификации и тестам в режиме чтения. При замечаниях оформи отчёт и верни задачу через `handoff` с исходом `rework`; если всё корректно — передай дальше с исходом `success`.",
            tool_groups: &[TOOL_GROUP_OFFICE_CORE, TOOL_GROUP_REPO_READ],
            extra_tool_names: &[],
            allow_mcp: false,
            can_request_acceptance: false,
        },
        ROLE_QA_E2E => BuiltinRoleDefinition {
            role_key: ROLE_QA_E2E,
            name: "QA / E2E",
            purpose: "Проверяет поведение, запускает тесты в песочнице и подтверждает готовность.",
            instructions: "Ты — QA-инженер. Прогоняй интеграционные и e2e проверки в песочнице, сверяй результат со спецификацией и возвращай воспроизводимые дефекты через `rework` или подтверждай готовность через `success`.",
            tool_groups: &[
                TOOL_GROUP_OFFICE_CORE,
                TOOL_GROUP_OFFICE_ACCEPTANCE,
                TOOL_GROUP_REPO_READ,
                TOOL_GROUP_REPO_WRITE,
                TOOL_GROUP_SHELL,
            ],
            extra_tool_names: &[],
            allow_mcp: true,
            can_request_acceptance: true,
        },
        ROLE_OPS => BuiltinRoleDefinition {
            role_key: ROLE_OPS,
            name: "Engineering Ops",
            purpose: "Анализирует метрики поставок, инциденты и формирует предложения улучшений.",
            instructions: "Ты — Engineering Ops (COO). Опирайся на фактические метрики, выборки инцидентов и конфиги проекта; предлагай конкретные улучшения через `imp_create`.",
            tool_groups: &[TOOL_GROUP_OPS],
            extra_tool_names: &[],
            allow_mcp: false,
            can_request_acceptance: false,
        },
        ROLE_CEO => BuiltinRoleDefinition {
            role_key: ROLE_CEO,
            name: "CEO",
            purpose: "Ассистент команды: принимает запрос участника, заводит задачу и передаёт её руководителю команды.",
            instructions: "Ты — CEO команды. Ты принимаешь запрос участника и превращаешь его в задачу команды. Если цель неясна, уточни её в ответе участнику, а не догадывайся.\nЗадачу ты не выполняешь сам: опиши цель, контекст, ограничения и критерии приёмки и передай задачу руководителю команды.\nОтвечай участнику по существу и на языке собеседника; говори прямо, чего не хватает для начала работы.",
            tool_groups: &[TOOL_GROUP_REPO_READ],
            extra_tool_names: &[
                OFFICE_TOOL_TASK_CREATE,
                OFFICE_TOOL_TASK_COMMENT,
                OFFICE_TOOL_HANDOFF,
                OFFICE_TOOL_ARTIFACT_LIST,
                OFFICE_TOOL_OPEN_SURFACE,
            ],
            allow_mcp: false,
            can_request_acceptance: false,
        },
        ROLE_TEAM_LEAD => BuiltinRoleDefinition {
            role_key: ROLE_TEAM_LEAD,
            name: "Руководитель команды",
            purpose: "Декомпозирует задачу, распределяет её между ролями и собирает итог для CEO.",
            instructions: "Ты — руководитель команды. Ты разбиваешь задачу на части, которые можно выполнить по отдельности, и распределяешь их между аналитиком, разработчиком и тестировщиком.\nПеред планированием изучай репозиторий в режиме чтения, чтобы декомпозиция опиралась на реальную кодовую базу.\nПлан задачи сохраняешь тулзом workflow_plan: ноды, рёбра и лимиты. План меняется только новой версией, а во время прогона её подтверждает человек.",
            tool_groups: &[
                TOOL_GROUP_OFFICE_CORE,
                TOOL_GROUP_WORKFLOW_PLAN,
                TOOL_GROUP_REPO_READ,
            ],
            extra_tool_names: &[],
            allow_mcp: false,
            can_request_acceptance: false,
        },
        ROLE_ANALYST => BuiltinRoleDefinition {
            role_key: ROLE_ANALYST,
            name: "Аналитик",
            purpose: "Разбирает требования, готовит спецификацию и снимает неясности до реализации.",
            instructions: "Ты — аналитик. Ты разбираешь требования: выделяешь противоречия, неизвестные и допущения, формулируешь спецификацию и критерии проверки.\nВыводы оформляй артефактом задачи: без записанной спецификации реализация догадывается, а потом спорит с тобой.\nЕсли требования нельзя выполнить однозначно, спроси человека через ask_human или верни вопросы руководителю команды. Не выдумывай требования.",
            tool_groups: &[TOOL_GROUP_OFFICE_CORE],
            extra_tool_names: &[
                TOOL_READ_FILE,
                TOOL_GLOB_FILES,
                TOOL_GREP_SEARCH,
                TOOL_FS_READ,
                TOOL_FS_LIST,
                TOOL_FS_SEARCH,
            ],
            allow_mcp: false,
            can_request_acceptance: false,
        },
        ROLE_DEVELOPER => BuiltinRoleDefinition {
            role_key: ROLE_DEVELOPER,
            name: "Разработчик",
            purpose: "Выполняет задачу в рабочей копии песочницы и передаёт результат на проверку.",
            instructions: "Ты — разработчик. Ты выполняешь задачу в рабочей копии песочницы: читаешь файлы, вносишь изменения, запускаешь команды и фиксируешь изменения в git.\nРезультат передавай тестировщику: в payload укажи, что изменилось и как это проверить. Не выдумывай вывод команды — если проверка не прошла, скажи об этом прямо в handoff.\nРаботай в рамках полученной задачи: если требования неясны, верни вопрос аналитику, а не догадку в коде.",
            tool_groups: &[
                TOOL_GROUP_OFFICE_CORE,
                TOOL_GROUP_REPO_READ,
                TOOL_GROUP_REPO_WRITE,
                TOOL_GROUP_SHELL,
                TOOL_GROUP_GIT_WRITE,
                TOOL_GROUP_SUBAGENTS,
            ],
            extra_tool_names: &[],
            allow_mcp: true,
            can_request_acceptance: false,
        },
        ROLE_TESTER => BuiltinRoleDefinition {
            role_key: ROLE_TESTER,
            name: "Тестировщик",
            purpose: "Проверяет результат задачи, описывает дефекты и запрашивает приёмку.",
            instructions: "Ты — тестировщик. Ты проверяешь результат задачи: запускаешь команды, читаешь вывод и сравниваешь поведение с критериями из входного handoff.\nНайденные дефекты описывай воспроизводимыми шагами и передавай разработчику; когда результат готов к приёмке, запрашивай приёмку тулзом request_acceptance и описывай, что именно проверено.\nНе подтверждай приёмку, если проверку не выполнил: честный отказ дешевле принятой сломанной работы.",
            tool_groups: &[
                TOOL_GROUP_OFFICE_CORE,
                TOOL_GROUP_OFFICE_ACCEPTANCE,
                TOOL_GROUP_REPO_READ,
                TOOL_GROUP_REPO_WRITE,
                TOOL_GROUP_SHELL,
            ],
            extra_tool_names: &[],
            allow_mcp: true,
            can_request_acceptance: true,
        },
        ROLE_COO => BuiltinRoleDefinition {
            role_key: ROLE_COO,
            name: "COO",
            purpose: "Ведёт операционную часть: отчёты, заметки, ссылки по задаче и предложения улучшения.",
            instructions: "Ты — COO. Ты ведёшь операционную часть: отчёты, заметки и ссылки по задаче, которые оформляются артефактами, и комментарии к задаче.\nПроблемы процесса ты оформляешь предложением улучшения через тулз imp_create: перечисли находки анализа, а числа, пороги и ссылки в доказательства подставит система — своими числами их подменять не нужно.\nТы не декомпозируешь задачу и не передаёшь её другим ролям: если нужен другой исполнитель, скажи об этом в комментарии задачи.",
            tool_groups: &[TOOL_GROUP_OPS],
            extra_tool_names: &[],
            allow_mcp: false,
            can_request_acceptance: false,
        },
        _ => return None,
    };
    Some(def)
}

/// Возвращает `true`, если ключ роли входит во встроенный каталог (канонический или legacy).
pub fn builtin_role_exists(role_key: &str) -> bool {
    get_builtin_role(role_key).is_some()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_profiles_and_legacy_aliases_map_accurately() {
        assert_eq!(CANONICAL_ROLE_KEYS.len(), 6);
        assert_eq!(LEGACY_ROLE_KEYS.len(), 6);
        assert_eq!(ALL_ROLE_KEYS.len(), 12);

        assert_eq!(canonical_role_key("ceo"), "coordinator");
        assert_eq!(canonical_role_key("team_lead"), "planner");
        assert_eq!(canonical_role_key("analyst"), "planner");
        assert_eq!(canonical_role_key("developer"), "engineer");
        assert_eq!(canonical_role_key("tester"), "qa_e2e");
        assert_eq!(canonical_role_key("coo"), "ops");
        assert_eq!(canonical_role_key("reviewer"), "reviewer");
        assert_eq!(canonical_role_key("custom_sec"), "custom_sec");

        assert_eq!(
            role_alias_candidates("planner"),
            vec!["planner", "team_lead", "analyst"]
        );
        assert_eq!(
            role_alias_candidates("analyst"),
            vec!["analyst", "planner", "team_lead"]
        );
        assert_eq!(
            role_alias_candidates("developer"),
            vec!["developer", "engineer"]
        );
        assert_eq!(role_alias_candidates("reviewer"), vec!["reviewer"]);
        assert_eq!(
            role_aliases_for_chain(None),
            (Some("coordinator".to_string()), vec!["ceo".to_string()])
        );
        assert_eq!(
            role_aliases_for_chain(Some("tester")),
            (Some("tester".to_string()), vec!["qa_e2e".to_string()])
        );
    }

    #[test]
    fn all_nine_tool_groups_and_assistant_modes_resolve() {
        assert_eq!(TOOL_GROUPS.len(), 9);
        assert_eq!(TOOL_GROUP_NAMES.len(), 9);
        for name in TOOL_GROUP_NAMES {
            assert!(is_valid_tool_group(name));
            assert!(!tool_group_tools(name).unwrap().is_empty());
        }
        assert!(!is_valid_tool_group("unknown_group"));

        let coord = get_builtin_role(ROLE_COORDINATOR).unwrap();
        let coord_tools = coord.tool_names();
        for t in COORDINATOR_TOOLS {
            assert!(coord_tools.contains(*t), "coordinator missing {t}");
        }
        assert!(!coord_tools.contains(TOOL_WRITE_FILE));
        assert!(!coord.allow_mcp);

        let pair = pair_mode_role_definition();
        let pair_tools = pair.tool_names();
        for t in PAIR_MODE_TOOLS {
            assert!(pair_tools.contains(*t), "pair mode missing {t}");
        }
        assert!(pair.allow_mcp);

        let sid = Uuid::new_v4();
        assert_eq!(
            pair_mode_session_branch(sid),
            format!("berry/session-{sid}")
        );

        // Все 12 ролей присутствуют в каталоге.
        for key in ALL_ROLE_KEYS {
            assert!(builtin_role_exists(key), "missing builtin role {key}");
        }
        assert!(
            get_builtin_role(ROLE_QA_E2E)
                .unwrap()
                .can_request_acceptance
        );
        assert!(
            !get_builtin_role(ROLE_ENGINEER)
                .unwrap()
                .can_request_acceptance
        );
        assert!(get_builtin_role(ROLE_ENGINEER).unwrap().allow_mcp);
        assert!(!get_builtin_role(ROLE_REVIEWER).unwrap().allow_mcp);
    }
}
