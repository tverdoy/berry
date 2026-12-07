"""Сборка системного промпта роли: состав шага, пустой контекст и отсутствие секретов (D4).

Промпт хода роли состоит из инструкции роли, названия и описания задачи, входного handoff,
артефактов задачи и ответов на её вопросы. Значения секретов проекта в промпт не попадают.
"""

from __future__ import annotations

import pytest
from app.core.redaction import MASK
from app.office.prompts import (
    DESCRIPTION_LABEL,
    TASK_HEADING,
    ArtifactContext,
    HandoffInput,
    QuestionAnswer,
    build_role_system_prompt,
)
from app.office.roles import get_role

SECRET_TOKEN = "sk-abcdefghijklmnop1234"
SECRET_PAT_TOKEN = "ber_pat_abcdefghijklmnopqrst"
SECRET_GITHUB_TOKEN = "ghp_abcdefghijklmnopqrstuvwx"


def _role_instructions() -> str:
    role = get_role("developer")
    assert role is not None
    return role.instructions


def test_prompt_contains_role_instructions_and_task() -> None:
    """Промпт содержит инструкцию роли, название и описание задачи (D4)."""

    prompt = build_role_system_prompt(
        role="developer",
        task_title="Сделать вход",
        task_description="Ожидается форма логина и обработка ошибок.",
    )

    assert _role_instructions() in prompt
    assert "Сделать вход" in prompt
    assert "Ожидается форма логина и обработка ошибок." in prompt


def test_prompt_contains_input_handoff() -> None:
    """Промпт содержит входной handoff: роли, сводку и payload."""

    prompt = build_role_system_prompt(
        role="tester",
        task_title="Проверить вход",
        handoff=HandoffInput(
            from_role="developer",
            to_role="tester",
            summary="Изменения внесены",
            payload={"summary": "Изменения внесены", "changes": ["добавлен экран входа"]},
        ),
    )

    assert "developer" in prompt
    assert "tester" in prompt
    assert "Изменения внесены" in prompt
    assert "добавлен экран входа" in prompt


def test_prompt_contains_artifacts_and_answers() -> None:
    """Промпт содержит артефакты задачи и ответы на её вопросы."""

    prompt = build_role_system_prompt(
        role="analyst",
        task_title="Уточнить требования",
        artifacts=[
            ArtifactContext(kind="spec", title="Спецификация входа", content="Раздел 2"),
            ArtifactContext(kind="link", title="Макет", url="https://example.test/maket"),
        ],
        question_answers=[QuestionAnswer(question="Какой порт?", answer="Порт 8000")],
    )

    assert "Спецификация входа" in prompt
    assert "Раздел 2" in prompt
    assert "https://example.test/maket" in prompt
    assert "Какой порт?" in prompt
    assert "Порт 8000" in prompt


def test_empty_context_prompt_has_no_empty_sections() -> None:
    """Без handoff, артефактов и ответов в промпте остаются инструкция и название задачи."""

    prompt = build_role_system_prompt(role="ceo", task_title="Завести задачу")

    assert _role_instructions() not in prompt  # инструкция ceo отличается от developer
    assert "Завести задачу" in prompt
    assert "Описание:" not in prompt
    assert "Входной handoff" not in prompt
    assert "Артефакты задачи" not in prompt
    assert "Ответы на вопросы по задаче" not in prompt


def test_prompt_without_task_has_only_role_instructions() -> None:
    """Ход без задачи: в промпте инструкция роли и нет блока задачи (D4).

    Так собирается промпт основной сессии ассистента: задачи у неё нет.
    """

    prompt = build_role_system_prompt(role="ceo", task_title=None)

    assert "Ты — CEO команды" in prompt
    assert TASK_HEADING not in prompt
    assert DESCRIPTION_LABEL not in prompt


def test_prompt_does_not_contain_secret_values() -> None:
    """Значения секретов проекта в промпт не попадают (D4, D11)."""

    prompt = build_role_system_prompt(
        role="developer",
        task_title="Подключить провайдера",
        task_description=f"Ключ провайдера: {SECRET_TOKEN}",
        handoff=HandoffInput(
            from_role="team_lead",
            to_role="developer",
            payload={
                "goal": "Подключить провайдера",
                "api_key": SECRET_TOKEN,
                "notes": f"Токен доступа {SECRET_GITHUB_TOKEN}",
            },
        ),
        artifacts=[
            ArtifactContext(
                kind="report",
                title="Отчёт",
                content=f"Сессия {SECRET_PAT_TOKEN}",
            )
        ],
        question_answers=[QuestionAnswer(question="Ключ?", answer=f"Вот ключ {SECRET_TOKEN}")],
    )

    for secret in (SECRET_TOKEN, SECRET_PAT_TOKEN, SECRET_GITHUB_TOKEN):
        assert secret not in prompt, secret
    assert MASK in prompt


def test_unknown_role_is_rejected() -> None:
    """Промпт роли без роли в каталоге не собирается."""

    with pytest.raises(ValueError, match="Неизвестная роль"):
        build_role_system_prompt(role="marketing", task_title="Завести задачу")
