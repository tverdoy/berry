"""CLI ротации и перешифрования секретов: `berry crypto rewrap`.

Переупаковывает зашифрованные секреты провайдеров моделей, репозиториев и MCP-серверов
на активный ключ `kid` из `BERRY_MASTER_KEYS` и формат v2 без простоя и без вывода
открытых значений.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from contextlib import suppress
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import ModelProvider
from app.agent.providers import provider_aad
from app.core.crypto import (
    Keyring,
    SecretDecryptionError,
    build_secret_aad,
    current_keyring,
    decrypt_secret,
    encrypt_secret,
    envelope_kid,
)
from app.core.db import session_scope
from app.tools.mcp.service import env_aad, headers_aad
from app.tools.models import McpServer, ProjectRepository
from app.tools.sandbox.git import repository_aad


@dataclass(slots=True)
class RewrapSummary:
    """Счётчики перешифрованных и пропущенных записей."""

    rewrapped: int = 0
    skipped: int = 0


async def rewrap_all_secrets(
    session: AsyncSession,
    *,
    keyring: Keyring | None = None,
    force: bool = False,
) -> RewrapSummary:
    """Перешифровывает все секреты в БД активным ключом связки."""

    ring = keyring if keyring is not None else current_keyring()
    summary = RewrapSummary()

    # 1. Ключи и опциональные прокси провайдеров моделей.
    providers = (await session.execute(select(ModelProvider))).scalars().all()
    for provider in providers:
        v2_aad = build_secret_aad(
            workspace_id=provider.workspace_id,
            project_id=None,
            entity_type="model_provider",
            entity_id=provider.id,
        )
        legacy_aad = provider_aad(provider.id)
        key_already_current = False
        if not force and envelope_kid(provider.encrypted_key) == ring.active_kid:
            with suppress(SecretDecryptionError):
                decrypt_secret(provider.encrypted_key, aad=v2_aad, keyring=ring)
                key_already_current = True
        if key_already_current:
            summary.skipped += 1
        else:
            plaintext = decrypt_secret(
                provider.encrypted_key,
                aad=v2_aad,
                legacy_v1_aad=legacy_aad,
                keyring=ring,
            )
            provider.encrypted_key = encrypt_secret(plaintext, aad=v2_aad, keyring=ring)
            summary.rewrapped += 1

        if not provider.encrypted_proxy_url:
            summary.skipped += 1
            continue
        proxy_aad = build_secret_aad(
            workspace_id=provider.workspace_id,
            project_id=None,
            entity_type="model_provider_proxy",
            entity_id=provider.id,
        )
        proxy_already_current = False
        if not force and envelope_kid(provider.encrypted_proxy_url) == ring.active_kid:
            with suppress(SecretDecryptionError):
                decrypt_secret(provider.encrypted_proxy_url, aad=proxy_aad, keyring=ring)
                proxy_already_current = True
        if proxy_already_current:
            summary.skipped += 1
            continue
        proxy_plaintext = decrypt_secret(
            provider.encrypted_proxy_url,
            aad=proxy_aad,
            keyring=ring,
        )
        provider.encrypted_proxy_url = encrypt_secret(proxy_plaintext, aad=proxy_aad, keyring=ring)
        summary.rewrapped += 1

    # 2. Токены репозиториев проектов.
    repos = (await session.execute(select(ProjectRepository))).scalars().all()
    for repo in repos:
        if not repo.encrypted_token:
            summary.skipped += 1
            continue
        aad = repository_aad(repo.id)
        if not force and envelope_kid(repo.encrypted_token) == ring.active_kid:
            with suppress(SecretDecryptionError):
                decrypt_secret(repo.encrypted_token, aad=aad, keyring=ring)
                summary.skipped += 1
                continue
        plaintext = decrypt_secret(repo.encrypted_token, aad=aad, keyring=ring)
        repo.encrypted_token = encrypt_secret(plaintext, aad=aad, keyring=ring)
        summary.rewrapped += 1

    # 3. Заголовки и env MCP-серверов.
    servers = (await session.execute(select(McpServer))).scalars().all()
    for server in servers:
        for field_name, aad_fn in (
            ("encrypted_headers", headers_aad),
            ("encrypted_env", env_aad),
        ):
            envelope = getattr(server, field_name)
            if not envelope:
                summary.skipped += 1
                continue
            aad = aad_fn(server.id)
            if not force and envelope_kid(envelope) == ring.active_kid:
                with suppress(SecretDecryptionError):
                    decrypt_secret(envelope, aad=aad, keyring=ring)
                    summary.skipped += 1
                    continue
            plaintext = decrypt_secret(envelope, aad=aad, keyring=ring)
            setattr(server, field_name, encrypt_secret(plaintext, aad=aad, keyring=ring))
            summary.rewrapped += 1

    await session.flush()
    return summary


async def _run_rewrap(*, force: bool) -> int:
    async with session_scope() as session:
        summary = await rewrap_all_secrets(session, force=force)
    print(f"rewrap завершён: перешифровано={summary.rewrapped}, пропущено={summary.skipped}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="berry crypto", description="Управление ключами шифрования"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    rewrap_parser = sub.add_parser("rewrap", help="Перешифровать секреты на активный ключ")
    rewrap_parser.add_argument(
        "--force", action="store_true", help="Перешифровать даже актуальные записи"
    )
    args = parser.parse_args(argv)
    if args.command == "rewrap":
        return asyncio.run(_run_rewrap(force=bool(args.force)))
    return 2


if __name__ == "__main__":
    sys.exit(main())
