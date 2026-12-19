"""Subprocess-isolated Kaggle kernel/notebook helpers for ``kgm ui``."""

from __future__ import annotations

import base64
import json
import mimetypes
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

from kgm.cli import ProfileError, configure, load_profile

KERNEL_REF_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+(?:/[1-9][0-9]*)?$")
_STATUS_RE = re.compile(r"KernelWorkerStatus\.([A-Z_]+)")
_ACTIVE_STATUSES = {"RUNNING", "QUEUED", "CANCEL_REQUESTED"}

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
_TEXT_EXTS = {
    ".txt",
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".md",
    ".log",
    ".yaml",
    ".yml",
    ".py",
    ".html",
    ".xml",
    ".cfg",
    ".ini",
    ".sh",
}
_TEXT_PREVIEW_LIMIT = 150 * 1024
_IMAGE_PREVIEW_LIMIT = 2 * 1024 * 1024


def _validate_ref(ref: str) -> str:
    cleaned = ref.strip()
    if not KERNEL_REF_RE.fullmatch(cleaned):
        raise ProfileError(f"Invalid notebook ref: {ref!r} (expected owner/notebook-slug)")
    return cleaned


def _base_ref(ref: str) -> str:
    cleaned = _validate_ref(ref)
    parts = cleaned.split("/")
    return f"{parts[0]}/{parts[1]}"


def build_kernel_ref(ref: str, version: int | str | None = None) -> str:
    """Return ``owner/slug`` or ``owner/slug/version`` after validating both parts."""
    cleaned = _validate_ref(ref)
    if version is None:
        return cleaned
    ver_str = str(version).strip()
    if not ver_str or ver_str.lower() == "latest":
        return _base_ref(cleaned)
    if not ver_str.isdigit() or int(ver_str) < 1:
        raise ProfileError(f"Invalid notebook version: {version!r}")
    return f"{_base_ref(cleaned)}/{int(ver_str)}"


def _classify_filename(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _TEXT_EXTS:
        return "text"
    return "binary"


def _run_kgm(profile: str, cmd_args: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    load_profile(profile)
    command = [sys.executable, "-m", "kgm", "--profile", profile, *cmd_args]
    try:
        return subprocess.run(command, capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ProfileError(f"Command timed out after {timeout}s") from exc


def _run_worker(args: list[str], *, timeout: int = 60) -> dict:
    command = [sys.executable, "-m", "kgm.kernels", *args]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ProfileError(f"Command timed out after {timeout}s") from exc
    if result.returncode != 0:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        raise ProfileError(lines[-1] if lines else "Kernel helper failed")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ProfileError("Unexpected output from kernel helper") from exc


def _failure_detail(result: subprocess.CompletedProcess[str], fallback: str) -> str:
    lines = (result.stderr or result.stdout or "").strip().splitlines()
    return lines[-1] if lines else fallback


def _extract_json_array(raw: str, error_label: str) -> tuple[list, str | None]:
    """Parse a JSON array from CLI output that may start with ``Next Page Token = ...``."""
    text = raw.strip()
    next_token: str | None = None
    if text.startswith("Next Page Token ="):
        first_line, _, rest = text.partition("\n")
        next_token = first_line.split("=", 1)[1].strip() or None
        text = rest.strip()
    bracket = text.find("[")
    if bracket > 0:
        text = text[bracket:]
    try:
        items = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProfileError(error_label) from exc
    if not isinstance(items, list):
        return [], next_token
    return items, next_token


def list_profile_kernels(profile: str, page_size: int = 15) -> list[dict]:
    """Return recent notebooks owned by ``profile`` sorted by last run time."""
    bounded = max(1, min(100, int(page_size)))
    result = _run_kgm(
        profile,
        ["kernels", "list", "--mine", "--sort-by", "dateRun", "--page-size", str(bounded), "--format", "json"],
        timeout=60,
    )
    if result.returncode != 0:
        raise ProfileError(_failure_detail(result, "Failed to list notebooks"))
    raw = result.stdout.strip()
    if not raw or raw.lower().startswith("no kernels found"):
        return []
    items, _next_token = _extract_json_array(raw, "Unexpected response from kernels list")
    kernels: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ref = str(item.get("ref") or "")
        if not ref:
            continue
        kernels.append(
            {
                "profile": profile,
                "ref": ref,
                "title": str(item.get("title") or ref.split("/", 1)[-1]),
                "author": str(item.get("author") or ""),
                "lastRunTime": str(item.get("lastRunTime") or ""),
                "url": f"https://www.kaggle.com/code/{ref}",
            }
        )
    return kernels


def get_kernel_versions(profile: str, ref: str) -> dict:
    """Return available version numbers (latest..1, capped at 50) for ``ref``."""
    load_profile(profile)
    base = _base_ref(ref)
    return _run_worker(["_versions", profile, base], timeout=45)


def get_kernel_detail(profile: str, ref: str) -> dict:
    """Return notebook cells, attached inputs, runtime flags, and versions for ``ref``."""
    load_profile(profile)
    base = _base_ref(ref)
    return _run_worker(["_detail", profile, base], timeout=45)


def get_kernel_bundle(
    profile: str,
    ref: str,
    version: int | str | None = None,
    *,
    include_detail: bool = True,
) -> dict:
    """Fetch detail, status, logs, and output file list in one isolated subprocess."""
    load_profile(profile)
    versioned_ref = build_kernel_ref(ref, version)
    flag = "1" if include_detail else "0"
    return _run_worker(["_bundle", profile, versioned_ref, flag], timeout=60)


def list_profile_sessions(profile: str, limit: int = 8) -> dict:
    """Scan recent notebooks of ``profile`` in an isolated subprocess and report running sessions."""
    load_profile(profile)
    bounded = max(1, min(20, int(limit)))
    return _run_worker(["_sessions", profile, str(bounded)], timeout=60)


def list_all_sessions(profiles: list[str] | None = None, limit: int = 8) -> dict:
    """Scan recent notebooks across selected (or all) profiles in parallel for active sessions."""
    from concurrent.futures import ThreadPoolExecutor

    from kgm.cli import list_profiles

    selected = profiles if profiles is not None else [p["name"] for p in list_profiles()]
    bounded = max(1, min(20, int(limit)))

    def _scan_one(name: str) -> dict:
        try:
            return list_profile_sessions(name, limit=bounded)
        except ProfileError as exc:
            return {
                "profile": name,
                "checked": 0,
                "active": [],
                "recent": [],
                "error": str(exc),
            }

    per_profile: list[dict] = []
    if selected:
        with ThreadPoolExecutor(max_workers=min(4, len(selected))) as pool:
            per_profile = list(pool.map(_scan_one, selected))

    flat_active: list[dict] = []
    for entry in per_profile:
        flat_active.extend(entry.get("active") or [])

    return {
        "profiles": per_profile,
        "active_sessions": flat_active,
        "total_active": len(flat_active),
    }


def get_kernel_status(profile: str, ref: str, version: int | str | None = None) -> dict:
    """Return normalized worker status for ``ref`` (optionally for a specific version)."""
    cleaned_ref = build_kernel_ref(ref, version)
    result = _run_kgm(profile, ["kernels", "status", cleaned_ref], timeout=45)
    if result.returncode != 0:
        raise ProfileError(_failure_detail(result, f"Failed to check status for {cleaned_ref}"))
    raw = result.stdout.strip()
    match = _STATUS_RE.search(raw)
    status = match.group(1) if match else "UNKNOWN"
    return {
        "profile": profile,
        "ref": cleaned_ref,
        "status": status,
        "raw": raw,
    }


def get_kernel_logs(profile: str, ref: str, version: int | str | None = None) -> dict:
    """Fetch and parse execution logs (stdout/stderr) for ``ref`` (optionally versioned)."""
    cleaned_ref = build_kernel_ref(ref, version)
    result = _run_kgm(profile, ["kernels", "logs", cleaned_ref], timeout=60)
    if result.returncode != 0:
        raise ProfileError(_failure_detail(result, f"Failed to fetch logs for {cleaned_ref}"))

    raw = result.stdout.strip()
    entries: list[dict] = []
    if raw:
        parsed = None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                entries.append(
                    {
                        "stream": str(item.get("stream_name") or "stdout"),
                        "time": item.get("time"),
                        "data": str(item.get("data") or ""),
                    }
                )
        else:
            for line in result.stdout.splitlines(keepends=True):
                entries.append({"stream": "stdout", "time": None, "data": line})

    raw_text = "".join(e["data"] for e in entries)
    return {
        "profile": profile,
        "ref": cleaned_ref,
        "entries": entries,
        "raw_text": raw_text,
    }


def list_kernel_output_files(profile: str, ref: str, version: int | str | None = None) -> dict:
    """List output files of ``ref`` without downloading any file contents."""
    cleaned_ref = build_kernel_ref(ref, version)
    result = _run_kgm(profile, ["kernels", "files", cleaned_ref, "--page-size", "100", "--format", "json"], timeout=60)
    if result.returncode != 0:
        raise ProfileError(_failure_detail(result, f"Failed to list output files for {cleaned_ref}"))
    raw = result.stdout.strip()
    if not raw or raw.lower().startswith("no files found"):
        return {"profile": profile, "ref": cleaned_ref, "files": [], "has_more": False}
    items, next_token = _extract_json_array(raw, "Unexpected response from kernels files")

    files: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if not name:
            continue
        kind = _classify_filename(name)
        files.append(
            {
                "name": name,
                "size": item.get("size"),
                "creationDate": str(item.get("creationDate") or ""),
                "kind": kind,
                "previewable": kind != "binary",
            }
        )
    return {"profile": profile, "ref": cleaned_ref, "files": files, "has_more": bool(next_token)}


def preview_kernel_output_file(
    profile: str,
    ref: str,
    filename: str,
    version: int | str | None = None,
) -> dict:
    """Stream-preview a single output file in memory (zero files written to disk)."""
    load_profile(profile)
    cleaned_ref = build_kernel_ref(ref, version)
    cleaned_name = filename.strip()
    if not cleaned_name or ".." in Path(cleaned_name).parts:
        raise ProfileError(f"Invalid output filename: {filename!r}")
    kind = _classify_filename(cleaned_name)
    if kind == "binary":
        return {
            "profile": profile,
            "ref": cleaned_ref,
            "filename": cleaned_name,
            "kind": "binary",
            "message": "Binary file cannot be previewed in browser.",
        }
    return _run_worker(["_preview", profile, cleaned_ref, cleaned_name], timeout=60)


def download_kernel_output(
    profile: str,
    ref: str,
    dest: str | None = None,
    version: int | str | None = None,
) -> dict:
    """Download output artifacts of ``ref`` into ``dest`` (or ``~/kaggle-outputs/<slug>``)."""
    cleaned_ref = build_kernel_ref(ref, version)
    out_dir = (
        Path(dest).expanduser().resolve()
        if dest and dest.strip()
        else (Path.home() / "kaggle-outputs" / cleaned_ref.replace("/", "__")).resolve()
    )
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ProfileError(f"Cannot create output directory {out_dir}: {exc.strerror or exc}") from exc

    result = _run_kgm(profile, ["kernels", "output", cleaned_ref, "-p", str(out_dir)], timeout=180)
    if result.returncode != 0:
        raise ProfileError(_failure_detail(result, f"Failed to download output for {cleaned_ref}"))

    files = sorted(p.name for p in out_dir.iterdir() if p.is_file())
    return {
        "profile": profile,
        "ref": cleaned_ref,
        "path": str(out_dir),
        "files": files,
        "output": result.stdout.strip(),
    }


def _worker_versions(profile: str, base_ref: str) -> dict:
    configure(profile)
    from kaggle.api.kaggle_api_extended import KaggleApi
    from kagglesdk.kernels.types.kernels_api_service import (
        ApiGetKernelRequest,
        ApiListKernelSessionOutputRequest,
    )

    api = KaggleApi()
    api.authenticate()
    owner, slug = base_ref.split("/", 1)
    with api.build_kaggle_client() as client:
        req = ApiGetKernelRequest()
        req.user_name = owner
        req.kernel_slug = slug
        resp = client.kernels.kernels_api_client.get_kernel(req)
    latest = int(getattr(resp.metadata, "current_version_number", 0) or 0)
    versions = list(range(latest, max(0, latest - 50), -1)) if latest > 0 else []
    return {
        "profile": profile,
        "ref": base_ref,
        "latest_version": latest,
        "versions": versions,
    }


def _worker_preview(profile: str, versioned_ref: str, filename: str) -> dict:
    import requests

    configure(profile)
    from kaggle.api.kaggle_api_extended import KaggleApi
    from kagglesdk.kernels.types.kernels_api_service import ApiListKernelSessionOutputRequest

    api = KaggleApi()
    api.authenticate()
    owner, slug, ver = api.parse_kernel_string(versioned_ref)

    target_url: str | None = None
    page_token: str | None = None
    with api.build_kaggle_client() as client:
        while True:
            req = ApiListKernelSessionOutputRequest()
            req.user_name = owner
            req.kernel_slug = slug
            if ver:
                req.version_label = api._kernel_version_label(ver)
            api._set_paging(req, 100, page_token)
            resp = client.kernels.kernels_api_client.list_kernel_session_output(req)
            for item in resp.files or []:
                if getattr(item, "file_name", None) == filename:
                    target_url = getattr(item, "url", None)
                    break
            if target_url or not getattr(resp, "nextPageToken", None):
                break
            page_token = resp.nextPageToken

    if not target_url:
        raise ProfileError(f"Output file {filename!r} not found in {versioned_ref}")

    kind = _classify_filename(filename)
    limit = _IMAGE_PREVIEW_LIMIT if kind == "image" else _TEXT_PREVIEW_LIMIT
    buf = bytearray()
    truncated = False
    with requests.get(target_url, stream=True, timeout=30) as resp:
        resp.raise_for_status()
        for chunk in resp.iter_content(chunk_size=16384):
            if not chunk:
                continue
            remaining = limit - len(buf)
            if remaining <= 0:
                truncated = True
                break
            if len(chunk) > remaining:
                buf.extend(chunk[:remaining])
                truncated = True
                break
            buf.extend(chunk)

    if kind == "image":
        if truncated:
            return {
                "profile": profile,
                "ref": versioned_ref,
                "filename": filename,
                "kind": "too_large",
                "message": "Image exceeds 2 MB preview limit.",
            }
        mime, _ = mimetypes.guess_type(filename)
        resolved_mime = mime or "image/png"
        b64 = base64.b64encode(bytes(buf)).decode("ascii")
        return {
            "profile": profile,
            "ref": versioned_ref,
            "filename": filename,
            "kind": "image",
            "mime": resolved_mime,
            "data_url": f"data:{resolved_mime};base64,{b64}",
        }

    return {
        "profile": profile,
        "ref": versioned_ref,
        "filename": filename,
        "kind": "text",
        "content": bytes(buf).decode("utf-8", errors="replace"),
        "truncated": truncated,
        "bytes_read": len(buf),
    }


def _parse_notebook_cells(source: str) -> list[dict]:
    """Parse ``resp.blob.source`` into normalized notebook cells."""
    raw = (source or "").strip()
    if not raw:
        return []
    if raw.startswith("{"):
        try:
            nb = json.loads(raw)
        except json.JSONDecodeError:
            nb = None
        if isinstance(nb, dict) and isinstance(nb.get("cells"), list):
            cells: list[dict] = []
            for idx, cell in enumerate(nb["cells"], start=1):
                if not isinstance(cell, dict):
                    continue
                src = cell.get("source", "")
                if isinstance(src, list):
                    src_text = "".join(str(line) for line in src)
                else:
                    src_text = str(src or "")
                outputs: list[str] = []
                for out in cell.get("outputs") or []:
                    if not isinstance(out, dict):
                        continue
                    if "text" in out:
                        t = out["text"]
                        outputs.append("".join(str(x) for x in t) if isinstance(t, list) else str(t))
                    elif isinstance(out.get("data"), dict) and "text/plain" in out["data"]:
                        tp = out["data"]["text/plain"]
                        outputs.append("".join(str(x) for x in tp) if isinstance(tp, list) else str(tp))
                cells.append(
                    {
                        "cell_type": str(cell.get("cell_type") or "code"),
                        "execution_count": cell.get("execution_count") if cell.get("execution_count") is not None else idx,
                        "source": src_text,
                        "outputs": outputs,
                    }
                )
            return cells
    return [{"cell_type": "code", "execution_count": 1, "source": source, "outputs": []}]


def _worker_detail(profile: str, base_ref: str) -> dict:
    configure(profile)
    from kaggle.api.kaggle_api_extended import KaggleApi
    from kagglesdk.kernels.types.kernels_api_service import (
        ApiGetKernelRequest,
        ApiListKernelSessionOutputRequest,
    )

    api = KaggleApi()
    api.authenticate()
    owner, slug = base_ref.split("/", 1)
    with api.build_kaggle_client() as client:
        req = ApiGetKernelRequest()
        req.user_name = owner
        req.kernel_slug = slug
        resp = client.kernels.kernels_api_client.get_kernel(req)

    meta = resp.metadata
    blob = resp.blob
    latest = int(getattr(meta, "current_version_number", 0) or 0)
    versions = list(range(latest, max(0, latest - 50), -1)) if latest > 0 else []
    cells = _parse_notebook_cells(str(getattr(blob, "source", "") or ""))
    inputs = {
        "datasets": [str(x) for x in (getattr(meta, "dataset_data_sources", None) or [])],
        "kernels": [str(x) for x in (getattr(meta, "kernel_data_sources", None) or [])],
        "competitions": [str(x) for x in (getattr(meta, "competition_data_sources", None) or [])],
        "models": [str(x) for x in (getattr(meta, "model_data_sources", None) or [])],
    }
    runtime = {
        "language": str(getattr(meta, "language", "") or getattr(blob, "language", "") or "python"),
        "kernel_type": str(getattr(meta, "kernel_type", "") or getattr(blob, "kernel_type", "") or "notebook"),
        "enable_gpu": bool(getattr(meta, "enable_gpu", False)),
        "enable_tpu": bool(getattr(meta, "enable_tpu", False)),
        "enable_internet": bool(getattr(meta, "enable_internet", False)),
        "is_private": bool(getattr(meta, "is_private", False)),
        "machine_shape": str(getattr(meta, "machine_shape", "") or ""),
        "docker_image": str(getattr(meta, "docker_image", "") or ""),
    }
    return {
        "profile": profile,
        "ref": base_ref,
        "title": str(getattr(meta, "title", "") or base_ref.split("/", 1)[-1]),
        "latest_version": latest,
        "versions": versions,
        "cells": cells,
        "inputs": inputs,
        "runtime": runtime,
    }


def _parse_logs_payload(raw_stdout: str) -> tuple[list[dict], str]:
    raw = raw_stdout.strip()
    entries: list[dict] = []
    if raw:
        parsed = None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                entries.append(
                    {
                        "stream": str(item.get("stream_name") or "stdout"),
                        "time": item.get("time"),
                        "data": str(item.get("data") or ""),
                    }
                )
        else:
            for line in raw_stdout.splitlines(keepends=True):
                entries.append({"stream": "stdout", "time": None, "data": line})
    return entries, "".join(e["data"] for e in entries)


def _worker_bundle(profile: str, versioned_ref: str, include_detail: bool) -> dict:
    configure(profile)
    from kaggle.api.kaggle_api_extended import KaggleApi
    from kagglesdk.kernels.types.kernels_api_service import (
        ApiGetKernelRequest,
        ApiListKernelSessionOutputRequest,
    )

    api = KaggleApi()
    api.authenticate()
    base = _base_ref(versioned_ref)
    owner, slug = base.split("/", 1)

    detail: dict | None = None
    if include_detail:
        with api.build_kaggle_client() as client:
            req = ApiGetKernelRequest()
            req.user_name = owner
            req.kernel_slug = slug
            resp = client.kernels.kernels_api_client.get_kernel(req)
        meta = resp.metadata
        blob = resp.blob
        latest = int(getattr(meta, "current_version_number", 0) or 0)
        versions = list(range(latest, max(0, latest - 50), -1)) if latest > 0 else []
        detail = {
            "title": str(getattr(meta, "title", "") or slug),
            "latest_version": latest,
            "versions": versions,
            "cells": _parse_notebook_cells(str(getattr(blob, "source", "") or "")),
            "inputs": {
                "datasets": [str(x) for x in (getattr(meta, "dataset_data_sources", None) or [])],
                "kernels": [str(x) for x in (getattr(meta, "kernel_data_sources", None) or [])],
                "competitions": [str(x) for x in (getattr(meta, "competition_data_sources", None) or [])],
                "models": [str(x) for x in (getattr(meta, "model_data_sources", None) or [])],
            },
            "runtime": {
                "language": str(getattr(meta, "language", "") or getattr(blob, "language", "") or "python"),
                "kernel_type": str(getattr(meta, "kernel_type", "") or getattr(blob, "kernel_type", "") or "notebook"),
                "enable_gpu": bool(getattr(meta, "enable_gpu", False)),
                "enable_tpu": bool(getattr(meta, "enable_tpu", False)),
                "enable_internet": bool(getattr(meta, "enable_internet", False)),
                "is_private": bool(getattr(meta, "is_private", False)),
                "machine_shape": str(getattr(meta, "machine_shape", "") or ""),
                "docker_image": str(getattr(meta, "docker_image", "") or ""),
            },
        }

    status_resp = api.kernels_status(versioned_ref)
    raw_status = str(getattr(status_resp, "status", "") or status_resp or "")
    match = _STATUS_RE.search(raw_status)
    status = match.group(1) if match else (raw_status.split(".")[-1] if "." in raw_status else (raw_status or "UNKNOWN"))

    try:
        logs_raw = api.kernels_logs(versioned_ref) or ""
        entries, raw_text = _parse_logs_payload(str(logs_raw))
    except Exception as exc:  # noqa: BLE001 - still return status/files even if logs are unavailable
        entries, raw_text = [{"stream": "stderr", "time": None, "data": f"{exc}\n"}], f"{exc}\n"

    files_list: list[dict] = []
    has_more = False
    meta_items: list = []
    meta_has_more = False
    try:
        files_resp = api.kernels_list_files(versioned_ref, page_size=100)
        if files_resp is not None:
            meta_has_more = bool(getattr(files_resp, "nextPageToken", None))
            meta_items = list(getattr(files_resp, "files", None) or [])
    except Exception:  # noqa: BLE001
        meta_items = []

    try:
        _, _, ver = api.parse_kernel_string(versioned_ref)
        session_items: list = []
        page_token: str | None = None
        max_pages = 5
        with api.build_kaggle_client() as client:
            for _ in range(max_pages):
                out_req = ApiListKernelSessionOutputRequest()
                out_req.user_name = owner
                out_req.kernel_slug = slug
                if ver:
                    out_req.version_label = api._kernel_version_label(ver)
                api._set_paging(out_req, 100, page_token)
                out_resp = client.kernels.kernels_api_client.list_kernel_session_output(out_req)
                session_items.extend(getattr(out_resp, "files", None) or [])
                page_token = getattr(out_resp, "nextPageToken", None) or getattr(out_resp, "next_page_token", None) or None
                if not page_token:
                    break
        has_more = bool(page_token)
        for idx, item in enumerate(session_items):
            name = str(getattr(item, "file_name", "") or "")
            if not name:
                continue
            size = None
            creation_date = ""
            if idx < len(meta_items):
                m_item = meta_items[idx]
                if PurePosixPath(name).name == str(getattr(m_item, "name", "") or ""):
                    size = getattr(m_item, "totalBytes", None) if hasattr(m_item, "totalBytes") else getattr(m_item, "size", None)
                    creation_date = str(getattr(m_item, "creationDate", "") or "")
            kind = _classify_filename(name)
            files_list.append(
                {
                    "name": name,
                    "size": size,
                    "creationDate": creation_date,
                    "kind": kind,
                    "previewable": kind != "binary",
                }
            )
    except Exception:  # noqa: BLE001
        files_list = []

    if not files_list and meta_items:
        has_more = meta_has_more
        for item in meta_items:
            name = str(getattr(item, "name", "") or "")
            if not name:
                continue
            kind = _classify_filename(name)
            files_list.append(
                {
                    "name": name,
                    "size": getattr(item, "totalBytes", None) if hasattr(item, "totalBytes") else getattr(item, "size", None),
                    "creationDate": str(getattr(item, "creationDate", "") or ""),
                    "kind": kind,
                    "previewable": kind != "binary",
                }
            )

    return {
        "profile": profile,
        "ref": versioned_ref,
        "status": status,
        "entries": entries,
        "raw_text": raw_text,
        "files": files_list,
        "has_more": has_more,
        **({"detail": detail} if detail is not None else {}),
    }


def _worker_sessions(profile: str, limit: int = 8) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    configure(profile)
    from kaggle.api.kaggle_api_extended import KaggleApi

    api = KaggleApi()
    api.authenticate()
    kernels = list(api.kernels_list(mine=True, sort_by="dateRun", page_size=max(1, min(20, int(limit)))) or [])

    def _check_one(k: object) -> dict:
        ref = str(getattr(k, "ref", "") or "")
        title = str(getattr(k, "title", "") or ref)
        last_run = str(getattr(k, "last_run_time", "") or getattr(k, "lastRunTime", "") or "")
        status = "UNKNOWN"
        failure_msg = ""
        if ref:
            try:
                st_resp = api.kernels_status(ref)
                raw_status = str(getattr(st_resp, "status", "") or st_resp or "")
                m = _STATUS_RE.search(raw_status)
                status = (
                    m.group(1)
                    if m
                    else (raw_status.split(".")[-1] if "." in raw_status else (raw_status or "UNKNOWN"))
                )
                failure_msg = str(getattr(st_resp, "failure_message", "") or getattr(st_resp, "failureMessage", "") or "")
            except Exception:  # noqa: BLE001 - draft or inaccessible kernels return 404
                status = "UNKNOWN"
        return {
            "profile": profile,
            "ref": ref,
            "title": title,
            "status": status,
            "lastRunTime": last_run,
            "active": status in _ACTIVE_STATUSES,
            **({"failureMessage": failure_msg} if failure_msg else {}),
        }

    rows: list[dict] = []
    if kernels:
        with ThreadPoolExecutor(max_workers=min(4, len(kernels))) as pool:
            rows = list(pool.map(_check_one, kernels))

    return {
        "profile": profile,
        "checked": len(rows),
        "active": [r for r in rows if r["active"]],
        "recent": rows,
    }


def _main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "_versions":
        print(json.dumps(_worker_versions(argv[1], argv[2])))
        return 0
    if len(argv) == 3 and argv[0] == "_detail":
        print(json.dumps(_worker_detail(argv[1], argv[2])))
        return 0
    if len(argv) == 4 and argv[0] == "_bundle":
        print(json.dumps(_worker_bundle(argv[1], argv[2], argv[3] == "1")))
        return 0
    if len(argv) == 4 and argv[0] == "_preview":
        print(json.dumps(_worker_preview(argv[1], argv[2], argv[3])))
        return 0
    if len(argv) == 3 and argv[0] == "_sessions":
        print(json.dumps(_worker_sessions(argv[1], int(argv[2]))))
        return 0
    print("Invalid kgm.kernels invocation", file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover
    try:
        raise SystemExit(_main(sys.argv[1:]))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
