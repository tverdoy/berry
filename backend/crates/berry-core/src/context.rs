//! Контекст выполнения запроса (`correlation_id`, `workspace_id`, `actor`, `trace_id`).

use std::future::Future;

use serde::{Deserialize, Serialize};
use uuid::Uuid;

/// Тип инициатора операции в журнале событий и логах.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ActorType {
    User,
    Agent,
    System,
}

impl ActorType {
    /// Возвращает строковое представление типа актора для PostgreSQL.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::User => "user",
            Self::Agent => "agent",
            Self::System => "system",
        }
    }
}

/// Инициатор операции.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Actor {
    #[serde(rename = "type")]
    pub actor_type: ActorType,
    pub id: String,
}

impl Actor {
    /// Создаёт пользовательского актора.
    pub fn user(id: impl Into<String>) -> Self {
        Self {
            actor_type: ActorType::User,
            id: id.into(),
        }
    }

    /// Создаёт агентного актора.
    pub fn agent(id: impl Into<String>) -> Self {
        Self {
            actor_type: ActorType::Agent,
            id: id.into(),
        }
    }

    /// Создаёт системного актора.
    pub fn system(id: impl Into<String>) -> Self {
        Self {
            actor_type: ActorType::System,
            id: id.into(),
        }
    }
}

/// Контекст сквозной трассировки HTTP-запроса или фоновой задачи.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RequestContext {
    pub correlation_id: String,
    pub workspace_id: Option<Uuid>,
    pub actor: Actor,
    pub trace_id: Option<String>,
}

impl RequestContext {
    /// Создаёт новый контекст с системным актором по умолчанию.
    pub fn new(correlation_id: impl Into<String>) -> Self {
        Self {
            correlation_id: correlation_id.into(),
            workspace_id: None,
            actor: Actor::system("system"),
            trace_id: None,
        }
    }

    /// Создаёт контекст со свежим UUIDv4 `correlation_id`.
    pub fn fresh(actor: Actor, workspace_id: Option<Uuid>) -> Self {
        Self {
            correlation_id: Uuid::new_v4().to_string(),
            workspace_id,
            actor,
            trace_id: None,
        }
    }

    /// Возвращает копию контекста с привязанным `workspace_id`.
    pub fn with_workspace(mut self, workspace_id: Uuid) -> Self {
        self.workspace_id = Some(workspace_id);
        self
    }

    /// Возвращает копию контекста с указанным актором.
    pub fn with_actor(mut self, actor: Actor) -> Self {
        self.actor = actor;
        self
    }
}

tokio::task_local! {
    static REQUEST_CONTEXT: RequestContext;
}

/// Выполняет асинхронный блок в области действия заданного `RequestContext`.
pub async fn with_context<F, T>(ctx: RequestContext, fut: F) -> T
where
    F: Future<Output = T>,
{
    REQUEST_CONTEXT.scope(ctx, fut).await
}

/// Возвращает текущий `RequestContext`, если задача выполняется внутри `with_context`.
pub fn current_context() -> Option<RequestContext> {
    REQUEST_CONTEXT.try_with(Clone::clone).ok()
}

/// Валидирует входящий заголовок `X-Correlation-ID` (печатаемые ASCII 32..=126, <= 64 символа).
/// При невалидном значении генерирует свежий UUIDv4.
pub fn sanitize_correlation_id(raw: Option<&str>) -> String {
    if let Some(candidate) = raw.map(str::trim)
        && !candidate.is_empty()
        && candidate.len() <= 64
        && candidate.bytes().all(|b| (32..=126).contains(&b))
    {
        return candidate.to_string();
    }
    Uuid::new_v4().to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitize_correlation_id_rules() {
        assert_eq!(sanitize_correlation_id(Some("req-123_abc")), "req-123_abc");
        let generated = sanitize_correlation_id(Some("bad\nheader"));
        assert!(Uuid::parse_str(&generated).is_ok());
        let too_long = "a".repeat(65);
        assert!(Uuid::parse_str(&sanitize_correlation_id(Some(&too_long))).is_ok());
        assert!(Uuid::parse_str(&sanitize_correlation_id(None)).is_ok());
    }
}
