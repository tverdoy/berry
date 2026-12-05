"""Путь запроса не раскрывает секреты: редакция сегментов и label метрик."""

from __future__ import annotations

import uuid
from typing import cast

from app.api.middleware import UNMATCHED_ROUTE, _route_path
from app.core.redaction import MASK, redact_path
from starlette.types import Scope

TOKEN = "z2geUmjt5ku6N-j9enlb-yWOEYBDaDMNLdIEBLzqr7Q"


def test_invite_token_segment_is_masked() -> None:
    assert redact_path(f"/api/auth/invites/{TOKEN}") == f"/api/auth/invites/{MASK}"


def test_uuid_segments_stay_visible() -> None:
    value = str(uuid.uuid4())

    assert redact_path(f"/api/workspaces/{value}/members") == f"/api/workspaces/{value}/members"


def test_short_segments_are_unchanged() -> None:
    assert redact_path("/api/auth/login") == "/api/auth/login"


def test_unmatched_route_does_not_leak_raw_path() -> None:
    scope = cast(Scope, {"type": "http", "path": f"/api/does-not-exist/{TOKEN}"})

    assert _route_path(scope) == UNMATCHED_ROUTE


def test_matched_route_uses_template() -> None:
    scope = cast(
        Scope,
        {
            "type": "http",
            "path": f"/api/auth/invites/{TOKEN}",
            "route": type("_Route", (), {"path": "/api/auth/invites/{token}"})(),
        },
    )

    assert _route_path(scope) == "/api/auth/invites/{token}"
