"""Tests for subprocess-isolated notebook & log helpers and UI endpoints."""

import json
import subprocess
import threading
import urllib.error
import urllib.request

import pytest

from kgm.cli import ProfileError, save_profile
from kgm.kernels import (
    build_kernel_ref,
    download_kernel_output,
    get_kernel_bundle,
    get_kernel_detail,
    get_kernel_logs,
    get_kernel_status,
    get_kernel_versions,
    list_kernel_output_files,
    list_profile_kernels,
    preview_kernel_output_file,
)
from kgm.ui import create_server

TOKEN = "KGAT_" + "a" * 32


def _add_lab(tmp_path):
    src = tmp_path / "lab.token"
    src.write_text(TOKEN + "\n")
    save_profile("lab", "token", TOKEN)


def test_list_profile_kernels_parses_json(tmp_path, monkeypatch):
    _add_lab(tmp_path)
    payload = [
        {
            "ref": "luanthnh/kgm-cpu-smoke-test",
            "title": "kgm-cpu-smoke-test",
            "author": "luan thnh",
            "lastRunTime": "2026-12-18T09:46:44",
        }
    ]
    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr=""),
    )
    items = list_profile_kernels("lab", page_size=5)
    assert len(items) == 1
    assert items[0]["ref"] == "luanthnh/kgm-cpu-smoke-test"
    assert items[0]["url"] == "https://www.kaggle.com/code/luanthnh/kgm-cpu-smoke-test"


def test_get_kernel_status_extracts_worker_status(tmp_path, monkeypatch):
    _add_lab(tmp_path)
    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0, stdout='luanthnh/kgm-cpu-smoke-test has status "KernelWorkerStatus.RUNNING"\n', stderr=""
        ),
    )
    res = get_kernel_status("lab", "luanthnh/kgm-cpu-smoke-test")
    assert res["status"] == "RUNNING"


def test_get_kernel_logs_parses_json_and_plaintext(tmp_path, monkeypatch):
    _add_lab(tmp_path)
    log_json = [
        {"stream_name": "stderr", "time": 1.2, "data": "starting\n"},
        {"stream_name": "stdout", "time": 3.4, "data": "epoch 1 loss=0.12\n"},
    ]
    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(log_json), stderr=""),
    )
    res = get_kernel_logs("lab", "luanthnh/kgm-cpu-smoke-test")
    assert len(res["entries"]) == 2
    assert res["entries"][1]["stream"] == "stdout"
    assert "epoch 1 loss=0.12" in res["raw_text"]

    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="plain line 1\nplain line 2\n", stderr=""),
    )
    plain = get_kernel_logs("lab", "luanthnh/kgm-cpu-smoke-test")
    assert len(plain["entries"]) == 2
    assert plain["entries"][0]["data"] == "plain line 1\n"


def test_invalid_kernel_ref_rejected(tmp_path):
    _add_lab(tmp_path)
    with pytest.raises(ProfileError, match="Invalid notebook ref"):
        get_kernel_status("lab", "../bad/ref")


def test_download_kernel_output_lists_files(tmp_path, monkeypatch):
    _add_lab(tmp_path)
    dest = tmp_path / "out"

    def fake_run(cmd, **kw):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "result.txt").write_text("ok\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="Output downloaded", stderr="")

    monkeypatch.setattr("kgm.kernels.subprocess.run", fake_run)
    res = download_kernel_output("lab", "luanthnh/kgm-cpu-smoke-test", str(dest))
    assert res["files"] == ["result.txt"]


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


def _req(base_url, path, *, method="GET", token=None, body=None):
    headers = {"X-KGM-Token": token} if token else {}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_ui_kernels_endpoints(tmp_path, ui_server, monkeypatch):
    _add_lab(tmp_path)
    base_url, token = ui_server

    monkeypatch.setattr(
        "kgm.ui.list_profile_kernels",
        lambda profile, page_size=15: [
            {
                "profile": profile,
                "ref": "luanthnh/demo",
                "title": "Demo",
                "author": "luan",
                "lastRunTime": "2026-12-18T10:00:00",
                "url": "https://www.kaggle.com/code/luanthnh/demo",
            }
        ],
    )
    monkeypatch.setattr(
        "kgm.ui.get_kernel_status",
        lambda profile, ref, version=None: {"profile": profile, "ref": ref, "status": "COMPLETE", "raw": "ok"},
    )
    monkeypatch.setattr(
        "kgm.ui.get_kernel_logs",
        lambda profile, ref, version=None: {
            "profile": profile,
            "ref": ref,
            "entries": [{"stream": "stdout", "time": 2.5, "data": "hello\n"}],
            "raw_text": "hello\n",
        },
    )
    monkeypatch.setattr(
        "kgm.ui.download_kernel_output",
        lambda profile, ref, dest=None, version=None: {"profile": profile, "ref": ref, "path": "/tmp/out", "files": ["a.csv"], "output": ""},
    )

    st, listed = _req(base_url, "/api/kernels?profile=lab&page_size=10", token=token)
    assert st == 200 and listed["kernels"][0]["ref"] == "luanthnh/demo"

    st, status_res = _req(base_url, "/api/kernels/status", method="POST", token=token, body={"profile": "lab", "ref": "luanthnh/demo"})
    assert st == 200 and status_res["status"] == "COMPLETE"

    st, log_res = _req(base_url, "/api/kernels/logs", method="POST", token=token, body={"profile": "lab", "ref": "luanthnh/demo"})
    assert st == 200 and log_res["entries"][0]["data"] == "hello\n"

    st, out_res = _req(base_url, "/api/kernels/output", method="POST", token=token, body={"profile": "lab", "ref": "luanthnh/demo"})
    assert st == 200 and out_res["files"] == ["a.csv"]


def test_build_kernel_ref_and_versions(tmp_path, monkeypatch):
    _add_lab(tmp_path)
    assert build_kernel_ref("luanthnh/demo") == "luanthnh/demo"
    assert build_kernel_ref("luanthnh/demo", "latest") == "luanthnh/demo"
    assert build_kernel_ref("luanthnh/demo", 3) == "luanthnh/demo/3"
    assert build_kernel_ref("luanthnh/demo/2", 5) == "luanthnh/demo/5"
    with pytest.raises(ProfileError, match="Invalid notebook version"):
        build_kernel_ref("luanthnh/demo", "abc")

    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"profile": "lab", "ref": "luanthnh/demo", "latest_version": 3, "versions": [3, 2, 1]}),
            stderr="",
        ),
    )
    vers = get_kernel_versions("lab", "luanthnh/demo")
    assert vers["latest_version"] == 3
    assert vers["versions"] == [3, 2, 1]


def test_list_and_preview_kernel_outputs(tmp_path, monkeypatch):
    _add_lab(tmp_path)
    files_payload = [
        {"name": "result.txt", "size": 108, "creationDate": "2026-12-18"},
        {"name": "loss_curve.png", "size": 20480, "creationDate": "2026-12-18"},
        {"name": "model_best.pt", "size": 50000000, "creationDate": "2026-12-18"},
    ]
    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(files_payload), stderr=""),
    )
    listed = list_kernel_output_files("lab", "luanthnh/demo", version=2)
    assert listed["ref"] == "luanthnh/demo/2"
    by_name = {f["name"]: f for f in listed["files"]}
    assert by_name["result.txt"]["kind"] == "text" and by_name["result.txt"]["previewable"] is True
    assert by_name["loss_curve.png"]["kind"] == "image" and by_name["loss_curve.png"]["previewable"] is True
    assert by_name["model_best.pt"]["kind"] == "binary" and by_name["model_best.pt"]["previewable"] is False

    # Binary files short-circuit without spawning a worker
    bin_res = preview_kernel_output_file("lab", "luanthnh/demo", "model_best.pt")
    assert bin_res["kind"] == "binary"

    # Text preview streams via worker
    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {
                    "profile": "lab",
                    "ref": "luanthnh/demo/2",
                    "filename": "result.txt",
                    "kind": "text",
                    "content": "accuracy=0.95\n",
                    "truncated": False,
                    "bytes_read": 14,
                }
            ),
            stderr="",
        ),
    )
    txt_res = preview_kernel_output_file("lab", "luanthnh/demo", "result.txt", version=2)
    assert txt_res["kind"] == "text" and "accuracy=0.95" in txt_res["content"]

    # Handles Next Page Token prefix from upstream `kernels files --format json`
    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout='Next Page Token = abc123==\n[{"name": "result.txt", "size": 10, "creationDate": "2026-12-18"}]\n',
            stderr="",
        ),
    )
    paged = list_kernel_output_files("lab", "luanthnh/demo")
    assert paged["has_more"] is True
    assert paged["files"][0]["name"] == "result.txt"


def test_ui_version_and_preview_endpoints(tmp_path, ui_server, monkeypatch):
    _add_lab(tmp_path)
    base_url, token = ui_server

    monkeypatch.setattr(
        "kgm.ui.get_kernel_versions",
        lambda profile, ref: {"profile": profile, "ref": ref, "latest_version": 4, "versions": [4, 3, 2, 1]},
    )
    monkeypatch.setattr(
        "kgm.ui.list_kernel_output_files",
        lambda profile, ref, version=None: {
            "profile": profile,
            "ref": f"{ref}/{version}" if version else ref,
            "files": [{"name": "metrics.json", "size": 42, "creationDate": "2026-12-18", "kind": "text", "previewable": True}],
        },
    )
    monkeypatch.setattr(
        "kgm.ui.preview_kernel_output_file",
        lambda profile, ref, filename, version=None: {
            "profile": profile,
            "ref": f"{ref}/{version}" if version else ref,
            "filename": filename,
            "kind": "text",
            "content": '{"dice": 0.91}',
            "truncated": False,
            "bytes_read": 14,
        },
    )

    st, ver_res = _req(base_url, "/api/kernels/versions", method="POST", token=token, body={"profile": "lab", "ref": "luanthnh/demo"})
    assert st == 200 and ver_res["versions"] == [4, 3, 2, 1]

    st, files_res = _req(base_url, "/api/kernels/files", method="POST", token=token, body={"profile": "lab", "ref": "luanthnh/demo", "version": 3})
    assert st == 200 and files_res["ref"] == "luanthnh/demo/3"

    st, prev_res = _req(
        base_url,
        "/api/kernels/preview",
        method="POST",
        token=token,
        body={"profile": "lab", "ref": "luanthnh/demo", "filename": "metrics.json", "version": 3},
    )
    assert st == 200 and prev_res["content"] == '{"dice": 0.91}'


def test_get_kernel_detail_and_ui_endpoint(tmp_path, ui_server, monkeypatch):
    _add_lab(tmp_path)
    base_url, token = ui_server

    detail_payload = {
        "profile": "lab",
        "ref": "luanthnh/demo",
        "title": "Demo",
        "latest_version": 2,
        "versions": [2, 1],
        "cells": [{"cell_type": "code", "execution_count": 1, "source": "print('hi')\n", "outputs": ["hi\n"]}],
        "inputs": {"datasets": ["owner/ds"], "kernels": [], "competitions": [], "models": []},
        "runtime": {"language": "python", "kernel_type": "notebook", "enable_gpu": True, "enable_tpu": False, "enable_internet": False, "is_private": True},
    }
    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(detail_payload), stderr=""),
    )
    res = get_kernel_detail("lab", "luanthnh/demo")
    assert res["cells"][0]["source"] == "print('hi')\n"
    assert res["inputs"]["datasets"] == ["owner/ds"]

    monkeypatch.setattr("kgm.ui.get_kernel_detail", lambda profile, ref: detail_payload)
    st, api_res = _req(
        base_url,
        "/api/kernels/detail",
        method="POST",
        token=token,
        body={"profile": "lab", "ref": "luanthnh/demo"},
    )
    assert st == 200 and api_res["runtime"]["enable_gpu"] is True

    bundle_payload = {
        "profile": "lab",
        "ref": "luanthnh/demo",
        "status": "COMPLETE",
        "entries": [{"stream": "stdout", "time": 1.0, "data": "ok\n"}],
        "raw_text": "ok\n",
        "files": [],
        "has_more": False,
        "detail": detail_payload,
    }
    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(bundle_payload), stderr=""),
    )
    b_res = get_kernel_bundle("lab", "luanthnh/demo")
    assert b_res["status"] == "COMPLETE" and b_res["detail"]["latest_version"] == 2

    monkeypatch.setattr("kgm.ui.get_kernel_bundle", lambda profile, ref, version=None, include_detail=True: bundle_payload)
    st, api_bundle = _req(
        base_url,
        "/api/kernels/bundle",
        method="POST",
        token=token,
        body={"profile": "lab", "ref": "luanthnh/demo", "include_detail": True},
    )
    assert st == 200 and api_bundle["raw_text"] == "ok\n"


def test_output_folder_tree_paths_and_ui_helpers(tmp_path, monkeypatch, ui_server):
    _add_lab(tmp_path)
    base_url, token = ui_server
    bundle_payload = {
        "profile": "lab",
        "ref": "luanthnh/demo",
        "status": "COMPLETE",
        "entries": [],
        "raw_text": "",
        "files": [
            {
                "name": "runs/fold1/metrics.json",
                "size": 512,
                "creationDate": "",
                "kind": "text",
                "previewable": True,
            },
            {
                "name": "runs/fold1/weights.pt",
                "size": 10240,
                "creationDate": "",
                "kind": "binary",
                "previewable": False,
            },
        ],
        "has_more": True,
    }
    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(bundle_payload), stderr=""),
    )
    b_res = get_kernel_bundle("lab", "luanthnh/demo", include_detail=False)
    assert b_res["files"][0]["name"] == "runs/fold1/metrics.json"
    assert b_res["has_more"] is True

    monkeypatch.setattr("kgm.ui.get_kernel_bundle", lambda profile, ref, version=None, include_detail=True: bundle_payload)
    st, api_bundle = _req(
        base_url,
        "/api/kernels/bundle",
        method="POST",
        token=token,
        body={"profile": "lab", "ref": "luanthnh/demo", "include_detail": False},
    )
    assert st == 200
    assert api_bundle["files"][0]["name"] == "runs/fold1/metrics.json"
    assert api_bundle["has_more"] is True

    from importlib.resources import files as pkg_files

    html = (pkg_files("kgm") / "ui_assets" / "index.html").read_text(encoding="utf-8")
    assert "buildOutputTree" in html
    assert "setAllOutputFolders" in html
    assert "renderMarkdown" in html


def test_active_sessions_scanner_and_api_endpoint(tmp_path, monkeypatch, ui_server):
    from kgm.kernels import list_all_sessions, list_profile_sessions

    _add_lab(tmp_path)
    base_url, token = ui_server

    worker_payload = {
        "profile": "lab",
        "checked": 2,
        "active": [
            {
                "profile": "lab",
                "ref": "luanthnh/train-unet",
                "title": "train-unet",
                "status": "RUNNING",
                "lastRunTime": "2026-12-19 01:00 UTC",
                "active": True,
            }
        ],
        "recent": [
            {
                "profile": "lab",
                "ref": "luanthnh/train-unet",
                "title": "train-unet",
                "status": "RUNNING",
                "lastRunTime": "2026-12-19 01:00 UTC",
                "active": True,
            },
            {
                "profile": "lab",
                "ref": "luanthnh/done-nb",
                "title": "done-nb",
                "status": "COMPLETE",
                "lastRunTime": "2026-12-18 09:00 UTC",
                "active": False,
            },
        ],
    }
    monkeypatch.setattr(
        "kgm.kernels.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(worker_payload), stderr=""),
    )

    one = list_profile_sessions("lab", limit=5)
    assert one["checked"] == 2 and one["active"][0]["status"] == "RUNNING"

    all_res = list_all_sessions(["lab"], limit=5)
    assert all_res["total_active"] == 1
    assert all_res["active_sessions"][0]["ref"] == "luanthnh/train-unet"

    monkeypatch.setattr("kgm.ui.list_all_sessions", lambda profiles=None, limit=8: all_res)
    st, api_res = _req(base_url, "/api/sessions", token=token)
    assert st == 200
    assert api_res["total_active"] == 1
    assert api_res["active_sessions"][0]["ref"] == "luanthnh/train-unet"

    from importlib.resources import files as pkg_files

    html = (pkg_files("kgm") / "ui_assets" / "index.html").read_text(encoding="utf-8")
    assert "btnSessions" in html
    assert "openSessionLogs" in html
