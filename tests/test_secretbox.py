"""Secrets at rest: the server key, rotation, masking, and the fallback key file."""

from __future__ import annotations

import os
import stat

import pytest

from athena.secretbox import SecretBox, SecretBoxError, mask, new_key


def test_round_trip_and_tamper(tmp_path):
    box = SecretBox([new_key()])
    token = box.encrypt("xoxb-very-secret")
    assert token.startswith("f1:") and "very-secret" not in token
    assert box.decrypt(token) == "xoxb-very-secret"
    assert box.decrypt_json(box.encrypt_json({"token": "t", "n": 1})) == {"token": "t", "n": 1}
    with pytest.raises(SecretBoxError):
        box.decrypt(token[:-4] + "AAAA")
    with pytest.raises(SecretBoxError, match="not an encrypted value"):
        box.decrypt("plain text")


def test_rotation_keeps_old_values_readable():
    old, new = new_key(), new_key()
    token = SecretBox([old]).encrypt("s3cret")
    rotated = SecretBox([new, old])
    assert rotated.decrypt(token) == "s3cret"
    fresh = rotated.rotate(token)
    assert SecretBox([new]).decrypt(fresh) == "s3cret"
    with pytest.raises(SecretBoxError, match="changed without keeping the old key"):
        SecretBox([new]).decrypt(token)


def test_key_from_env_or_a_private_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "too short")
    with pytest.raises(SecretBoxError, match="at least 32"):
        SecretBox.from_env(tmp_path)
    monkeypatch.setenv("ATHENA_SECRET_KEY", "a passphrase that is long enough to use")
    assert SecretBox.from_env(tmp_path).source == "env" and not (tmp_path / "secret.key").exists()
    monkeypatch.delenv("ATHENA_SECRET_KEY")
    box = SecretBox.from_env(tmp_path)
    key_file = tmp_path / "secret.key"
    assert box.source == "file" and stat.S_IMODE(os.stat(key_file).st_mode) == 0o600
    assert SecretBox.from_env(tmp_path).decrypt(box.encrypt("x")) == "x"  # the same key next time


def test_mask_never_shows_a_secret_in_full():
    assert mask("") == "" and mask("short") == "••••"
    assert mask("xoxb-1234567890-abcd") == "••••abcd"
