"""Envelope-шифрование секретов at rest.

У каждого секрета свой ключ данных (DEK), зашифрованный мастер-ключом из окружения.
AAD связывает шифротекст с владельцем секрета, поэтому перенос зашифрованного значения
в другую запись не позволяет подменить ключ (решение D8 в design.md).

Открытое значение секрета не попадает ни в конверт, ни в текст ошибок: при неверном
мастер-ключе, чужом AAD или повреждённом конверте расшифровка отвечает однотипной ошибкой.
"""

from __future__ import annotations

import base64
import binascii
import os
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import ConfigurationError, get_settings
from app.core.errors import AppError

ENVELOPE_VERSION: Final = "v1"
KEY_BYTES: Final = 32
NONCE_BYTES: Final = 12

_SEPARATOR: Final = "."
_DEK_AAD_PREFIX: Final = b"berry:dek:"
_DATA_AAD_PREFIX: Final = b"berry:data:"
_MASK_FILL: Final = "*" * 8


class SecretDecryptionError(AppError):
    """Секрет не расшифрован: неверный мастер-ключ, чужой AAD или повреждённый конверт."""

    status_code = 500
    code = "secret_decryption_failed"
    message = "Не удалось расшифровать секрет"


def parse_master_key(raw: str) -> bytes:
    """Приводит мастер-ключ из окружения к 32 байтам: hex или base64 (url-safe).

    Hex проверяется первым: строка из 64 шестнадцатеричных символов одновременно
    является корректным base64, и без приоритета 32 байта превратились бы в 48.
    """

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


def current_master_key() -> bytes:
    """Мастер-ключ из настроек окружения."""

    raw = get_settings().master_key
    if raw is None:
        raise ConfigurationError("BERRY_MASTER_KEY не задан: шифрование секретов недоступно")
    return parse_master_key(raw)


def encrypt_secret(plaintext: str, *, aad: str, master_key: bytes | None = None) -> str:
    """Шифрует секрет конвертом v1: nonce и обёртка ключа данных, nonce и шифротекст."""

    if not plaintext:
        raise ValueError("Пустой секрет не шифруется")
    key = master_key if master_key is not None else current_master_key()
    if len(key) != KEY_BYTES:
        raise ValueError("Мастер-ключ должен содержать 32 байта")

    dek = os.urandom(KEY_BYTES)
    dek_nonce = os.urandom(NONCE_BYTES)
    data_nonce = os.urandom(NONCE_BYTES)
    wrapped_dek = AESGCM(key).encrypt(dek_nonce, dek, _DEK_AAD_PREFIX + aad.encode())
    ciphertext = AESGCM(dek).encrypt(
        data_nonce, plaintext.encode(), _DATA_AAD_PREFIX + aad.encode()
    )
    return _SEPARATOR.join(
        [
            ENVELOPE_VERSION,
            _b64(dek_nonce),
            _b64(wrapped_dek),
            _b64(data_nonce),
            _b64(ciphertext),
        ]
    )


def decrypt_secret(envelope: str, *, aad: str, master_key: bytes | None = None) -> str:
    """Расшифровывает конверт секрета; при любой неудаче — однотипная ошибка без значения."""

    key = master_key if master_key is not None else current_master_key()
    parts = envelope.split(_SEPARATOR)
    if len(parts) != 5 or parts[0] != ENVELOPE_VERSION:
        raise SecretDecryptionError("Неподдерживаемый формат зашифрованного секрета")
    try:
        dek_nonce = _unb64(parts[1])
        wrapped_dek = _unb64(parts[2])
        data_nonce = _unb64(parts[3])
        ciphertext = _unb64(parts[4])
        dek = AESGCM(key).decrypt(dek_nonce, wrapped_dek, _DEK_AAD_PREFIX + aad.encode())
        plaintext = AESGCM(dek).decrypt(data_nonce, ciphertext, _DATA_AAD_PREFIX + aad.encode())
    except (InvalidTag, ValueError, binascii.Error) as exc:
        raise SecretDecryptionError(
            "Неверный мастер-ключ, чужой AAD или повреждённый конверт"
        ) from exc
    return plaintext.decode()


def mask_secret(value: str) -> str:
    """Маска секрета для ответа API: последние четыре символа без остального значения.

    Короткое значение не раскрывается вовсе: последние четыре символа четырёхсимвольного
    секрета — это он целиком.
    """

    if len(value) <= 4:
        return _MASK_FILL
    return f"{_MASK_FILL}{value[-4:]}"


def _decode_hex(value: str) -> bytes:
    if len(value) != KEY_BYTES * 2:
        raise ValueError("Не hex длиной 32 байта")
    return bytes.fromhex(value)


def _decode_base64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
