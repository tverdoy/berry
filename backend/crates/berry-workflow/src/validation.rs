//! Детерминированный статический валидатор DAG-планов и проверка совместимости `plan_change`.
//!
//! Проверяет все структурные и графовые инварианты до записи плана в БД:
//! - валидность типов узлов, ключей (`^[a-z][a-z0-9_]*$`), уникальность ключей;
//! - корректность рёбер (`unknown_edge_source`, `unknown_edge_target`) и однозначность
//!   `(from_key, condition)` (`ambiguous_edges`);
//! - существование `start`, валидность ролей, `parallel_fanout.branches` и `join.fanout_key`;
//! - достижимость всех узлов из `start` и наличие пути к терминальному завершению
//!   (`human_approval` опционален в v2);
//! - отсутствие циклов без возвратного ребра `rework | human_reject | conflict`;
//! - размер плана (`workflow_max_nodes`), верхние границы лимитов (`limit_above_default`)
//!   и запрет `command_gate` при отключённом `shell_exec`;
//! - совместимость `plan_change` с активными узлами прогона (`409 plan_change_conflicts_with_active_nodes`).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::sync::LazyLock;

use berry_core::{AppError, Result, Settings};
use berry_office::ARTIFACT_KINDS;
use regex::Regex;
use serde_json::{Value, json};

use crate::contracts::{
    ERROR_INVALID_PLAN, ERROR_PLAN_CHANGE_CONFLICT, EdgeCondition, LocSegment, NODE_TYPES,
    NodeType, PlanDefinition, PlanNode, PlanProblem,
};

pub const PROBLEM_UNKNOWN_NODE_TYPE: &str = "unknown_node_type";
pub const PROBLEM_UNKNOWN_ROLE: &str = "unknown_role";
pub const PROBLEM_DUPLICATE_NODE_KEY: &str = "duplicate_node_key";
pub const PROBLEM_AMBIGUOUS_EDGES: &str = "ambiguous_edges";
pub const PROBLEM_UNKNOWN_EDGE_SOURCE: &str = "unknown_edge_source";
pub const PROBLEM_UNKNOWN_EDGE_TARGET: &str = "unknown_edge_target";
pub const PROBLEM_INVALID_START_NODE: &str = "invalid_start_node";
pub const PROBLEM_UNREACHABLE_NODE: &str = "unreachable_node";
pub const PROBLEM_NO_TERMINAL_PATH: &str = "no_terminal_path";
pub const PROBLEM_INVALID_FANOUT: &str = "invalid_fanout";
pub const PROBLEM_INVALID_JOIN: &str = "invalid_join";
pub const PROBLEM_COMMAND_GATE_FORBIDDEN: &str = "command_gate_forbidden";
pub const PROBLEM_UNBOUNDED_CYCLE: &str = "unbounded_cycle";
pub const PROBLEM_PLAN_TOO_LARGE: &str = "plan_too_large";
pub const PROBLEM_LIMIT_ABOVE_DEFAULT: &str = "limit_above_default";
pub const PROBLEM_INVALID_STRUCTURE: &str = "invalid_plan_structure";

static NODE_KEY_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-z][a-z0-9_]*$").expect("valid node key regex"));

/// Итог разбора и проверки сырого JSON-определения плана.
#[derive(Debug, Clone)]
pub struct PlanValidation {
    pub plan: Option<PlanDefinition>,
    pub problems: Vec<PlanProblem>,
}

impl PlanValidation {
    /// Возвращает `true`, если план разобран без единой проблемы.
    pub fn is_valid(&self) -> bool {
        self.plan.is_some() && self.problems.is_empty()
    }
}

/// Формирует HTTP 400 ошибку `invalid_plan` со списком всех найденных проблем и `loc`.
pub fn invalid_plan_error(problems: &[PlanProblem]) -> AppError {
    AppError::validation_code(ERROR_INVALID_PLAN, "План не прошёл валидацию")
        .with_details(json!({ "problems": problems }))
}

/// Проверяет сырой JSON-объект плана: разбирает структуру и запускает все графовые проверки.
pub fn validate_plan_raw(
    raw: &Value,
    known_roles: &HashSet<String>,
    shell_exec_disabled: bool,
    settings: &Settings,
) -> PlanValidation {
    let mut problems = Vec::new();
    let Some(obj) = raw.as_object() else {
        problems.push(PlanProblem::new(
            PROBLEM_INVALID_STRUCTURE,
            "План должен быть JSON-объектом",
            None,
            Vec::new(),
        ));
        return PlanValidation {
            plan: None,
            problems,
        };
    };

    let Some(nodes_raw) = obj.get("nodes").and_then(Value::as_array) else {
        problems.push(PlanProblem::new(
            PROBLEM_INVALID_STRUCTURE,
            "План должен содержать список нод",
            None,
            vec![LocSegment::from("nodes")],
        ));
        return PlanValidation {
            plan: None,
            problems,
        };
    };

    for (idx, item) in nodes_raw.iter().enumerate() {
        let Some(node_obj) = item.as_object() else {
            problems.push(PlanProblem::new(
                PROBLEM_INVALID_STRUCTURE,
                "Нода плана должна быть объектом",
                None,
                vec![LocSegment::from("nodes"), LocSegment::Index(idx)],
            ));
            continue;
        };
        let node_type = node_obj.get("type").and_then(Value::as_str);
        if node_type.is_none_or(|t| !NODE_TYPES.contains(&t)) {
            let key = node_obj
                .get("key")
                .and_then(Value::as_str)
                .map(str::to_string);
            let shown = node_type.unwrap_or("<missing>");
            problems.push(PlanProblem::new(
                PROBLEM_UNKNOWN_NODE_TYPE,
                format!("Неизвестный тип ноды: {shown}"),
                key,
                vec![
                    LocSegment::from("nodes"),
                    LocSegment::Index(idx),
                    LocSegment::from("type"),
                ],
            ));
        }
    }

    if !problems.is_empty() {
        return PlanValidation {
            plan: None,
            problems,
        };
    }

    let plan: PlanDefinition = match serde_json::from_value(raw.clone()) {
        Ok(parsed) => parsed,
        Err(err) => {
            problems.push(PlanProblem::new(
                PROBLEM_INVALID_STRUCTURE,
                format!("Некорректная схема плана: {err}"),
                None,
                Vec::new(),
            ));
            return PlanValidation {
                plan: None,
                problems,
            };
        }
    };

    let def_problems = validate_plan_definition(&plan, known_roles, shell_exec_disabled, settings);
    PlanValidation {
        plan: Some(plan),
        problems: def_problems,
    }
}

/// Полный детерминированный валидатор `PlanDefinition`.
pub fn validate_plan_definition(
    plan: &PlanDefinition,
    known_roles: &HashSet<String>,
    shell_exec_disabled: bool,
    settings: &Settings,
) -> Vec<PlanProblem> {
    let mut problems = Vec::new();
    check_node_fields_and_keys(plan, &mut problems);
    check_edges(plan, &mut problems);
    check_start(plan, &mut problems);
    check_roles(plan, known_roles, &mut problems);
    check_fanout_and_join(plan, &mut problems);
    check_reachability_and_termination(plan, &mut problems);
    check_cycles(plan, &mut problems);
    check_size(plan, settings, &mut problems);
    check_limits(plan, settings, &mut problems);
    if shell_exec_disabled {
        check_command_gate_forbidden(plan, &mut problems);
    }
    problems
}

/// Возвращает список конфликтующих `node_key` при попытке заменить активную версию плана.
pub fn find_plan_change_conflicts(
    active_def: &PlanDefinition,
    new_def: &PlanDefinition,
    active_node_keys: &[String],
) -> Vec<String> {
    let unique_sorted: BTreeSet<&str> = active_node_keys.iter().map(String::as_str).collect();
    let mut conflicts = Vec::new();
    for key in unique_sorted {
        let old_node = active_def.node(key);
        let new_node = new_def.node(key);
        let Some(new_node) = new_node else {
            conflicts.push(key.to_string());
            continue;
        };
        if let Some(old_node) = old_node {
            if old_node.node_type() != new_node.node_type() {
                conflicts.push(key.to_string());
                continue;
            }
            if let (Some(old_branches), Some(new_branches)) =
                (old_node.fanout_branches(), new_node.fanout_branches())
            {
                let old_set: HashSet<&str> = old_branches.iter().map(String::as_str).collect();
                let new_set: HashSet<&str> = new_branches.iter().map(String::as_str).collect();
                if old_set != new_set {
                    conflicts.push(key.to_string());
                    continue;
                }
            }
        }
    }
    conflicts
}

/// Проверяет совместимость новой версии плана с активными узлами прогона; при конфликте
/// возвращает HTTP 409 `plan_change_conflicts_with_active_nodes`.
pub fn validate_plan_change(
    active_def: &PlanDefinition,
    new_def: &PlanDefinition,
    active_node_keys: &[String],
) -> Result<()> {
    let conflicts = find_plan_change_conflicts(active_def, new_def, active_node_keys);
    if !conflicts.is_empty() {
        return Err(AppError::conflict_code(
            ERROR_PLAN_CHANGE_CONFLICT,
            "Новая версия плана удаляет или меняет тип активных узлов прогона",
        )
        .with_details(json!({ "conflicting_node_keys": conflicts })));
    }
    Ok(())
}

/// Возвращает допустимые исходы `handoff` для модельного узла из графа плана.
pub fn allowed_agent_outcomes(plan_def: &PlanDefinition, node_key: &str) -> Vec<String> {
    plan_def.allowed_agent_outcomes(node_key)
}

fn check_node_fields_and_keys(plan: &PlanDefinition, problems: &mut Vec<PlanProblem>) {
    if plan.nodes.is_empty() {
        problems.push(PlanProblem::new(
            PROBLEM_INVALID_STRUCTURE,
            "План должен содержать хотя бы одну ноду",
            None,
            vec![LocSegment::from("nodes")],
        ));
        return;
    }

    let mut seen: HashSet<&str> = HashSet::with_capacity(plan.nodes.len());
    for (idx, node) in plan.nodes.iter().enumerate() {
        let key = node.key();
        if key.is_empty() || key.len() > 64 || !NODE_KEY_RE.is_match(key) {
            problems.push(PlanProblem::new(
                PROBLEM_INVALID_STRUCTURE,
                format!("Недопустимый ключ ноды: {key}"),
                Some(key.to_string()),
                vec![
                    LocSegment::from("nodes"),
                    LocSegment::Index(idx),
                    LocSegment::from("key"),
                ],
            ));
        }
        if !seen.insert(key) {
            problems.push(PlanProblem::new(
                PROBLEM_DUPLICATE_NODE_KEY,
                format!("Ключ ноды повторяется: {key}"),
                Some(key.to_string()),
                vec![
                    LocSegment::from("nodes"),
                    LocSegment::Index(idx),
                    LocSegment::from("key"),
                ],
            ));
        }

        let title = node.title();
        if title.trim().is_empty() || title.chars().count() > 200 {
            problems.push(PlanProblem::new(
                PROBLEM_INVALID_STRUCTURE,
                format!("Недопустимое название ноды {key}"),
                Some(key.to_string()),
                vec![
                    LocSegment::from("nodes"),
                    LocSegment::Index(idx),
                    LocSegment::from("title"),
                ],
            ));
        }

        if let Some(ma) = node.max_attempts()
            && ma < 1
        {
            problems.push(PlanProblem::new(
                PROBLEM_INVALID_STRUCTURE,
                format!("max_attempts ноды {key} должен быть >= 1"),
                Some(key.to_string()),
                vec![
                    LocSegment::from("nodes"),
                    LocSegment::Index(idx),
                    LocSegment::from("max_attempts"),
                ],
            ));
        }
        if let Some(mr) = node.max_retries()
            && mr < 0
        {
            problems.push(PlanProblem::new(
                PROBLEM_INVALID_STRUCTURE,
                format!("max_retries ноды {key} должен быть >= 0"),
                Some(key.to_string()),
                vec![
                    LocSegment::from("nodes"),
                    LocSegment::Index(idx),
                    LocSegment::from("max_retries"),
                ],
            ));
        }

        match node {
            PlanNode::Agent {
                role, instructions, ..
            } => {
                if role.is_empty() || role.len() > 32 {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_STRUCTURE,
                        format!("Некорректный ключ роли в ноде {key}"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("role"),
                        ],
                    ));
                }
                if let Some(instr) = instructions
                    && instr.chars().count() > 4000
                {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_STRUCTURE,
                        format!("Инструкция ноды {key} длиннее 4000 символов"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("instructions"),
                        ],
                    ));
                }
            }
            PlanNode::HumanApproval { summary, .. } => {
                if let Some(s) = summary
                    && s.chars().count() > 4000
                {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_STRUCTURE,
                        format!("Описание приёмки ноды {key} длиннее 4000 символов"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("summary"),
                        ],
                    ));
                }
            }
            PlanNode::Gate { checks, .. } => {
                if checks.is_empty() {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_STRUCTURE,
                        format!("Список проверок gate {key} не может быть пустым"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("checks"),
                        ],
                    ));
                }
                for (c_idx, check) in checks.iter().enumerate() {
                    if check.min_count < 1 {
                        problems.push(PlanProblem::new(
                            PROBLEM_INVALID_STRUCTURE,
                            format!("min_count проверки gate {key} должен быть >= 1"),
                            Some(key.to_string()),
                            vec![
                                LocSegment::from("nodes"),
                                LocSegment::Index(idx),
                                LocSegment::from("checks"),
                                LocSegment::Index(c_idx),
                                LocSegment::from("min_count"),
                            ],
                        ));
                    }
                    if let Some(kind) = check.artifact_kind.as_deref()
                        && !ARTIFACT_KINDS.contains(&kind)
                    {
                        problems.push(PlanProblem::new(
                            PROBLEM_INVALID_STRUCTURE,
                            format!("Неизвестный вид артефакта: {kind}"),
                            Some(key.to_string()),
                            vec![
                                LocSegment::from("nodes"),
                                LocSegment::Index(idx),
                                LocSegment::from("checks"),
                                LocSegment::Index(c_idx),
                                LocSegment::from("artifact_kind"),
                            ],
                        ));
                    }
                }
            }
            PlanNode::CommandGate {
                commands,
                timeout_seconds,
                cwd,
                ..
            } => {
                let non_empty = commands.iter().any(|c| !c.trim().is_empty());
                if !non_empty {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_STRUCTURE,
                        format!("Список команд command_gate {key} не может быть пустым"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("commands"),
                        ],
                    ));
                }
                if *timeout_seconds < 1 || *timeout_seconds > 3600 {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_STRUCTURE,
                        format!("timeout_seconds command_gate {key} должен быть в 1..=3600"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("timeout_seconds"),
                        ],
                    ));
                }
                if let Some(dir) = cwd
                    && dir.chars().count() > 512
                {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_STRUCTURE,
                        format!("cwd command_gate {key} длиннее 512 символов"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("cwd"),
                        ],
                    ));
                }
            }
            PlanNode::Question {
                question, context, ..
            } => {
                if question.trim().is_empty() || question.chars().count() > 4000 {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_STRUCTURE,
                        format!("Некорректный текст вопроса ноды {key}"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("question"),
                        ],
                    ));
                }
                if let Some(ctx) = context
                    && ctx.chars().count() > 4000
                {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_STRUCTURE,
                        format!("Контекст вопроса ноды {key} длиннее 4000 символов"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("context"),
                        ],
                    ));
                }
            }
            PlanNode::ParallelFanout { branches, .. } => {
                if branches.is_empty() {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_FANOUT,
                        format!("Узел parallel_fanout {key} должен содержать хотя бы одну ветку"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("branches"),
                        ],
                    ));
                }
            }
            PlanNode::Join { fanout_key, .. } => {
                if let Some(fk) = fanout_key
                    && (fk.is_empty() || fk.len() > 64)
                {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_JOIN,
                        format!("Некорректный fanout_key узла join {key}"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("fanout_key"),
                        ],
                    ));
                }
            }
            PlanNode::Merge { target_branch, .. } => {
                if let Some(tb) = target_branch
                    && tb.chars().count() > 256
                {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_STRUCTURE,
                        format!("target_branch узла merge {key} длиннее 256 символов"),
                        Some(key.to_string()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("target_branch"),
                        ],
                    ));
                }
            }
        }
    }
}

fn check_edges(plan: &PlanDefinition, problems: &mut Vec<PlanProblem>) {
    let keys: HashSet<&str> = plan.nodes.iter().map(PlanNode::key).collect();
    let mut counts: BTreeMap<(&str, EdgeCondition), Vec<usize>> = BTreeMap::new();

    for (idx, edge) in plan.edges.iter().enumerate() {
        if !keys.contains(edge.from_key.as_str()) {
            problems.push(PlanProblem::new(
                PROBLEM_UNKNOWN_EDGE_SOURCE,
                format!("Ребро из несуществующей ноды: {}", edge.from_key),
                Some(edge.from_key.clone()),
                vec![
                    LocSegment::from("edges"),
                    LocSegment::Index(idx),
                    LocSegment::from("from_key"),
                ],
            ));
        }
        if !keys.contains(edge.to_key.as_str()) {
            problems.push(PlanProblem::new(
                PROBLEM_UNKNOWN_EDGE_TARGET,
                format!("Ребро в несуществующую ноду: {}", edge.to_key),
                Some(edge.to_key.clone()),
                vec![
                    LocSegment::from("edges"),
                    LocSegment::Index(idx),
                    LocSegment::from("to_key"),
                ],
            ));
        }
        counts
            .entry((edge.from_key.as_str(), edge.condition))
            .or_default()
            .push(idx);
    }

    for ((from_key, condition), indices) in counts {
        if indices.len() > 1 {
            problems.push(PlanProblem::new(
                PROBLEM_AMBIGUOUS_EDGES,
                format!("Из ноды {from_key} выходит несколько рёбер с условием {condition}"),
                Some(from_key.to_string()),
                vec![
                    LocSegment::from("edges"),
                    LocSegment::Index(indices[1]),
                    LocSegment::from("condition"),
                ],
            ));
        }
    }
}

fn check_start(plan: &PlanDefinition, problems: &mut Vec<PlanProblem>) {
    if !plan.nodes.iter().any(|n| n.key() == plan.start) {
        problems.push(PlanProblem::new(
            PROBLEM_INVALID_START_NODE,
            format!("Стартовая нода не найдена: {}", plan.start),
            Some(plan.start.clone()),
            vec![LocSegment::from("start")],
        ));
    }
}

fn check_roles(
    plan: &PlanDefinition,
    known_roles: &HashSet<String>,
    problems: &mut Vec<PlanProblem>,
) {
    for (idx, node) in plan.nodes.iter().enumerate() {
        if let PlanNode::Agent { key, role, .. } = node
            && !known_roles.contains(role.as_str())
        {
            problems.push(PlanProblem::new(
                PROBLEM_UNKNOWN_ROLE,
                format!("Роль вне каталога офиса: {role}"),
                Some(key.clone()),
                vec![
                    LocSegment::from("nodes"),
                    LocSegment::Index(idx),
                    LocSegment::from("role"),
                ],
            ));
        }
    }
}

fn check_fanout_and_join(plan: &PlanDefinition, problems: &mut Vec<PlanProblem>) {
    let nodes_by_key: HashMap<&str, &PlanNode> = plan.nodes.iter().map(|n| (n.key(), n)).collect();

    for (idx, node) in plan.nodes.iter().enumerate() {
        match node {
            PlanNode::ParallelFanout { key, branches, .. } => {
                let mut seen_branches: HashSet<&str> = HashSet::new();
                for (b_idx, branch_key) in branches.iter().enumerate() {
                    if !nodes_by_key.contains_key(branch_key.as_str()) {
                        problems.push(PlanProblem::new(
                            PROBLEM_INVALID_FANOUT,
                            format!(
                                "Ветка parallel_fanout ссылается на несуществующий узел: {branch_key}"
                            ),
                            Some(key.clone()),
                            vec![
                                LocSegment::from("nodes"),
                                LocSegment::Index(idx),
                                LocSegment::from("branches"),
                                LocSegment::Index(b_idx),
                            ],
                        ));
                    } else if branch_key == key {
                        problems.push(PlanProblem::new(
                            PROBLEM_INVALID_FANOUT,
                            format!("Узел parallel_fanout {key} не может ссылаться сам на себя"),
                            Some(key.clone()),
                            vec![
                                LocSegment::from("nodes"),
                                LocSegment::Index(idx),
                                LocSegment::from("branches"),
                                LocSegment::Index(b_idx),
                            ],
                        ));
                    } else if seen_branches.contains(branch_key.as_str()) {
                        problems.push(PlanProblem::new(
                            PROBLEM_INVALID_FANOUT,
                            format!("Повторяющаяся ветка {branch_key} в parallel_fanout {key}"),
                            Some(key.clone()),
                            vec![
                                LocSegment::from("nodes"),
                                LocSegment::Index(idx),
                                LocSegment::from("branches"),
                                LocSegment::Index(b_idx),
                            ],
                        ));
                    }
                    seen_branches.insert(branch_key.as_str());
                }
            }
            PlanNode::Join {
                key,
                fanout_key: Some(fk),
                ..
            } => {
                let valid = nodes_by_key
                    .get(fk.as_str())
                    .is_some_and(|n| n.node_type() == NodeType::ParallelFanout);
                if !valid {
                    problems.push(PlanProblem::new(
                        PROBLEM_INVALID_JOIN,
                        format!(
                            "Узел join {key} ссылается на несуществующий parallel_fanout: {fk}"
                        ),
                        Some(key.clone()),
                        vec![
                            LocSegment::from("nodes"),
                            LocSegment::Index(idx),
                            LocSegment::from("fanout_key"),
                        ],
                    ));
                }
            }
            _ => {}
        }
    }
}

fn check_reachability_and_termination(plan: &PlanDefinition, problems: &mut Vec<PlanProblem>) {
    let keys: HashSet<&str> = plan.nodes.iter().map(PlanNode::key).collect();
    if !keys.contains(plan.start.as_str()) {
        return;
    }

    let index_by_key: HashMap<&str, usize> = plan
        .nodes
        .iter()
        .enumerate()
        .map(|(i, n)| (n.key(), i))
        .collect();
    let mut outgoing: HashMap<&str, BTreeSet<&str>> =
        keys.iter().map(|&k| (k, BTreeSet::new())).collect();
    let mut incoming: HashMap<&str, BTreeSet<&str>> =
        keys.iter().map(|&k| (k, BTreeSet::new())).collect();
    let mut has_success_edge: HashSet<&str> = HashSet::new();

    for node in &plan.nodes {
        if let PlanNode::ParallelFanout { key, branches, .. } = node {
            for branch_key in branches {
                if keys.contains(branch_key.as_str()) {
                    if let Some(set) = outgoing.get_mut(key.as_str()) {
                        set.insert(branch_key.as_str());
                    }
                    if let Some(set) = incoming.get_mut(branch_key.as_str()) {
                        set.insert(key.as_str());
                    }
                    has_success_edge.insert(key.as_str());
                }
            }
        }
    }

    for edge in &plan.edges {
        if keys.contains(edge.from_key.as_str()) && keys.contains(edge.to_key.as_str()) {
            if let Some(set) = outgoing.get_mut(edge.from_key.as_str()) {
                set.insert(edge.to_key.as_str());
            }
            if let Some(set) = incoming.get_mut(edge.to_key.as_str()) {
                set.insert(edge.from_key.as_str());
            }
            if edge.condition == EdgeCondition::Success {
                has_success_edge.insert(edge.from_key.as_str());
            }
        }
    }

    // 1. Прямой обход от start: ищем недостижимые узлы.
    let mut reachable: HashSet<&str> = HashSet::new();
    reachable.insert(plan.start.as_str());
    let mut stack = vec![plan.start.as_str()];
    while let Some(current) = stack.pop() {
        if let Some(targets) = outgoing.get(current) {
            for &target in targets {
                if reachable.insert(target) {
                    stack.push(target);
                }
            }
        }
    }

    for (idx, node) in plan.nodes.iter().enumerate() {
        if !reachable.contains(node.key()) {
            problems.push(PlanProblem::new(
                PROBLEM_UNREACHABLE_NODE,
                format!(
                    "Узел {} недостижим из стартового узла {}",
                    node.key(),
                    plan.start
                ),
                Some(node.key().to_string()),
                vec![LocSegment::from("nodes"), LocSegment::Index(idx)],
            ));
        }
    }

    // 2. Обратный обход от терминальных узлов (`human_approval` опционален в v2).
    let mut can_terminate: HashSet<&str> = plan
        .nodes
        .iter()
        .filter(|n| {
            reachable.contains(n.key())
                && !has_success_edge.contains(n.key())
                && n.node_type() != NodeType::ParallelFanout
        })
        .map(PlanNode::key)
        .collect();
    let mut rev_stack: Vec<&str> = can_terminate.iter().copied().collect();
    while let Some(current) = rev_stack.pop() {
        if let Some(sources) = incoming.get(current) {
            for &source in sources {
                if reachable.contains(source) && can_terminate.insert(source) {
                    rev_stack.push(source);
                }
            }
        }
    }

    let mut trapped: Vec<&str> = reachable
        .iter()
        .copied()
        .filter(|k| !can_terminate.contains(k))
        .collect();
    trapped.sort_unstable();
    for node_key in trapped {
        let idx = index_by_key.get(node_key).copied().unwrap_or(0);
        problems.push(PlanProblem::new(
            PROBLEM_NO_TERMINAL_PATH,
            format!("Из узла {node_key} нет пути к терминальному завершению плана"),
            Some(node_key.to_string()),
            vec![LocSegment::from("nodes"), LocSegment::Index(idx)],
        ));
    }
}

fn check_cycles(plan: &PlanDefinition, problems: &mut Vec<PlanProblem>) {
    let keys: BTreeSet<&str> = plan.nodes.iter().map(PlanNode::key).collect();
    let index_by_key: HashMap<&str, usize> = plan
        .nodes
        .iter()
        .enumerate()
        .map(|(i, n)| (n.key(), i))
        .collect();

    let mut graph: BTreeMap<&str, Vec<&str>> = keys.iter().map(|&k| (k, Vec::new())).collect();
    for node in &plan.nodes {
        if let PlanNode::ParallelFanout { key, branches, .. } = node {
            for branch_key in branches {
                if keys.contains(branch_key.as_str())
                    && let Some(adj) = graph.get_mut(key.as_str())
                {
                    adj.push(branch_key.as_str());
                }
            }
        }
    }
    for edge in &plan.edges {
        if edge.condition.is_rework() {
            continue;
        }
        if keys.contains(edge.from_key.as_str())
            && keys.contains(edge.to_key.as_str())
            && let Some(adj) = graph.get_mut(edge.from_key.as_str())
        {
            adj.push(edge.to_key.as_str());
        }
    }

    const WHITE: u8 = 0;
    const GRAY: u8 = 1;
    const BLACK: u8 = 2;

    let mut state: HashMap<&str, u8> = keys.iter().map(|&k| (k, WHITE)).collect();
    for &root in &keys {
        if state.get(root).copied().unwrap_or(WHITE) != WHITE {
            continue;
        }
        state.insert(root, GRAY);
        let mut stack: Vec<(&str, usize)> = vec![(root, 0)];
        while let Some((node_key, next_idx)) = stack.last_mut() {
            let cur_key = *node_key;
            let children = graph.get(cur_key).map(Vec::as_slice).unwrap_or(&[]);
            if *next_idx >= children.len() {
                state.insert(cur_key, BLACK);
                stack.pop();
                continue;
            }
            let child = children[*next_idx];
            *next_idx += 1;
            match state.get(child).copied().unwrap_or(WHITE) {
                GRAY => {
                    let idx = index_by_key.get(child).copied().unwrap_or(0);
                    problems.push(PlanProblem::new(
                        PROBLEM_UNBOUNDED_CYCLE,
                        format!(
                            "Цикл без ребра rework, human_reject или conflict через узел {child}"
                        ),
                        Some(child.to_string()),
                        vec![LocSegment::from("nodes"), LocSegment::Index(idx)],
                    ));
                }
                WHITE => {
                    state.insert(child, GRAY);
                    stack.push((child, 0));
                }
                _ => {}
            }
        }
    }
}

fn check_size(plan: &PlanDefinition, settings: &Settings, problems: &mut Vec<PlanProblem>) {
    if plan.nodes.len() > settings.workflow_max_nodes {
        problems.push(PlanProblem::new(
            PROBLEM_PLAN_TOO_LARGE,
            format!(
                "В плане {} нод, предел настройки {}",
                plan.nodes.len(),
                settings.workflow_max_nodes
            ),
            None,
            vec![LocSegment::from("nodes")],
        ));
    }
}

fn check_limits(plan: &PlanDefinition, settings: &Settings, problems: &mut Vec<PlanProblem>) {
    let limits = &plan.limits;
    if let Some(cost) = limits.cost_usd {
        if !cost.is_finite() || cost <= 0.0 {
            problems.push(PlanProblem::new(
                PROBLEM_INVALID_STRUCTURE,
                "Лимит плана cost_usd должен быть положительным числом",
                None,
                vec![LocSegment::from("limits"), LocSegment::from("cost_usd")],
            ));
        } else if cost > settings.workflow_budget_cost_usd {
            problems.push(PlanProblem::new(
                PROBLEM_LIMIT_ABOVE_DEFAULT,
                format!(
                    "Лимит плана cost_usd={cost} выше настройки {}",
                    settings.workflow_budget_cost_usd
                ),
                None,
                vec![LocSegment::from("limits"), LocSegment::from("cost_usd")],
            ));
        }
    }
    if let Some(tokens) = limits.tokens {
        if tokens < 1 {
            problems.push(PlanProblem::new(
                PROBLEM_INVALID_STRUCTURE,
                "Лимит плана tokens должен быть >= 1",
                None,
                vec![LocSegment::from("limits"), LocSegment::from("tokens")],
            ));
        } else if tokens > settings.workflow_budget_tokens {
            problems.push(PlanProblem::new(
                PROBLEM_LIMIT_ABOVE_DEFAULT,
                format!(
                    "Лимит плана tokens={tokens} выше настройки {}",
                    settings.workflow_budget_tokens
                ),
                None,
                vec![LocSegment::from("limits"), LocSegment::from("tokens")],
            ));
        }
    }
    if let Some(max_iter) = limits.max_iterations {
        if max_iter < 1 {
            problems.push(PlanProblem::new(
                PROBLEM_INVALID_STRUCTURE,
                "Лимит плана max_iterations должен быть >= 1",
                None,
                vec![
                    LocSegment::from("limits"),
                    LocSegment::from("max_iterations"),
                ],
            ));
        } else if max_iter > settings.workflow_max_iterations {
            problems.push(PlanProblem::new(
                PROBLEM_LIMIT_ABOVE_DEFAULT,
                format!(
                    "Лимит плана max_iterations={max_iter} выше настройки {}",
                    settings.workflow_max_iterations
                ),
                None,
                vec![
                    LocSegment::from("limits"),
                    LocSegment::from("max_iterations"),
                ],
            ));
        }
    }
    if let Some(max_rework) = limits.max_rework {
        if max_rework < 1 {
            problems.push(PlanProblem::new(
                PROBLEM_INVALID_STRUCTURE,
                "Лимит плана max_rework должен быть >= 1",
                None,
                vec![LocSegment::from("limits"), LocSegment::from("max_rework")],
            ));
        } else if max_rework > settings.workflow_max_rework {
            problems.push(PlanProblem::new(
                PROBLEM_LIMIT_ABOVE_DEFAULT,
                format!(
                    "Лимит плана max_rework={max_rework} выше настройки {}",
                    settings.workflow_max_rework
                ),
                None,
                vec![LocSegment::from("limits"), LocSegment::from("max_rework")],
            ));
        }
    }

    for (idx, node) in plan.nodes.iter().enumerate() {
        if let Some(ma) = node.max_attempts()
            && ma > settings.workflow_max_attempts
        {
            problems.push(PlanProblem::new(
                PROBLEM_LIMIT_ABOVE_DEFAULT,
                format!(
                    "max_attempts ноды {} выше настройки {}",
                    node.key(),
                    settings.workflow_max_attempts
                ),
                Some(node.key().to_string()),
                vec![
                    LocSegment::from("nodes"),
                    LocSegment::Index(idx),
                    LocSegment::from("max_attempts"),
                ],
            ));
        }
        if let Some(mr) = node.max_retries()
            && mr > settings.workflow_max_attempts
        {
            problems.push(PlanProblem::new(
                PROBLEM_LIMIT_ABOVE_DEFAULT,
                format!(
                    "max_retries ноды {} выше настройки {}",
                    node.key(),
                    settings.workflow_max_attempts
                ),
                Some(node.key().to_string()),
                vec![
                    LocSegment::from("nodes"),
                    LocSegment::Index(idx),
                    LocSegment::from("max_retries"),
                ],
            ));
        }
    }
}

fn check_command_gate_forbidden(plan: &PlanDefinition, problems: &mut Vec<PlanProblem>) {
    for (idx, node) in plan.nodes.iter().enumerate() {
        if node.node_type() == NodeType::CommandGate {
            problems.push(PlanProblem::new(
                PROBLEM_COMMAND_GATE_FORBIDDEN,
                format!(
                    "Узел command_gate {} запрещён: shell_exec отключён политикой проекта",
                    node.key()
                ),
                Some(node.key().to_string()),
                vec![
                    LocSegment::from("nodes"),
                    LocSegment::Index(idx),
                    LocSegment::from("type"),
                ],
            ));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contracts::{CommandGateFailOutcome, JoinMode, PlanEdge, PlanLimits};

    fn default_roles() -> HashSet<String> {
        [
            "coordinator",
            "planner",
            "engineer",
            "reviewer",
            "qa_e2e",
            "ops",
        ]
        .into_iter()
        .map(str::to_string)
        .collect()
    }

    fn agent_node(key: &str, role: &str) -> PlanNode {
        PlanNode::Agent {
            key: key.to_string(),
            title: format!("Node {key}"),
            role: role.to_string(),
            instructions: None,
            output_schema: None,
            max_attempts: None,
            max_retries: None,
        }
    }

    #[test]
    fn rejects_unbounded_cycle_and_accepts_rework_cycle() {
        let settings = Settings::default();
        let roles = default_roles();

        // Цикл только по success — запрещён (`unbounded_cycle` + `no_terminal_path`).
        let bad = PlanDefinition {
            start: "a".to_string(),
            nodes: vec![agent_node("a", "engineer"), agent_node("b", "reviewer")],
            edges: vec![
                PlanEdge {
                    from_key: "a".to_string(),
                    to_key: "b".to_string(),
                    condition: EdgeCondition::Success,
                },
                PlanEdge {
                    from_key: "b".to_string(),
                    to_key: "a".to_string(),
                    condition: EdgeCondition::Success,
                },
            ],
            limits: PlanLimits::default(),
        };
        let problems = validate_plan_definition(&bad, &roles, false, &settings);
        let codes: Vec<&str> = problems.iter().map(|p| p.code.as_str()).collect();
        assert!(codes.contains(&PROBLEM_UNBOUNDED_CYCLE), "codes={codes:?}");
        assert!(codes.contains(&PROBLEM_NO_TERMINAL_PATH), "codes={codes:?}");

        // Цикл с rework + терминальный выход — валиден!
        let good = PlanDefinition {
            start: "a".to_string(),
            nodes: vec![agent_node("a", "engineer"), agent_node("b", "reviewer")],
            edges: vec![
                PlanEdge {
                    from_key: "a".to_string(),
                    to_key: "b".to_string(),
                    condition: EdgeCondition::Success,
                },
                PlanEdge {
                    from_key: "b".to_string(),
                    to_key: "a".to_string(),
                    condition: EdgeCondition::Rework,
                },
            ],
            limits: PlanLimits::default(),
        };
        let ok_problems = validate_plan_definition(&good, &roles, false, &settings);
        assert!(ok_problems.is_empty(), "unexpected: {ok_problems:?}");
    }

    #[test]
    fn validates_unreachable_ambiguous_fanout_join_command_gate_and_limits() {
        let settings = Settings::default();
        let roles = default_roles();

        // Неизвестный тип узла в сыром JSON.
        let raw_bad_type = json!({
            "start": "x",
            "nodes": [{"key": "x", "type": "magic_node", "title": "X"}],
            "edges": []
        });
        let res = validate_plan_raw(&raw_bad_type, &roles, false, &settings);
        assert!(!res.is_valid());
        assert_eq!(res.problems[0].code, PROBLEM_UNKNOWN_NODE_TYPE);

        // Комбинированные нарушения графа.
        let bad = PlanDefinition {
            start: "start_node".to_string(),
            nodes: vec![
                agent_node("start_node", "unknown_role"),
                agent_node("orphan", "engineer"),
                PlanNode::ParallelFanout {
                    key: "fan".to_string(),
                    title: "Fan".to_string(),
                    branches: vec![
                        "fan".to_string(),
                        "missing_branch".to_string(),
                        "orphan".to_string(),
                        "orphan".to_string(),
                    ],
                    max_attempts: None,
                    max_retries: None,
                },
                PlanNode::Join {
                    key: "jn".to_string(),
                    title: "Join".to_string(),
                    mode: JoinMode::AllSucceeded,
                    fanout_key: Some("start_node".to_string()),
                    max_attempts: None,
                    max_retries: None,
                },
                PlanNode::CommandGate {
                    key: "cg".to_string(),
                    title: "Tests".to_string(),
                    commands: vec!["cargo test".to_string()],
                    timeout_seconds: 60,
                    cwd: None,
                    fail_outcome: CommandGateFailOutcome::Rework,
                    max_attempts: None,
                    max_retries: None,
                },
            ],
            edges: vec![
                PlanEdge {
                    from_key: "start_node".to_string(),
                    to_key: "cg".to_string(),
                    condition: EdgeCondition::Success,
                },
                PlanEdge {
                    from_key: "start_node".to_string(),
                    to_key: "jn".to_string(),
                    condition: EdgeCondition::Success,
                },
                PlanEdge {
                    from_key: "ghost_src".to_string(),
                    to_key: "ghost_dst".to_string(),
                    condition: EdgeCondition::Failure,
                },
            ],
            limits: PlanLimits {
                cost_usd: Some(settings.workflow_budget_cost_usd + 1.0),
                tokens: None,
                max_iterations: None,
                max_rework: None,
            },
        };
        let problems = validate_plan_definition(&bad, &roles, true, &settings);
        let codes: HashSet<&str> = problems.iter().map(|p| p.code.as_str()).collect();
        for expected in [
            PROBLEM_UNKNOWN_ROLE,
            PROBLEM_UNREACHABLE_NODE,
            PROBLEM_AMBIGUOUS_EDGES,
            PROBLEM_UNKNOWN_EDGE_SOURCE,
            PROBLEM_UNKNOWN_EDGE_TARGET,
            PROBLEM_INVALID_FANOUT,
            PROBLEM_INVALID_JOIN,
            PROBLEM_COMMAND_GATE_FORBIDDEN,
            PROBLEM_LIMIT_ABOVE_DEFAULT,
        ] {
            assert!(codes.contains(expected), "missing {expected} in {codes:?}");
        }
    }

    #[test]
    fn validates_plan_change_conflicts_and_allowed_agent_outcomes() {
        let active = PlanDefinition {
            start: "fan".to_string(),
            nodes: vec![
                PlanNode::ParallelFanout {
                    key: "fan".to_string(),
                    title: "Fan".to_string(),
                    branches: vec!["b1".to_string(), "b2".to_string()],
                    max_attempts: None,
                    max_retries: None,
                },
                agent_node("b1", "engineer"),
                agent_node("b2", "engineer"),
                agent_node("rev", "reviewer"),
            ],
            edges: vec![
                PlanEdge {
                    from_key: "rev".to_string(),
                    to_key: "b1".to_string(),
                    condition: EdgeCondition::Rework,
                },
                PlanEdge {
                    from_key: "rev".to_string(),
                    to_key: "b2".to_string(),
                    condition: EdgeCondition::Success,
                },
            ],
            limits: PlanLimits::default(),
        };

        assert_eq!(
            allowed_agent_outcomes(&active, "rev"),
            vec!["rework".to_string(), "success".to_string()]
        );
        assert_eq!(
            allowed_agent_outcomes(&active, "b2"),
            vec!["success".to_string(), "failure".to_string()]
        );

        // Удаление активного узла b1, смена типа b2 и изменение веток fan -> 409 с 3 ключами.
        let modified = PlanDefinition {
            start: "fan".to_string(),
            nodes: vec![
                PlanNode::ParallelFanout {
                    key: "fan".to_string(),
                    title: "Fan".to_string(),
                    branches: vec!["b2".to_string()],
                    max_attempts: None,
                    max_retries: None,
                },
                PlanNode::HumanApproval {
                    key: "b2".to_string(),
                    title: "B2".to_string(),
                    summary: None,
                    max_attempts: None,
                    max_retries: None,
                },
                agent_node("rev", "reviewer"),
            ],
            edges: vec![],
            limits: PlanLimits::default(),
        };
        let err = validate_plan_change(
            &active,
            &modified,
            &["fan".to_string(), "b1".to_string(), "b2".to_string()],
        )
        .unwrap_err();
        assert_eq!(err.status.as_u16(), 409);
        assert_eq!(err.code, ERROR_PLAN_CHANGE_CONFLICT);
        assert_eq!(
            err.details["conflicting_node_keys"],
            json!(["b1", "b2", "fan"])
        );

        // Совместимое изменение неактивного узла `rev` разрешено.
        assert!(validate_plan_change(&active, &active, &["b1".to_string()]).is_ok());
    }

    #[test]
    fn validates_duplicate_keys_bad_regex_invalid_start_plan_too_large_and_rework_cycles() {
        let settings = Settings::default();
        let roles = default_roles();

        // Дубликаты ключей, невалидный regex ключа, несуществующий start и превышение max_nodes.
        let mut many_nodes = vec![
            agent_node("dup", "engineer"),
            agent_node("dup", "engineer"),
            agent_node("Bad-Key", "engineer"),
            agent_node("1numeric", "engineer"),
        ];
        for i in 0..settings.workflow_max_nodes {
            many_nodes.push(agent_node(&format!("n_{i}"), "engineer"));
        }
        let oversized = PlanDefinition {
            start: "missing_start".to_string(),
            nodes: many_nodes,
            edges: vec![],
            limits: PlanLimits::default(),
        };
        let problems = validate_plan_definition(&oversized, &roles, false, &settings);
        let codes: HashSet<&str> = problems.iter().map(|p| p.code.as_str()).collect();
        assert!(
            codes.contains(PROBLEM_DUPLICATE_NODE_KEY),
            "codes={codes:?}"
        );
        assert!(codes.contains(PROBLEM_INVALID_STRUCTURE), "codes={codes:?}");
        assert!(
            codes.contains(PROBLEM_INVALID_START_NODE),
            "codes={codes:?}"
        );
        assert!(codes.contains(PROBLEM_PLAN_TOO_LARGE), "codes={codes:?}");

        // Циклы с `human_reject` и `conflict` разрешены, а `human_approval` опционален в v2.
        for cond in [EdgeCondition::HumanReject, EdgeCondition::Conflict] {
            let plan = PlanDefinition {
                start: "dev".to_string(),
                nodes: vec![
                    agent_node("dev", "engineer"),
                    agent_node("check", "reviewer"),
                ],
                edges: vec![
                    PlanEdge {
                        from_key: "dev".to_string(),
                        to_key: "check".to_string(),
                        condition: EdgeCondition::Success,
                    },
                    PlanEdge {
                        from_key: "check".to_string(),
                        to_key: "dev".to_string(),
                        condition: cond,
                    },
                ],
                limits: PlanLimits::default(),
            };
            let p = validate_plan_definition(&plan, &roles, false, &settings);
            assert!(p.is_empty(), "cond={cond:?} unexpected problems: {p:?}");
        }
    }
}
