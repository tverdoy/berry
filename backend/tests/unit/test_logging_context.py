"""Unit-тесты структурных логов: контекст выполнения и редакция секретов."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.core.context import Actor, context_scope
from app.core.logging import clear_log_buffer, get_logger, log_records
from app.core.redaction import MASK


@pytest.fixture(autouse=True)
def clean_buffer() -> Iterator[None]:
    clear_log_buffer()
    yield
    clear_log_buffer()


def test_every_record_contains_context_fields() -> None:
    log = get_logger("test.context")

    with context_scope(
        correlation_id="corr-1",
        workspace_id="ws-1",
        actor=Actor(type="user", id="user-1"),
    ):
        log.info("first")
        log.warning("second", extra="value")

    records = log_records("corr-1")
    assert [record["event"] for record in records] == ["first", "second"]
    for record in records:
        assert record["correlation_id"] == "corr-1"
        assert record["workspace_id"] == "ws-1"
        assert record["actor_type"] == "user"
        assert record["actor_id"] == "user-1"
        assert record["level"] in {"info", "warning"}
        assert "timestamp" in record


def test_records_of_different_requests_do_not_mix() -> None:
    log = get_logger("test.context")

    with context_scope(correlation_id="corr-a"):
        log.info("a")
    with context_scope(correlation_id="corr-b"):
        log.info("b")

    assert [record["event"] for record in log_records("corr-a")] == ["a"]
    assert [record["event"] for record in log_records("corr-b")] == ["b"]


def test_secrets_are_masked_in_logs() -> None:
    log = get_logger("test.redaction")

    with context_scope(correlation_id="corr-secret"):
        log.info(
            "auth",
            password="correct-horse-battery",
            token="ber_pat_abcdefghijklmnopqrst",
            api_key="sk-abcdefghijklmnopqrst",
            authorization="Bearer abcdefghijklmnopqrst",
            nested={"private_key": "-----BEGIN RSA PRIVATE KEY-----", "safe": "value"},
            safe_field="visible",
        )

    (record,) = log_records("corr-secret")
    assert record["password"] == MASK
    assert record["token"] == MASK
    assert record["api_key"] == MASK
    assert record["authorization"] == MASK
    assert record["nested"]["private_key"] == MASK
    assert record["nested"]["safe"] == "value"
    assert record["safe_field"] == "visible"
    assert "correct-horse-battery" not in str(record)
    assert "sk-abcdefghijklmnopqrst" not in str(record)


def test_buffer_keeps_stdlib_records_serializable() -> None:
    """Записи stdlib-логгеров не должны содержать служебный LogRecord."""

    import json
    import logging as stdlib_logging

    with context_scope(correlation_id="corr-stdlib"):
        stdlib_logging.getLogger("foreign.logger").warning("foreign message")

    records = log_records("corr-stdlib")
    assert records
    assert all("_record" not in record for record in records)
    json.dumps(records)


def test_value_that_looks_like_a_secret_is_masked() -> None:
    log = get_logger("test.redaction")

    with context_scope(correlation_id="corr-stdlib"):
        log.info("before foreign record")

    with context_scope(correlation_id="corr-value"):
        log.info("provider", note="sk-abcdefghijklmnopqrst", other="обычный текст")

    (record,) = log_records("corr-value")
    assert record["note"] == MASK
    assert record["other"] == "обычный текст"


@pytest.mark.parametrize(
    "proxy_url",
    [
        "http://proxy-user:proxy-secret-pass@proxy.example.com:8080",
        "https://proxy-user:proxy-secret-pass@proxy.example.com:8443",
        "socks5://proxy-user:proxy-secret-pass@127.0.0.1:1080",
        "socks5h://proxy-user:proxy-secret-pass@10.0.0.2:1080",
    ],
)
def test_proxy_url_credentials_are_masked_in_logs(proxy_url: str) -> None:
    log = get_logger("test.redaction")

    with context_scope(correlation_id="corr-proxy"):
        log.warning("proxy_failed", detail=f"cannot connect via {proxy_url}")

    (record,) = log_records("corr-proxy")
    assert "proxy-secret-pass" not in str(record)
    assert "proxy-user" not in str(record)
    assert MASK in str(record["detail"])
