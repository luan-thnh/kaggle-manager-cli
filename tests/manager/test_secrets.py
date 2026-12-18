"""Tests for the essential developer secrets manager (`kgm secrets`)."""

import json
import os
import stat

import pytest

from kgm.cli import ProfileError, main, root
from kgm.secrets import (
    format_secrets_env,
    get_secret_value,
    list_secrets,
    mask_secret,
    remove_secret,
    secrets_cli,
    secrets_file,
    set_secret,
)


def test_mask_secret_hides_middle():
    assert mask_secret("ghp_1234567890abcdef") == "ghp_••••cdef"
    assert mask_secret("short") == "••••••"


def test_secret_lifecycle_and_permissions(tmp_path, capsys):
    saved = set_secret("GITHUB_TOKEN", "ghp_1234567890abcdef")
    assert saved["key"] == "GITHUB_TOKEN"
    assert saved["label"] == "GitHub Token"
    assert saved["updated"] is False
    assert "1234567890" not in saved["masked"]

    if os.name == "posix":
        assert stat.S_IMODE(secrets_file().stat().st_mode) == 0o600

    listed = list_secrets()
    assert len(listed) == 1
    assert "value" not in listed[0]
    assert listed[0]["key"] == "GITHUB_TOKEN"

    assert get_secret_value("GITHUB_TOKEN") == "ghp_1234567890abcdef"

    # CLI list must never print raw secret value
    assert secrets_cli(["list"]) == 0
    out = capsys.readouterr().out
    assert "GITHUB_TOKEN" in out
    assert "ghp_1234567890abcdef" not in out

    # CLI env exports raw value for shell eval
    assert secrets_cli(["env", "GITHUB_TOKEN"]) == 0
    env_out = capsys.readouterr().out
    assert "export GITHUB_TOKEN=" in env_out
    assert "ghp_1234567890abcdef" in env_out

    remove_secret("GITHUB_TOKEN")
    assert list_secrets() == []


def test_set_secret_update_and_custom_label():
    set_secret("MY_CUSTOM_KEY", "secret-val-12345", label="Custom Service")
    updated = set_secret("MY_CUSTOM_KEY", "secret-val-67890")
    assert updated["updated"] is True
    assert updated["label"] == "MY_CUSTOM_KEY"
    assert get_secret_value("MY_CUSTOM_KEY") == "secret-val-67890"


@pytest.mark.parametrize("bad_key", ["", "github_token", "1ABC", "BAD-KEY", "A" * 65])
def test_invalid_secret_key_rejected(bad_key):
    with pytest.raises(ProfileError, match="Invalid secret key"):
        set_secret(bad_key, "val12345")


@pytest.mark.parametrize("bad_val", ["", "   ", "line1\nline2"])
def test_invalid_secret_value_rejected(bad_val):
    with pytest.raises(ProfileError):
        set_secret("GITHUB_TOKEN", bad_val)


def test_symlinked_secrets_file_rejected(tmp_path):
    root().mkdir(parents=True)
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    secrets_file().symlink_to(target)
    with pytest.raises(ProfileError, match="symlink"):
        list_secrets()


def test_secrets_cli_set_and_remove(monkeypatch, capsys):
    monkeypatch.setattr("kgm.secrets.getpass.getpass", lambda prompt: "hf_abcdefgh12345678")
    assert main(["secrets", "set", "HF_TOKEN"]) == 0
    out = capsys.readouterr().out
    assert "Added secret HF_TOKEN" in out
    assert "hf_abcdefgh12345678" not in out

    assert main(["secrets", "list", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data[0]["key"] == "HF_TOKEN"
    assert "hf_abcdefgh12345678" not in json.dumps(data)

    assert "export HF_TOKEN=" in format_secrets_env()

    assert main(["secrets", "remove", "HF_TOKEN", "-y"]) == 0
    assert list_secrets() == []
