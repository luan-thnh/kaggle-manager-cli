"""Tests for the local dark-mode web UI (`kgm ui`)."""

import json
import threading
import urllib.error
import urllib.request

import pytest

from kgm.cli import current
from kgm.ui import create_server

TOKEN = "KGAT_" + "a" * 32
LEGACY_KEY = "b" * 32


@pytest.fixture
def ui_server():
    server, session_token = create_server("127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", session_token
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _request(base_url, path, *, method="GET", token=None, body=None, origin=None):
    headers = {}
    if token is not None:
        headers["X-KGM-Token"] = token
    if origin is not None:
        headers["Origin"] = origin
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(raw) if "application/json" in ctype else raw), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw), dict(exc.headers)


def test_ui_serves_html_with_session_token(ui_server):
    base_url, token = ui_server
    status, html, headers = _request(base_url, "/")
    assert status == 200
    assert "kgm-token" in html
    assert token in html
    assert "{{KGM_TOKEN}}" not in html
    assert headers.get("X-Frame-Options") == "DENY"


def test_api_rejects_missing_token_and_foreign_origin(ui_server):
    base_url, token = ui_server
    status, data, _ = _request(base_url, "/api/profiles")
    assert status == 403
    assert "session token" in data["error"]

    status, data, _ = _request(base_url, "/api/profiles", token="wrong")
    assert status == 403

    status, data, _ = _request(base_url, "/api/profiles", token=token, origin="http://evil.example")
    assert status == 403
    assert "Cross-origin" in data["error"]


def test_ui_profile_crud_use_doctor_and_env(ui_server):
    base_url, token = ui_server

    # Add token profile
    status, created, _ = _request(
        base_url,
        "/api/profiles",
        method="POST",
        token=token,
        body={"name": "lab", "mode": "token", "token": TOKEN},
    )
    assert status == 201
    assert created["name"] == "lab"
    assert created["active"] is True

    # Add legacy profile via raw upload mode
    status, created2, _ = _request(
        base_url,
        "/api/profiles",
        method="POST",
        token=token,
        body={"name": "colleague", "mode": "raw", "raw": json.dumps({"username": "alice", "key": LEGACY_KEY})},
    )
    assert status == 201
    assert created2["type"] == "legacy"

    # List profiles: secrets must never be present
    status, listed, _ = _request(base_url, "/api/profiles", token=token)
    assert status == 200
    assert len(listed["profiles"]) == 2
    assert TOKEN not in json.dumps(listed)
    assert LEGACY_KEY not in json.dumps(listed)

    # Switch active profile
    status, used, _ = _request(base_url, "/api/profiles/colleague/use", method="POST", token=token)
    assert status == 200
    assert used["active"] == "colleague"
    assert current() == "colleague"

    # Doctor
    status, doc, _ = _request(base_url, "/api/profiles/doctor", token=token)
    assert status == 200
    assert len(doc["diagnostics"]) == 2

    # Env snippet (never includes raw token)
    status, env_res, _ = _request(base_url, "/api/profiles/lab/env", token=token)
    assert status == 200
    assert "IFS= read -r KAGGLE_API_TOKEN" in env_res["shell"]
    assert TOKEN not in env_res["shell"]

    # Delete profile
    status, deleted, _ = _request(base_url, "/api/profiles/colleague", method="DELETE", token=token)
    assert status == 200
    assert deleted["removed"] == "colleague"


def test_ui_secrets_crud_and_reveal(ui_server):
    base_url, token = ui_server

    status, created, _ = _request(
        base_url,
        "/api/secrets",
        method="POST",
        token=token,
        body={"key": "GITHUB_TOKEN", "value": "ghp_1234567890abcdef", "label": "GitHub Token"},
    )
    assert status == 201
    assert created["key"] == "GITHUB_TOKEN"
    assert "1234567890" not in created["masked"]

    # Listing returns masked only
    status, listed, _ = _request(base_url, "/api/secrets", token=token)
    assert status == 200
    assert len(listed["secrets"]) == 1
    assert "ghp_1234567890abcdef" not in json.dumps(listed)

    # Explicit reveal returns full value
    status, revealed, _ = _request(base_url, "/api/secrets/GITHUB_TOKEN/reveal", method="POST", token=token)
    assert status == 200
    assert revealed["value"] == "ghp_1234567890abcdef"

    # Delete
    status, deleted, _ = _request(base_url, "/api/secrets/GITHUB_TOKEN", method="DELETE", token=token)
    assert status == 200
    assert deleted["removed"] == "GITHUB_TOKEN"


def test_ui_quota_all_and_single_profile(ui_server, monkeypatch):
    base_url, token = ui_server
    _request(
        base_url,
        "/api/profiles",
        method="POST",
        token=token,
        body={"name": "lab", "mode": "token", "token": TOKEN},
    )

    calls = []

    def fake_check_quotas(names=None):
        calls.append(names)
        return (
            [
                {
                    "profile": "lab",
                    "resource": "GPU",
                    "remaining": "25.00h",
                    "used": "5.00h",
                    "total": "30.00h",
                    "resets": "2026-12-20 00:00 UTC",
                }
            ],
            0,
        )

    monkeypatch.setattr("kgm.ui.check_quotas", fake_check_quotas)

    status, all_res, _ = _request(base_url, "/api/profiles/quota", method="POST", token=token)
    assert status == 200
    assert all_res["entries"][0]["remaining"] == "25.00h"
    assert calls[0] is None

    status, single_res, _ = _request(base_url, "/api/profiles/lab/quota", method="POST", token=token)
    assert status == 200
    assert single_res["entries"][0]["profile"] == "lab"
    assert calls[1] == ["lab"]


def test_ui_cache_endpoints(ui_server, tmp_path, monkeypatch):
    base_url, token = ui_server
    fake_home = tmp_path / "home"
    out_dir = fake_home / "kaggle-outputs" / "demo"
    out_dir.mkdir(parents=True)
    (out_dir / "file.txt").write_text("12345")
    monkeypatch.setenv("HOME", str(fake_home))

    status, stats, _ = _request(base_url, "/api/cache", token=token)
    assert status == 200
    assert stats["outputs"]["files"] == 1

    status, cleared, _ = _request(
        base_url,
        "/api/cache/clear",
        method="POST",
        token=token,
        body={"token_cache": True, "outputs": True},
    )
    assert status == 200
    assert cleared["removed_files"] == 1
    assert cleared["stats"]["outputs"]["files"] == 0
