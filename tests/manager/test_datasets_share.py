"""Tests for isolated Dataset collaborator sharing (CLI, helpers, and Web UI)."""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.request
from importlib.resources import files as pkg_files

import pytest

from kgm.cli import ProfileError, main, save_profile
from kgm.datasets import (
    get_dataset_collaborators,
    list_profile_datasets,
    update_dataset_collaborator,
    validate_dataset_ref,
    validate_role,
    validate_username,
)
from kgm.ui import create_server

TOKEN = "KGAT_" + "a" * 32


@pytest.fixture()
def ui_server():
    server, token = create_server("127.0.0.1", 0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}", token
    finally:
        server.shutdown()
        server.server_close()


def _req(base_url: str, path: str, *, method: str = "GET", token: str = "", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"X-KGM-Token": token}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base_url}{path}", data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_validation_helpers():
    assert validate_dataset_ref("alice/my-ds") == "alice/my-ds"
    assert validate_username("bob_kaggle") == "bob_kaggle"
    assert validate_role("WRITER") == "writer"
    with pytest.raises(ProfileError):
        validate_dataset_ref("badref")
    with pytest.raises(ProfileError):
        validate_username("bad user!")
    with pytest.raises(ProfileError):
        validate_role("admin")


def test_dataset_share_helpers_and_cli(tmp_path, monkeypatch, capsys):
    save_profile("lab", "token", TOKEN)

    ds_list = [{"ref": "luanthnh/demo-ds", "title": "Demo DS", "isPrivate": True, "lastUpdated": "2026-12-19"}]
    collab_res = {
        "profile": "lab",
        "ref": "luanthnh/demo-ds",
        "title": "Demo DS",
        "is_private": True,
        "collaborators": [{"username": "wigadev", "is_group": False, "role": "reader"}],
    }
    share_res = {
        **collab_res,
        "action": "add",
        "username": "wigadev",
        "role": "writer",
        "collaborators": [{"username": "wigadev", "is_group": False, "role": "writer"}],
    }

    def fake_run(cmd, **kw):
        op = cmd[3]
        if op == "_list":
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(ds_list), stderr="")
        if op == "_get":
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(collab_res), stderr="")
        if op == "_update":
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(share_res), stderr="")
        raise AssertionError(f"unexpected op {op}")

    monkeypatch.setattr("kgm.datasets.subprocess.run", fake_run)

    assert list_profile_datasets("lab")[0]["ref"] == "luanthnh/demo-ds"
    got = get_dataset_collaborators("lab", "luanthnh/demo-ds")
    assert got["collaborators"][0]["username"] == "wigadev"
    upd = update_dataset_collaborator("lab", "luanthnh/demo-ds", "add", "wigadev", role="writer")
    assert upd["collaborators"][0]["role"] == "writer"

    assert main(["--profile", "lab", "share", "dataset", "luanthnh/demo-ds", "--list"]) == 0
    assert "wigadev" in capsys.readouterr().out

    assert main(["--profile", "lab", "share", "dataset", "luanthnh/demo-ds", "--add", "wigadev", "--role", "writer"]) == 0
    assert "Shared luanthnh/demo-ds with wigadev (writer)." in capsys.readouterr().out

    assert main(["share", "notebook", "luanthnh/demo-nb"]) == 0
    out = capsys.readouterr().out
    assert "https://www.kaggle.com/code/luanthnh/demo-nb" in out


def test_dataset_share_ui_endpoints(tmp_path, monkeypatch, ui_server):
    save_profile("lab", "token", TOKEN)
    base_url, token = ui_server

    monkeypatch.setattr(
        "kgm.ui.list_profile_datasets",
        lambda profile, page_size=20: [{"ref": "luanthnh/demo-ds", "title": "Demo DS", "isPrivate": True}],
    )
    monkeypatch.setattr(
        "kgm.ui.get_dataset_collaborators",
        lambda profile, ref: {
            "profile": profile,
            "ref": ref,
            "title": "Demo DS",
            "is_private": True,
            "collaborators": [{"username": "wigadev", "is_group": False, "role": "reader"}],
        },
    )
    monkeypatch.setattr(
        "kgm.ui.update_dataset_collaborator",
        lambda profile, ref, action, username, role="reader": {
            "profile": profile,
            "ref": ref,
            "title": "Demo DS",
            "is_private": True,
            "action": action,
            "username": username,
            "role": role,
            "collaborators": [] if action == "remove" else [{"username": username, "is_group": False, "role": role}],
        },
    )

    st, res = _req(base_url, "/api/datasets?profile=lab", token=token)
    assert st == 200 and res["datasets"][0]["ref"] == "luanthnh/demo-ds"

    st, res = _req(
        base_url,
        "/api/datasets/collaborators",
        method="POST",
        token=token,
        body={"profile": "lab", "ref": "luanthnh/demo-ds"},
    )
    assert st == 200 and res["collaborators"][0]["username"] == "wigadev"

    st, res = _req(
        base_url,
        "/api/datasets/share",
        method="POST",
        token=token,
        body={"profile": "lab", "ref": "luanthnh/demo-ds", "action": "add", "username": "wigadev", "role": "writer"},
    )
    assert st == 200 and res["collaborators"][0]["role"] == "writer"

    html = (pkg_files("kgm") / "ui_assets" / "index.html").read_text(encoding="utf-8")
    assert "btnShareDataset" in html and "shareModal" in html
