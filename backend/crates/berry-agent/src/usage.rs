//! Учёт использования моделей: точная `Decimal`-тарификация, запись `agent_usage` и итоги.
//!
//! Стоимость рассчитывается по ценам модели за миллион токенов с округлением до 6 знаков
//! (`ROUND_HALF_UP` / `MidpointAwayFromZero`). `input_tokens` включает `cached_tokens` и
//! `cache_creation_tokens`, а `output_tokens` включает `reasoning_tokens` — двойное
//! списание исключено.

use std::collections::BTreeMap;

use berry_core::{AppError, Result};
use berry_events::{PublishInput, publish_event};
use chrono::Utc;
use rust_decimal::{Decimal, RoundingStrategy};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::PgConnection;
use uuid::Uuid;

use crate::adapters::TokenUsage;
use crate::models::{
    AgentSession, AgentTurn, AgentUsage, EVENT_AGENT_USAGE_RECORDED, ProviderModel, SessionTotals,
    USAGE_PURPOSES,
};
use crate::tool_contract::TurnRuntimeHooks;

/// Знаменатель цены модели (цена задаётся за 1 000 000 токенов).
pub const TOKENS_PER_PRICE_UNIT: i64 = 1_000_000;
/// Точность квантования стоимости в USD (6 знаков после запятой).
pub const COST_SCALE: u32 = 6;

/// Рассчитанная стоимость одного вызова модели.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Cost {
    pub amount: Decimal,
    pub currency: String,
}

/// Точная агрегация токенов и стоимостей всех вызовов одного хода (включая саб-агентов).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct TurnUsageTotals {
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cached_tokens: i64,
    pub cache_creation_tokens: i64,
    pub reasoning_tokens: i64,
    pub costs: BTreeMap<String, Decimal>,
}

/// Входные параметры записи расхода одного вызова модели.
#[derive(Debug, Clone)]
pub struct RecordUsageInput<'a> {
    pub agent_session: &'a AgentSession,
    pub turn: Option<&'a AgentTurn>,
    pub model: &'a ProviderModel,
    pub provider_type: &'a str,
    pub usage: TokenUsage,
    pub purpose: &'a str,
    pub served_model: Option<&'a str>,
    pub subagent_session_id: Option<Uuid>,
}

/// Квантует `Decimal` до ровно 6 знаков после запятой по правилу `ROUND_HALF_UP`.
pub fn quantize_cost(value: Decimal) -> Decimal {
    let mut rounded =
        value.round_dp_with_strategy(COST_SCALE, RoundingStrategy::MidpointAwayFromZero);
    if rounded.scale() < COST_SCALE {
        rounded.rescale(COST_SCALE);
    }
    rounded
}

/// Вычисляет точную стоимость вызова в `Decimal` по ценам модели без двойной тарификации.
///
/// Возвращает `None`, если у модели не заданы `input_price_per_million` или `output_price_per_million`.
pub fn calculate_cost(model: &ProviderModel, usage: &TokenUsage) -> Option<Cost> {
    let input_price = model.input_price_per_million?;
    let output_price = model.output_price_per_million?;

    let cached_price = model.cached_price_per_million.unwrap_or(input_price);
    let cache_creation_price = model
        .cache_creation_price_per_million
        .unwrap_or(input_price);
    let reasoning_price = model.reasoning_price_per_million.unwrap_or(output_price);

    let total_input = i64::from(usage.input_tokens.max(0));
    let cached_read = i64::from(usage.cached_tokens.max(0)).min(total_input);
    let remaining_input = (total_input - cached_read).max(0);
    let cache_create = i64::from(usage.cache_creation_tokens.max(0)).min(remaining_input);
    let fresh_input = (remaining_input - cache_create).max(0);

    let total_output = i64::from(usage.output_tokens.max(0));
    let reasoning = i64::from(usage.reasoning_tokens.max(0)).min(total_output);
    let regular_output = (total_output - reasoning).max(0);

    let numerator = Decimal::from(fresh_input) * input_price
        + Decimal::from(cached_read) * cached_price
        + Decimal::from(cache_create) * cache_creation_price
        + Decimal::from(regular_output) * output_price
        + Decimal::from(reasoning) * reasoning_price;
    let total = numerator / Decimal::from(TOKENS_PER_PRICE_UNIT);

    Some(Cost {
        amount: quantize_cost(total),
        currency: model.currency.clone(),
    })
}

/// Сохраняет запись `agent_usage`, вызывает хук `on_usage_recorded` и публикует `agent.usage_recorded`
/// в одной транзакции.
pub async fn record_usage(
    conn: &mut PgConnection,
    input: &RecordUsageInput<'_>,
    hooks: Option<&dyn TurnRuntimeHooks>,
) -> Result<AgentUsage> {
    if !USAGE_PURPOSES.contains(&input.purpose) {
        return Err(AppError::validation(format!(
            "Недопустимое назначение использования: {}",
            input.purpose
        )));
    }

    let cost = calculate_cost(input.model, &input.usage);
    let id = Uuid::new_v4();
    let now = Utc::now();
    let turn_id = input.turn.map(|t| t.id);

    let row: AgentUsage = sqlx::query_as(
        "INSERT INTO agent_usage ( \
            id, session_id, turn_id, model_id, provider_type, model_identifier, \
            served_model_identifier, input_tokens, output_tokens, cached_tokens, \
            cache_creation_tokens, reasoning_tokens, cost, currency, purpose, \
            subagent_session_id, created_at \
         ) \
         VALUES ( \
            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17 \
         ) \
         RETURNING id, session_id, turn_id, model_id, provider_type, model_identifier, \
                   served_model_identifier, input_tokens, output_tokens, cached_tokens, \
                   cache_creation_tokens, reasoning_tokens, cost, currency, purpose, \
                   subagent_session_id, created_at",
    )
    .bind(id)
    .bind(input.agent_session.id)
    .bind(turn_id)
    .bind(input.model.id)
    .bind(input.provider_type)
    .bind(&input.model.model_id)
    .bind(input.served_model)
    .bind(input.usage.input_tokens)
    .bind(input.usage.output_tokens)
    .bind(input.usage.cached_tokens)
    .bind(input.usage.cache_creation_tokens)
    .bind(input.usage.reasoning_tokens)
    .bind(cost.as_ref().map(|c| c.amount))
    .bind(cost.as_ref().map(|c| c.currency.as_str()))
    .bind(input.purpose)
    .bind(input.subagent_session_id)
    .bind(now)
    .fetch_one(&mut *conn)
    .await?;

    if let Some(h) = hooks {
        h.on_usage_recorded(conn, input.agent_session, input.turn, &row)
            .await?;
    }

    let payload = json!({
        "entity_type": "agent_usage",
        "entity_id": row.id.to_string(),
        "session_id": input.agent_session.id.to_string(),
        "turn_id": turn_id.map(|id| id.to_string()),
        "model_id": input.model.id.to_string(),
        "provider_type": input.provider_type,
        "model_identifier": input.model.model_id,
        "served_model_identifier": input.served_model,
        "input_tokens": input.usage.input_tokens,
        "output_tokens": input.usage.output_tokens,
        "cached_tokens": input.usage.cached_tokens,
        "cache_creation_tokens": input.usage.cache_creation_tokens,
        "reasoning_tokens": input.usage.reasoning_tokens,
        "cost": cost.as_ref().map(|c| c.amount.to_string()),
        "currency": cost.as_ref().map(|c| c.currency.as_str()),
        "purpose": input.purpose,
    });

    let event_input = PublishInput::new(
        EVENT_AGENT_USAGE_RECORDED,
        format!("agent_usage:{}:recorded", row.id),
        payload,
    )
    .with_workspace_id(input.agent_session.workspace_id)
    .with_project_id(input.agent_session.project_id)
    .with_task_id_opt(input.agent_session.task_id);

    let _ = publish_event(conn, &event_input).await?;
    Ok(row)
}

/// Возвращает суммарные токены и точные десятичные стоимости по всем записям `agent_usage` сессии.
pub async fn get_session_totals(
    conn: &mut PgConnection,
    session_id: Uuid,
) -> Result<SessionTotals> {
    let (input_tokens, output_tokens, cached_tokens, cache_creation_tokens, reasoning_tokens): (
        i64,
        i64,
        i64,
        i64,
        i64,
    ) = sqlx::query_as(
        "SELECT COALESCE(SUM(input_tokens), 0)::bigint, \
                COALESCE(SUM(output_tokens), 0)::bigint, \
                COALESCE(SUM(cached_tokens), 0)::bigint, \
                COALESCE(SUM(cache_creation_tokens), 0)::bigint, \
                COALESCE(SUM(reasoning_tokens), 0)::bigint \
         FROM agent_usage \
         WHERE session_id = $1",
    )
    .bind(session_id)
    .fetch_one(&mut *conn)
    .await?;

    let cost_rows: Vec<(String, Decimal)> = sqlx::query_as(
        "SELECT currency, SUM(cost) \
         FROM agent_usage \
         WHERE session_id = $1 AND cost IS NOT NULL AND currency IS NOT NULL \
         GROUP BY currency",
    )
    .bind(session_id)
    .fetch_all(&mut *conn)
    .await?;

    let mut costs = BTreeMap::new();
    for (currency, total) in cost_rows {
        costs.insert(currency, quantize_cost(total));
    }

    Ok(SessionTotals {
        input_tokens,
        output_tokens,
        cached_tokens,
        cache_creation_tokens,
        reasoning_tokens,
        costs,
    })
}

/// Возвращает суммарные токены и стоимости по всем вызовам одного хода (включая саб-агентов).
pub async fn get_turn_usage_totals(
    conn: &mut PgConnection,
    turn_id: Uuid,
) -> Result<TurnUsageTotals> {
    let (input_tokens, output_tokens, cached_tokens, cache_creation_tokens, reasoning_tokens): (
        i64,
        i64,
        i64,
        i64,
        i64,
    ) = sqlx::query_as(
        "SELECT COALESCE(SUM(input_tokens), 0)::bigint, \
                COALESCE(SUM(output_tokens), 0)::bigint, \
                COALESCE(SUM(cached_tokens), 0)::bigint, \
                COALESCE(SUM(cache_creation_tokens), 0)::bigint, \
                COALESCE(SUM(reasoning_tokens), 0)::bigint \
         FROM agent_usage \
         WHERE turn_id = $1",
    )
    .bind(turn_id)
    .fetch_one(&mut *conn)
    .await?;

    let cost_rows: Vec<(String, Decimal)> = sqlx::query_as(
        "SELECT currency, SUM(cost) \
         FROM agent_usage \
         WHERE turn_id = $1 AND cost IS NOT NULL AND currency IS NOT NULL \
         GROUP BY currency",
    )
    .bind(turn_id)
    .fetch_all(&mut *conn)
    .await?;

    let mut costs = BTreeMap::new();
    for (currency, total) in cost_rows {
        costs.insert(currency, quantize_cost(total));
    }

    Ok(TurnUsageTotals {
        input_tokens,
        output_tokens,
        cached_tokens,
        cache_creation_tokens,
        reasoning_tokens,
        costs,
    })
}

/// Возвращает список записей `agent_usage` сессии в хронологическом порядке.
pub async fn list_session_usage(
    conn: &mut PgConnection,
    session_id: Uuid,
) -> Result<Vec<AgentUsage>> {
    let rows: Vec<AgentUsage> = sqlx::query_as(
        "SELECT id, session_id, turn_id, model_id, provider_type, model_identifier, \
                served_model_identifier, input_tokens, output_tokens, cached_tokens, \
                cache_creation_tokens, reasoning_tokens, cost, currency, purpose, \
                subagent_session_id, created_at \
         FROM agent_usage \
         WHERE session_id = $1 \
         ORDER BY created_at ASC, id ASC",
    )
    .bind(session_id)
    .fetch_all(&mut *conn)
    .await?;
    Ok(rows)
}

#[cfg(test)]
mod tests {
    use std::str::FromStr;

    use super::*;

    fn sample_model(
        input_p: Option<&str>,
        output_p: Option<&str>,
        cached_p: Option<&str>,
        cache_create_p: Option<&str>,
        reasoning_p: Option<&str>,
    ) -> ProviderModel {
        let now = Utc::now();
        ProviderModel {
            id: Uuid::new_v4(),
            provider_id: Uuid::new_v4(),
            model_id: "claude-sonnet".to_string(),
            display_name: "Claude Sonnet".to_string(),
            supports_streaming: true,
            supports_tools: true,
            supports_images: false,
            supports_prompt_caching: true,
            supports_extended_thinking: true,
            supports_stream_options: true,
            supports_temperature: true,
            max_tokens_param: "max_tokens".to_string(),
            context_window: 200_000,
            max_output_tokens: 8_192,
            input_price_per_million: input_p.map(|s| Decimal::from_str(s).unwrap()),
            output_price_per_million: output_p.map(|s| Decimal::from_str(s).unwrap()),
            cached_price_per_million: cached_p.map(|s| Decimal::from_str(s).unwrap()),
            cache_creation_price_per_million: cache_create_p.map(|s| Decimal::from_str(s).unwrap()),
            reasoning_price_per_million: reasoning_p.map(|s| Decimal::from_str(s).unwrap()),
            currency: "USD".to_string(),
            enabled: true,
            created_at: now,
            updated_at: now,
        }
    }

    #[test]
    fn calculate_cost_avoids_double_billing_and_rounds_half_up_to_6dp() {
        // Вход: 1000 всего = 300 cached + 200 cache_creation + 500 fresh.
        // Выход: 500 всего = 200 reasoning + 300 regular.
        // Цены ($/1M): input=3.0, cached=0.3, cache_creation=3.75, output=15.0, reasoning=20.0.
        // Сумма: (500*3 + 300*0.3 + 200*3.75 + 300*15 + 200*20) / 1_000_000
        //      = (1500 + 90 + 750 + 4500 + 4000) / 1_000_000 = 10840 / 1_000_000 = 0.010840.
        let model = sample_model(
            Some("3.0"),
            Some("15.0"),
            Some("0.3"),
            Some("3.75"),
            Some("20.0"),
        );
        let usage = TokenUsage {
            input_tokens: 1_000,
            output_tokens: 500,
            cached_tokens: 300,
            cache_creation_tokens: 200,
            reasoning_tokens: 200,
        };

        let cost = calculate_cost(&model, &usage).unwrap();
        assert_eq!(cost.currency, "USD");
        assert_eq!(cost.amount.to_string(), "0.010840");

        // Проверка ROUND_HALF_UP на 7-м знаке: 1 * 2.5 / 1_000_000 = 0.0000025 -> 0.000003.
        let half_up_model = sample_model(Some("2.5"), Some("0"), None, None, None);
        let half_up_usage = TokenUsage {
            input_tokens: 1,
            ..TokenUsage::default()
        };
        let rounded = calculate_cost(&half_up_model, &half_up_usage).unwrap();
        assert_eq!(rounded.amount.to_string(), "0.000003");

        // Если cached_tokens > input_tokens, не уходим в отрицательные значения.
        let clamped_usage = TokenUsage {
            input_tokens: 100,
            output_tokens: 50,
            cached_tokens: 500,
            cache_creation_tokens: 500,
            reasoning_tokens: 500,
        };
        let clamped = calculate_cost(&model, &clamped_usage).unwrap();
        // 100 * 0.3 + 50 * 20 = 30 + 1000 = 1030 / 1e6 = 0.001030
        assert_eq!(clamped.amount.to_string(), "0.001030");

        // Без цен — возвращается None.
        let no_price = sample_model(None, Some("15.0"), None, None, None);
        assert!(calculate_cost(&no_price, &usage).is_none());
    }
}
