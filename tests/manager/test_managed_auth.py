"""The vendored CLI must authenticate as exactly the managed profile."""

import sys
from unittest.mock import MagicMock, patch

import pytest

from kaggle.api.kaggle_api_extended import KaggleApi


@pytest.fixture
def api(monkeypatch):
    instance = KaggleApi()
    instance.config_values = {}
    monkeypatch.setattr(KaggleApi, "_load_config", lambda self: None)
    return instance


def test_managed_legacy_never_uses_access_token(api, monkeypatch):
    """A stray ~/.kaggle/access_token must not override a legacy profile."""
    monkeypatch.setenv("KGM_MANAGED_PROFILE", "1")
    monkeypatch.setenv("KGM_PROFILE_TYPE", "legacy")
    with patch.object(KaggleApi, "_authenticate_with_access_token") as token_auth, patch.object(
        KaggleApi, "_authenticate_with_legacy_apikey", return_value=True
    ) as legacy_auth, patch.object(KaggleApi, "_authenticate_with_oauth_creds") as oauth_auth:
        api.authenticate()
    token_auth.assert_not_called()
    legacy_auth.assert_called_once()
    oauth_auth.assert_not_called()
    assert api._authenticated is True


def test_managed_token_never_falls_back(api, monkeypatch):
    monkeypatch.setenv("KGM_MANAGED_PROFILE", "1")
    monkeypatch.setenv("KGM_PROFILE_TYPE", "token")
    with patch.object(KaggleApi, "_authenticate_with_access_token", return_value=False), patch.object(
        KaggleApi, "_authenticate_with_legacy_apikey"
    ) as legacy_auth, patch.object(KaggleApi, "_authenticate_with_oauth_creds") as oauth_auth, patch.object(
        KaggleApi, "_authenticate_anonymously"
    ) as anon_auth:
        with pytest.raises(SystemExit, match="refusing fallback"):
            api.authenticate()
    legacy_auth.assert_not_called()
    oauth_auth.assert_not_called()
    anon_auth.assert_not_called()


def test_managed_help_skips_credential_check(api, monkeypatch):
    monkeypatch.setenv("KGM_MANAGED_PROFILE", "1")
    monkeypatch.setenv("KGM_PROFILE_TYPE", "token")
    monkeypatch.setattr(sys, "argv", ["kgm", "kernels", "push", "--help"])
    with patch.object(KaggleApi, "_authenticate_with_access_token") as token_auth:
        api.authenticate()
    token_auth.assert_not_called()
    assert api._authenticated is True


def test_kgm_is_recognised_as_cli(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["kgm", "--help"])
    assert KaggleApi._invoked_as_cli() is True
    monkeypatch.setattr(sys, "argv", ["/path/to/kgm/__main__.py", "--help"])
    assert KaggleApi._invoked_as_cli() is True
    monkeypatch.setattr(sys, "argv", ["my_script.py", "--help"])
    assert KaggleApi._invoked_as_cli() is False
