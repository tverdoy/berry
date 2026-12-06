"""Передача задачи между ролями: схемы контрактов, валидация payload и вход шага (D7).

Проверяется чистая часть слоя handoff: JSON Schema каждого контракта совпадает с его
payload-моделью, валидация принимает payload по схеме и отклоняет расхождения с кодами
`handoff_not_allowed` и `invalid_handoff_payload`, а вход шага разделяется на сводку
и payload.
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from app.office.contracts import (
    ERROR_HANDOFF_NOT_ALLOWED,
    ERROR_INVALID_HANDOFF_PAYLOAD,
)
from app.office.handoff import (
    HANDOFF_SUMMARY_KEY,
    split_handoff_input,
    validate_handoff_payload,
)
from app.office.roles import (
    ROLE_ANALYST,
    ROLE_CEO,
    ROLE_DEVELOPER,
    ROLE_TEAM_LEAD,
    ROLE_TESTER,
    all_handoff_payload_schemas,
    handoff_contract,
    handoff_payload_schema,
)
from app.office.tasks import OfficeValidationError, office_code_of

# Минимальный валидный payload каждого контракта каталога.
CONTRACT_SAMPLES: dict[tuple[str, str], dict[str, Any]] = {
    (ROLE_CEO, ROLE_TEAM_LEAD): {"goal": "Собрать спецификацию"},
    (ROLE_TEAM_LEAD, ROLE_ANALYST): {"goal": "Разобрать требования"},
    (ROLE_TEAM_LEAD, ROLE_DEVELOPER): {"goal": "Реализовать сервис"},
    (ROLE_TEAM_LEAD, ROLE_TESTER): {"goal": "Проверить сервис"},
    (ROLE_ANALYST, ROLE_DEVELOPER): {"goal": "Реализовать по спецификации"},
    (ROLE_ANALYST, ROLE_TEAM_LEAD): {"findings": "Требования разобраны"},
    (ROLE_DEVELOPER, ROLE_TESTER): {"summary": "Изменения внесены"},
    (ROLE_DEVELOPER, ROLE_ANALYST): {"question": "Нужно уточнить требование"},
    (ROLE_TESTER, ROLE_DEVELOPER): {"summary": "Найден дефект"},
    (ROLE_TESTER, ROLE_TEAM_LEAD): {"summary": "Проверка пройдена", "verdict": "passed"},
}

CONTRACT_PAIRS = list(CONTRACT_SAMPLES)


def _required_fields(from_role: str, to_role: str) -> list[str]:
    """Обязательные поля контракта."""

    contract = handoff_contract(from_role, to_role)
    assert contract is not None
    return [
        name for name, field in contract.payload_model.model_fields.items() if field.is_required()
    ]


def test_catalog_contracts_match_samples() -> None:
    """Набор контрактов каталога совпадает с набором проверяемых примеров."""

    assert set(all_handoff_payload_schemas()) == set(CONTRACT_SAMPLES)


@pytest.mark.parametrize(("from_role", "to_role"), CONTRACT_PAIRS)
def test_contract_schema_matches_payload_model(from_role: str, to_role: str) -> None:
    """JSON Schema контракта описывает поля его payload-модели (D2)."""

    schema = handoff_payload_schema(from_role, to_role)
    assert schema is not None
    contract = handoff_contract(from_role, to_role)
    assert contract is not None
    model = contract.payload_model

    assert schema == contract.json_schema()
    assert schema["type"] == "object"
    assert set(schema["properties"]) == set(model.model_fields)
    required = set(schema.get("required", ()))
    expected = {name for name, field in model.model_fields.items() if field.is_required()}
    assert required == expected
    # Лишние поля запрещены контрактом: модель их отклоняет.
    assert schema.get("additionalProperties") is False


@pytest.mark.parametrize(("from_role", "to_role"), CONTRACT_PAIRS)
def test_validate_handoff_payload_accepts_sample(from_role: str, to_role: str) -> None:
    """Payload по схеме принимается и нормализуется: значения по умолчанию проставлены."""

    normalized = validate_handoff_payload(
        from_role=from_role, to_role=to_role, payload=CONTRACT_SAMPLES[(from_role, to_role)]
    )

    for name in _required_fields(from_role, to_role):
        assert normalized[name] == CONTRACT_SAMPLES[(from_role, to_role)][name]
    contract = handoff_contract(from_role, to_role)
    assert contract is not None
    # Нормализованный payload содержит все поля модели, включая необязательные.
    assert set(normalized) == set(contract.payload_model.model_fields)


@pytest.mark.parametrize(("from_role", "to_role"), CONTRACT_PAIRS)
def test_validate_handoff_payload_rejects_missing_field(from_role: str, to_role: str) -> None:
    """Без обязательного поля payload — ошибка `invalid_handoff_payload` (D7)."""

    payload = dict(CONTRACT_SAMPLES[(from_role, to_role)])
    payload.pop(_required_fields(from_role, to_role)[0])

    with pytest.raises(OfficeValidationError) as excinfo:
        validate_handoff_payload(from_role=from_role, to_role=to_role, payload=payload)

    assert office_code_of(excinfo.value) == ERROR_INVALID_HANDOFF_PAYLOAD
    assert excinfo.value.status_code == 400


@pytest.mark.parametrize(("from_role", "to_role"), CONTRACT_PAIRS)
def test_validate_handoff_payload_rejects_extra_field(from_role: str, to_role: str) -> None:
    """Лишнее поле payload — ошибка `invalid_handoff_payload`: контракт его запрещает."""

    payload = {**CONTRACT_SAMPLES[(from_role, to_role)], "unknown_field": "значение"}

    with pytest.raises(OfficeValidationError) as excinfo:
        validate_handoff_payload(from_role=from_role, to_role=to_role, payload=payload)

    assert office_code_of(excinfo.value) == ERROR_INVALID_HANDOFF_PAYLOAD


def test_validate_handoff_payload_rejects_non_object_payload() -> None:
    """Payload пришёл не объектом — ошибка `invalid_handoff_payload` (D7)."""

    with pytest.raises(OfficeValidationError) as excinfo:
        validate_handoff_payload(
            from_role=ROLE_CEO, to_role=ROLE_TEAM_LEAD, payload=cast(Any, ["не объект"])
        )

    assert office_code_of(excinfo.value) == ERROR_INVALID_HANDOFF_PAYLOAD


def test_validate_handoff_payload_rejects_empty_required_value() -> None:
    """Пустое обязательное поле — ошибка `invalid_handoff_payload` (min_length)."""

    with pytest.raises(OfficeValidationError) as excinfo:
        validate_handoff_payload(from_role=ROLE_CEO, to_role=ROLE_TEAM_LEAD, payload={"goal": ""})

    assert office_code_of(excinfo.value) == ERROR_INVALID_HANDOFF_PAYLOAD


@pytest.mark.parametrize(
    ("from_role", "to_role"),
    [
        (ROLE_CEO, ROLE_DEVELOPER),
        (ROLE_CEO, ROLE_TESTER),
        (ROLE_ANALYST, ROLE_TESTER),
        (ROLE_DEVELOPER, ROLE_TEAM_LEAD),
        (ROLE_TESTER, ROLE_CEO),
    ],
)
def test_validate_handoff_payload_rejects_not_allowed_recipient(
    from_role: str, to_role: str
) -> None:
    """Получатель вне списка роли — ошибка `handoff_not_allowed` (D7)."""

    assert handoff_contract(from_role, to_role) is None

    with pytest.raises(OfficeValidationError) as excinfo:
        validate_handoff_payload(from_role=from_role, to_role=to_role, payload={"goal": "Цель"})

    assert office_code_of(excinfo.value) == ERROR_HANDOFF_NOT_ALLOWED
    assert excinfo.value.status_code == 400


@pytest.mark.parametrize(
    ("from_role", "to_role"),
    [("not_a_role", ROLE_TEAM_LEAD), (ROLE_CEO, "not_a_role")],
)
def test_validate_handoff_payload_rejects_unknown_role(from_role: str, to_role: str) -> None:
    """Роли вне каталога — ошибка `handoff_not_allowed`: контракта нет."""

    with pytest.raises(OfficeValidationError) as excinfo:
        validate_handoff_payload(from_role=from_role, to_role=to_role, payload={"goal": "Цель"})

    assert office_code_of(excinfo.value) == ERROR_HANDOFF_NOT_ALLOWED


def test_split_handoff_input_separates_summary() -> None:
    """Вход шага разделяется на сводку и payload (D7)."""

    summary, payload = split_handoff_input(
        {"goal": "Цель", "context": "Контекст", HANDOFF_SUMMARY_KEY: "Сводка"}
    )

    assert summary == "Сводка"
    assert payload == {"goal": "Цель", "context": "Контекст"}
    assert HANDOFF_SUMMARY_KEY not in payload


def test_split_handoff_input_without_summary() -> None:
    """Без сводки вход даёт пустую сводку и payload без зарезервированного ключа."""

    assert split_handoff_input(None) == ("", {})
    assert split_handoff_input({"goal": "Цель"}) == ("", {"goal": "Цель"})
