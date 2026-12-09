"""Envelope-шифрование секретов at rest: формат v2 с ротацией ключей (`kid`) и совместимостью v1.

Формат v2: `v2.<kid>.<dek_nonce>.<wrapped_dek>.<data_nonce>.<ciphertext>`.
У каждого секрета свой 256-битный ключ данных (DEK), завёрнутый активным мастер-ключом
из `BERRY_MASTER_KEYS` (или legacy `BERRY_MASTER_KEY` с `kid="default"`).

При расшифровке поддерживаются оба формата:
- `v2.<kid>...` — выбирает мастер-ключ по `kid` и проверяет v2 AAD;
- `v1.<...>` — проверяет переданный `aad`, а при необходимости `legacy_v1_aad`,
  перебирая ключи связки, чтобы существующие секреты продолжали работать до `rewrap`.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import uuid
from dataclasses import dataclass
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import ConfigurationError, get_settings
from app.core.errors import AppError

ENVELOPE_VERSION_V1: Final = "v1"
ENVELOPE_VERSION_V2: Final = "v2"
ENVELOPE_VERSION: Final = ENVELOPE_VERSION_V2
DEFAULT_KID: Final = "default"
KEY_BYTES: Final = 32
NONCE_BYTES: Final = 12

_SEPARATOR: Final = "."
_DEK_AAD_PREFIX: Final = b"berry:dek:"
_DATA_AAD_PREFIX: Final = b"berry:data:"
_MASK_FILL: Final = "*" * 8
_KID_PATTERN: Final = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_URLSAFE_B64_PATTERN: Final = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")


class SecretDecryptionError(AppError):
    """Секрет не расшифрован: неверный мастер-ключ, чужой AAD или повреждённый конверт."""

    status_code = 500
    code = "secret_decryption_failed"
    message = "Не удалось расшифровать секрет"


@dataclass(frozen=True, slots=True)
class Keyring:
    """Связка мастер-ключей: активный `kid` и словарь `kid -> 32-byte key`."""

    active_kid: str
    keys: dict[str, bytes]

    @property
    def active_key(self) -> bytes:
        return self.keys[self.active_kid]


def build_secret_aad(
    *,
    workspace_id: uuid.UUID | str,
    project_id: uuid.UUID | str | None,
    entity_type: str,
    entity_id: uuid.UUID | str,
) -> str:
    """Формирует структурированный v2 AAD с привязкой к workspace, проекту и сущности."""

    project_part = str(project_id) if project_id is not None else "-"
    return f"ws:{workspace_id}|proj:{project_part}|{entity_type}:{entity_id}"


def parse_master_key(raw: str) -> bytes:
    """Приводит мастер-ключ из окружения к 32 байтам: hex или строгий url-safe base64."""

    candidate = raw.strip()
    if not candidate:
        raise ConfigurationError("BERRY_MASTER_KEY не должен быть пустым")
    for decode in (_decode_hex, _decode_base64):
        try:
            key = decode(candidate)
        except ValueError:
            continue
        if len(key) == KEY_BYTES:
            return key
    raise ConfigurationError(
        "BERRY_MASTER_KEY должен содержать 32 байта в hex или base64 (url-safe)"
    )


def parse_master_keys(raw: str) -> Keyring:
    """Разбирает связку `BERRY_MASTER_KEYS` вида `k2:<key>,k1:<key>`.

    Первый ключ в списке считается активным для шифрования новых секретов.
    """

    entries = [part.strip() for part in raw.split(",") if part.strip()]
    if not entries:
        raise ConfigurationError("BERRY_MASTER_KEYS не должен быть пустым")
    keys: dict[str, bytes] = {}
    active_kid: str | None = None
    for entry in entries:
        kid, sep, raw_key = entry.partition(":")
        kid = kid.strip()
        if not sep or not _KID_PATTERN.match(kid):
            raise ConfigurationError(
                "BERRY_MASTER_KEYS должен иметь формат '<kid>:<key>[,<kid2>:<key2>...]' "
                "с kid из латиницы, цифр, '-' и '_'"
            )
        if kid in keys:
            raise ConfigurationError(
                f"Повторяющийся идентификатор ключа в BERRY_MASTER_KEYS: {kid}"
            )
        keys[kid] = parse_master_key(raw_key)
        if active_kid is None:
            active_kid = kid
    assert active_kid is not None  # noqa: S101 - entries непуст
    return Keyring(active_kid=active_kid, keys=keys)


def current_keyring() -> Keyring:
    """Актуальная связка мастер-ключей из `BERRY_MASTER_KEYS` или `BERRY_MASTER_KEY`."""

    settings = get_settings()
    if settings.master_keys is not None and settings.master_keys.strip():
        keyring = parse_master_keys(settings.master_keys)
        if settings.master_key is not None and settings.master_key.strip():
            legacy_key = parse_master_key(settings.master_key)
            if DEFAULT_KID not in keyring.keys:
                keys = dict(keyring.keys)
                keys[DEFAULT_KID] = legacy_key
                return Keyring(active_kid=keyring.active_kid, keys=keys)
        return keyring
    if settings.master_key is not None:
        return Keyring(
            active_kid=DEFAULT_KID,
            keys={DEFAULT_KID: parse_master_key(settings.master_key)},
        )
    raise ConfigurationError("BERRY_MASTER_KEY не задан: шифрование секретов недоступно")


def current_master_key() -> bytes:
    """Активный мастер-ключ из окружения."""

    return current_keyring().active_key


def envelope_kid(envelope: str) -> str | None:
    """Возвращает `kid` конверта v2 или None для legacy v1."""

    parts = envelope.split(_SEPARATOR)
    if len(parts) == 6 and parts[0] == ENVELOPE_VERSION_V2:
        return parts[1]
    return None


def encrypt_secret(
    plaintext: str,
    *,
    aad: str,
    master_key: bytes | None = None,
    kid: str | None = None,
    keyring: Keyring | None = None,
) -> str:
    """Шифрует секрет конвертом v2 (`v2.<kid>.<dek_nonce>.<wrapped_dek>.<data_nonce>.<ct>`)."""

    if not plaintext:
        raise ValueError("Пустой секрет не шифруется")
    if master_key is not None:
        key = master_key
        resolved_kid = kid or DEFAULT_KID
    else:
        ring = keyring if keyring is not None else current_keyring()
        resolved_kid = kid if kid is not None else ring.active_kid
        if resolved_kid not in ring.keys:
            raise ConfigurationError(f"Ключ {resolved_kid!r} не найден в связке BERRY_MASTER_KEYS")
        key = ring.keys[resolved_kid]
    if not _KID_PATTERN.match(resolved_kid):
        raise ValueError(f"Некорректный идентификатор ключа: {resolved_kid!r}")
    if len(key) != KEY_BYTES:
        raise ValueError("Мастер-ключ должен содержать 32 байта")

    dek = os.urandom(KEY_BYTES)
    dek_nonce = os.urandom(NONCE_BYTES)
    data_nonce = os.urandom(NONCE_BYTES)
    aad_bytes = aad.encode()
    wrapped_dek = AESGCM(key).encrypt(dek_nonce, dek, _DEK_AAD_PREFIX + aad_bytes)
    ciphertext = AESGCM(dek).encrypt(data_nonce, plaintext.encode(), _DATA_AAD_PREFIX + aad_bytes)
    return _SEPARATOR.join(
        [
            ENVELOPE_VERSION_V2,
            resolved_kid,
            _b64(dek_nonce),
            _b64(wrapped_dek),
            _b64(data_nonce),
            _b64(ciphertext),
        ]
    )


def _encrypt_v1_for_tests(plaintext: str, *, aad: str, master_key: bytes) -> str:
    """Шифрует секрет в legacy-формате v1 (используется для тестов обратной совместимости)."""

    dek = os.urandom(KEY_BYTES)
    dek_nonce = os.urandom(NONCE_BYTES)
    data_nonce = os.urandom(NONCE_BYTES)
    aad_bytes = aad.encode()
    wrapped_dek = AESGCM(master_key).encrypt(dek_nonce, dek, _DEK_AAD_PREFIX + aad_bytes)
    ciphertext = AESGCM(dek).encrypt(data_nonce, plaintext.encode(), _DATA_AAD_PREFIX + aad_bytes)
    return _SEPARATOR.join(
        [
            ENVELOPE_VERSION_V1,
            _b64(dek_nonce),
            _b64(wrapped_dek),
            _b64(data_nonce),
            _b64(ciphertext),
        ]
    )


def _decrypt_parts(
    *,
    key: bytes,
    dek_nonce: bytes,
    wrapped_dek: bytes,
    data_nonce: bytes,
    ciphertext: bytes,
    aad: str,
) -> str:
    aad_bytes = aad.encode()
    dek = AESGCM(key).decrypt(dek_nonce, wrapped_dek, _DEK_AAD_PREFIX + aad_bytes)
    plaintext = AESGCM(dek).decrypt(data_nonce, ciphertext, _DATA_AAD_PREFIX + aad_bytes)
    return plaintext.decode()


def decrypt_secret(
    envelope: str,
    *,
    aad: str,
    legacy_v1_aad: str | None = None,
    master_key: bytes | None = None,
    keyring: Keyring | None = None,
) -> str:
    """Расшифровывает конверт v2 или v1; при любой неудаче — однотипная ошибка без значения."""

    parts = envelope.split(_SEPARATOR)
    if len(parts) == 6 and parts[0] == ENVELOPE_VERSION_V2:
        kid = parts[1]
        if not _KID_PATTERN.match(kid):
            raise SecretDecryptionError("Неподдерживаемый формат зашифрованного секрета")
        try:
            dek_nonce = _unb64(parts[2])
            wrapped_dek = _unb64(parts[3])
            data_nonce = _unb64(parts[4])
            ciphertext = _unb64(parts[5])
        except (ValueError, binascii.Error) as exc:
            raise SecretDecryptionError(
                "Неверный мастер-ключ, чужой AAD или повреждённый конверт"
            ) from exc

        if master_key is not None:
            candidate_keys = [master_key]
        else:
            ring = keyring if keyring is not None else current_keyring()
            key = ring.keys.get(kid)
            if key is None:
                raise SecretDecryptionError(
                    "Неверный мастер-ключ, чужой AAD или повреждённый конверт"
                )
            candidate_keys = [key]

        for key in candidate_keys:
            try:
                return _decrypt_parts(
                    key=key,
                    dek_nonce=dek_nonce,
                    wrapped_dek=wrapped_dek,
                    data_nonce=data_nonce,
                    ciphertext=ciphertext,
                    aad=aad,
                )
            except (InvalidTag, ValueError):
                continue
        raise SecretDecryptionError("Неверный мастер-ключ, чужой AAD или повреждённый конверт")

    if len(parts) == 5 and parts[0] == ENVELOPE_VERSION_V1:
        try:
            dek_nonce = _unb64(parts[1])
            wrapped_dek = _unb64(parts[2])
            data_nonce = _unb64(parts[3])
            ciphertext = _unb64(parts[4])
        except (ValueError, binascii.Error) as exc:
            raise SecretDecryptionError(
                "Неверный мастер-ключ, чужой AAD или повреждённый конверт"
            ) from exc

        if master_key is not None:
            candidate_keys = [master_key]
        else:
            ring = keyring if keyring is not None else current_keyring()
            candidate_keys = list(ring.keys.values())

        aads = [aad]
        if legacy_v1_aad is not None and legacy_v1_aad != aad:
            aads.append(legacy_v1_aad)

        for key in candidate_keys:
            for candidate_aad in aads:
                try:
                    return _decrypt_parts(
                        key=key,
                        dek_nonce=dek_nonce,
                        wrapped_dek=wrapped_dek,
                        data_nonce=data_nonce,
                        ciphertext=ciphertext,
                        aad=candidate_aad,
                    )
                except (InvalidTag, ValueError):
                    continue
        raise SecretDecryptionError("Неверный мастер-ключ, чужой AAD или повреждённый конверт")

    raise SecretDecryptionError("Неподдерживаемый формат зашифрованного секрета")


def mask_secret(value: str) -> str:
    """Маска секрета для ответа API: последние четыре символа без остального значения."""

    if len(value) <= 4:
        return _MASK_FILL
    return f"{_MASK_FILL}{value[-4:]}"


def _decode_hex(value: str) -> bytes:
    if len(value) != KEY_BYTES * 2:
        raise ValueError("Не hex длиной 32 байта")
    return bytes.fromhex(value)


def _decode_base64(value: str) -> bytes:
    return _unb64(value)


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _unb64(value: str) -> bytes:
    if not value or not _URLSAFE_B64_PATTERN.fullmatch(value):
        raise ValueError("Некорректные символы в url-safe base64")
    padded = value + "=" * (-len(value) % 4)
    standard = padded.replace("-", "+").replace("_", "/")
    return base64.b64decode(standard, validate=True)
