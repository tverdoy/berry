"""Идентификация и доступ: пользователи, сессии, приглашения, RBAC, personal access tokens."""

from app.identity.events import register_identity_events

register_identity_events()
