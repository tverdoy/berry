"""Envelope-шифрование секретов v2: `kid`-ротация, совместимость v1, AAD и маска."""

from __future__ import annotations

import base64

import pytest
from app.core.config import ConfigurationError
from app.core.crypto import (
    ENVELOPE_VERSION_V2,
    SecretDecryptionError,
    _encrypt_v1_for_tests,
    build_secret_aad,
    decrypt_secret,
    encrypt_secret,
    envelope_kid,
    mask_secret,
    parse_master_key,
    parse_master_keys,
)

MASTER_KEY = bytes(range(32))
OTHER_KEY = bytes(range(32, 64))
LEGACY_AAD = "model_provider:6f1b0f1e-6a1a-4a1e-9f0a-2b3c4d5e6f70"
AAD = build_secret_aad(
    workspace_id="11111111-1111-1111-1111-111111111111",
    project_id=None,
    entity_type="model_provider",
    entity_id="6f1b0f1e-6a1a-4a1e-9f0a-2b3c4d5e6f70",
)
SECRET = "sk-live-0123456789abcdefghijklmnop"


def test_roundtrip_returns_the_original_secret() -> None:
    envelope = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY)

    assert decrypt_secret(envelope, aad=AAD, master_key=MASTER_KEY) == SECRET


def test_envelope_v2_format_and_kid() -> None:
    envelope = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY, kid="k2")

    assert SECRET not in envelope
    assert envelope.startswith(f"{ENVELOPE_VERSION_V2}.k2.")
    assert len(envelope.split(".")) == 6
    assert envelope_kid(envelope) == "k2"


def test_keyring_rotation_decrypts_old_kid_and_encrypts_with_active() -> None:
    ring_v1 = parse_master_keys(f"k1:{MASTER_KEY.hex()}")
    old_envelope = encrypt_secret(SECRET, aad=AAD, keyring=ring_v1)

    ring_v2 = parse_master_keys(f"k2:{OTHER_KEY.hex()},k1:{MASTER_KEY.hex()}")
    assert decrypt_secret(old_envelope, aad=AAD, keyring=ring_v2) == SECRET

    new_envelope = encrypt_secret(SECRET, aad=AAD, keyring=ring_v2)
    assert envelope_kid(new_envelope) == "k2"
    assert decrypt_secret(new_envelope, aad=AAD, keyring=ring_v2) == SECRET


def test_legacy_v1_envelope_decrypts_with_legacy_aad() -> None:
    v1_envelope = _encrypt_v1_for_tests(SECRET, aad=LEGACY_AAD, master_key=MASTER_KEY)

    assert envelope_kid(v1_envelope) is None
    assert (
        decrypt_secret(
            v1_envelope,
            aad=AAD,
            legacy_v1_aad=LEGACY_AAD,
            master_key=MASTER_KEY,
        )
        == SECRET
    )


def test_same_secret_encrypts_differently_each_time() -> None:
    first = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY)
    second = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY)

    assert first != second


def test_wrong_master_key_fails_without_revealing_the_value() -> None:
    envelope = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY)

    with pytest.raises(SecretDecryptionError) as error:
        decrypt_secret(envelope, aad=AAD, master_key=OTHER_KEY)

    assert SECRET not in str(error.value)
    assert envelope not in str(error.value)


def test_foreign_aad_fails() -> None:
    envelope = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY)

    with pytest.raises(SecretDecryptionError):
        decrypt_secret(envelope, aad="model_provider:other", master_key=MASTER_KEY)


def test_tampered_ciphertext_fails() -> None:
    parts = encrypt_secret(SECRET, aad=AAD, master_key=MASTER_KEY).split(".")
    parts[5] = ("A" if parts[5][0] != "A" else "B") + parts[5][1:]

    with pytest.raises(SecretDecryptionError):
        decrypt_secret(".".join(parts), aad=AAD, master_key=MASTER_KEY)


@pytest.mark.parametrize(
    "envelope",
    [
        "",
        "v1.only-three.parts",
        "v2.a.b.c.d",
        "v1.!!!.b.c.d",
        "v2.k1.!!!.b.c.d",
        "v1.a.b.c",
        "v3.k1.a.b.c.d",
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


@pytest.mark.parametrize("raw", ["", "   ", "short", "z" * 64, bytes(31).hex(), "!!invalid!!"])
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


def test_provider_proxy_aad_is_isolated_from_api_key_aad() -> None:
    workspace_id = "11111111-1111-1111-1111-111111111111"
    provider_id = "6f1b0f1e-6a1a-4a1e-9f0a-2b3c4d5e6f70"
    key_aad = build_secret_aad(
        workspace_id=workspace_id,
        project_id=None,
        entity_type="model_provider",
        entity_id=provider_id,
    )
    proxy_aad = build_secret_aad(
        workspace_id=workspace_id,
        project_id=None,
        entity_type="model_provider_proxy",
        entity_id=provider_id,
    )
    proxy_url = "socks5://proxy-user:proxy-pass@127.0.0.1:1080"
    proxy_envelope = encrypt_secret(proxy_url, aad=proxy_aad, master_key=MASTER_KEY)

    assert decrypt_secret(proxy_envelope, aad=proxy_aad, master_key=MASTER_KEY) == proxy_url
    with pytest.raises(SecretDecryptionError):
        decrypt_secret(proxy_envelope, aad=key_aad, master_key=MASTER_KEY)


async def test_rewrap_all_secrets_rotates_provider_proxy_url() -> None:
    import uuid
    from typing import Any

    from app.agent.models import ModelProvider
    from app.cli.crypto import rewrap_all_secrets

    workspace_id = uuid.uuid4()
    provider_id = uuid.uuid4()
    ring_v1 = parse_master_keys(f"k1:{MASTER_KEY.hex()}")
    ring_v2 = parse_master_keys(f"k2:{OTHER_KEY.hex()},k1:{MASTER_KEY.hex()}")

    key_aad = build_secret_aad(
        workspace_id=workspace_id,
        project_id=None,
        entity_type="model_provider",
        entity_id=provider_id,
    )
    proxy_aad = build_secret_aad(
        workspace_id=workspace_id,
        project_id=None,
        entity_type="model_provider_proxy",
        entity_id=provider_id,
    )
    proxy_url = "socks5://alice:top-secret-proxy-pass@127.0.0.1:1080"
    provider = ModelProvider(
        id=provider_id,
        workspace_id=workspace_id,
        name="Proxied",
        type="openai_compatible",
        base_url="https://api.example.com/v1",
        encrypted_key=encrypt_secret(SECRET, aad=key_aad, keyring=ring_v2),
        key_mask=mask_secret(SECRET),
        encrypted_proxy_url=encrypt_secret(proxy_url, aad=proxy_aad, keyring=ring_v1),
        proxy_url_mask="socks5://alice:********@127.0.0.1:1080",
        enabled=True,
    )

    class _FakeScalarResult:
        def __init__(self, items: list[Any]) -> None:
            self._items = items

        def scalars(self) -> _FakeScalarResult:
            return self

        def all(self) -> list[Any]:
            return self._items

    class _FakeSession:
        def __init__(self) -> None:
            self._calls = 0
            self.flushed = False

        async def execute(self, _stmt: Any) -> _FakeScalarResult:
            self._calls += 1
            if self._calls == 1:
                return _FakeScalarResult([provider])
            return _FakeScalarResult([])

        async def flush(self) -> None:
            self.flushed = True

    session = _FakeSession()
    summary = await rewrap_all_secrets(session, keyring=ring_v2)  # type: ignore[arg-type]

    assert session.flushed is True
    # API-ключ уже был на k2 (skipped=1), а прокси перешифрован с k1 на k2 (rewrapped=1).
    assert summary.rewrapped == 1
    assert summary.skipped == 1
    assert provider.encrypted_proxy_url is not None
    assert envelope_kid(provider.encrypted_proxy_url) == "k2"
    assert proxy_url not in provider.encrypted_proxy_url
    assert decrypt_secret(provider.encrypted_proxy_url, aad=proxy_aad, keyring=ring_v2) == proxy_url

    # Повторный прогон идемпотентен: оба секрета пропускаются.
    session2 = _FakeSession()
    summary2 = await rewrap_all_secrets(session2, keyring=ring_v2)  # type: ignore[arg-type]
    assert summary2.rewrapped == 0
    assert summary2.skipped == 2
