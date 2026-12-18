"""Tests for subprocess-isolated notebook & log helpers and UI endpoints."""

import json
import subprocess
import threading
import urllib.error
import urllib.request

import pytest

from kgm.cli import ProfileError, save_profile
from kgm.kernels import (
    download_kernel_output,
    get_kernel_logs,
    get_kernel_status,
    list_profile_kernels,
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
        lambda profile, ref: {"profile": profile, "ref": ref, "status": "COMPLETE", "raw": "ok"},
    )
    monkeypatch.setattr(
        "kgm.ui.get_kernel_logs",
        lambda profile, ref: {
            "profile": profile,
            "ref": ref,
            "entries": [{"stream": "stdout", "time": 2.5, "data": "hello\n"}],
            "raw_text": "hello\n",
        },
    )
    monkeypatch.setattr(
        "kgm.ui.download_kernel_output",
        lambda profile, ref, dest=None: {"profile": profile, "ref": ref, "path": "/tmp/out", "files": ["a.csv"], "output": ""},
    )

    st, listed = _req(base_url, "/api/kernels?profile=lab&page_size=10", token=token)
    assert st == 200 and listed["kernels"][0]["ref"] == "luanthnh/demo"

    st, status_res = _req(base_url, "/api/kernels/status", method="POST", token=token, body={"profile": "lab", "ref": "luanthnh/demo"})
    assert st == 200 and status_res["status"] == "COMPLETE"

    st, log_res = _req(base_url, "/api/kernels/logs", method="POST", token=token, body={"profile": "lab", "ref": "luanthnh/demo"})
    assert st == 200 and log_res["entries"][0]["data"] == "hello\n"

    st, out_res = _req(base_url, "/api/kernels/output", method="POST", token=token, body={"profile": "lab", "ref": "luanthnh/demo"})
    assert st == 200 and out_res["files"] == ["a.csv"]
