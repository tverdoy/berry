"""Envelope-шифрование секретов: конверт, мастер-ключ, AAD и маска."""

from __future__ import annotations

import base64

import pytest
from app.core.config import ConfigurationError
from app.core.crypto import (
    ENVELOPE_VERSION,
    SecretDecryptionError,
    decrypt_secret,
    encrypt_secret,
    mask_secret,
    parse_master_key,
)

MASTER_KEY = bytes(range(32))
OTHER_KEY = bytes(range(32, 64))
AAD = "model_provider:6f1b0f1e-6a1a-4a1e-9f0a-2b3c4d5e6f70"
SECRET = "sk-live-0123456789abcdefghijklmnop"


def test_roundtrip_returns_the_original_secret() -> None:
    envelope = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY)

    assert decrypt_secret(envelope, aad=AAD, master_key=MASTER_KEY) == SECRET


def test_envelope_does_not_contain_the_plaintext() -> None:
    envelope = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY)

    assert SECRET not in envelope
    assert envelope.startswith(f"{ENVELOPE_VERSION}.")
    assert len(envelope.split(".")) == 5


def test_same_secret_encrypts_differently_each_time() -> None:
    first = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY)
    second = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY)

    # Свой ключ данных и nonce на каждый вызов: одинаковый секрет не даёт одинаковый конверт.
    assert first != second


def test_wrong_master_key_fails_without_revealing_the_value() -> None:
    envelope = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY)

    with pytest.raises(SecretDecryptionError) as error:
        decrypt_secret(envelope, aad=AAD, master_key=OTHER_KEY)

    assert SECRET not in str(error.value)
    assert envelope not in str(error.value)


def test_foreign_aad_fails() -> None:
    envelope = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY)

    # Перенос конверта в другую запись не должен подменять ключ провайдера.
    with pytest.raises(SecretDecryptionError):
        decrypt_secret(envelope, aad="model_provider:other", master_key=MASTER_KEY)


def test_tampered_ciphertext_fails() -> None:
    parts = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY).split(".")
    # Меняем первый символ шифротекста: он кодирует старшие биты первого байта и всегда
    # значим. Последний символ менял бы только неиспользуемые биты base64 и иногда
    # оставлял расшифровку успешной.
    parts[4] = ("A" if parts[4][0] != "A" else "B") + parts[4][1:]

    with pytest.raises(SecretDecryptionError):
        decrypt_secret(".".join(parts), aad=AAD, master_key=MASTER_KEY)


@pytest.mark.parametrize(
    "envelope",
    [
        "",
        "v1.only-three.parts",
        "v2.a.b.c.d",
        "v1.!!!.b.c.d",
        "v1.a.b.c",
    ],
)
def test_malformed_envelope_is_rejected(envelope: str) -> None:
    with pytest.raises(SecretDecryptionError):
        decrypt_secret(envelope, aad=AAD, master_key=MASTER_KEY)


def test_empty_secret_is_not_encrypted() -> None:
    with pytest.raises(ValueError, match="Пустой секрет"):
        encrypt_secret("", aad=AAD, master_key=MASTER_KEY)


def test_master_key_accepts_hex_and_base64() -> None:
    hex_key = bytes(range(32)).hex()
    base64_key = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")

    assert parse_master_key(hex_key) == bytes(range(32))
    assert parse_master_key(base64_key) == bytes(range(32))
    assert parse_master_key(f"  {hex_key}  ") == bytes(range(32))


@pytest.mark.parametrize("raw", ["", "   ", "short", "z" * 64, bytes(31).hex()])
def test_master_key_of_wrong_shape_is_rejected(raw: str) -> None:
    with pytest.raises(ConfigurationError, match="BERRY_MASTER_KEY"):
        parse_master_key(raw)


def test_mask_shows_only_the_last_four_characters() -> None:
    mask = mask_secret(SECRET)

    assert mask.endswith(SECRET[-4:])
    assert SECRET[:-4] not in mask
    assert len(mask) == 12


@pytest.mark.parametrize("value", ["a", "abc", "abcd"])
def test_short_secret_is_not_revealed_by_mask(value: str) -> None:
    mask = mask_secret(value)

    assert mask == "*" * 8
    assert value not in mask


def test_empty_secret_mask_is_constant() -> None:
    assert mask_secret("") == "*" * 8
