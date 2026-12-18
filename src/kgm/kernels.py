"""Subprocess-isolated Kaggle kernel/notebook helpers for ``kgm ui``."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from kgm.cli import ProfileError, load_profile

KERNEL_REF_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_STATUS_RE = re.compile(r"KernelWorkerStatus\.([A-Z_]+)")


def _validate_ref(ref: str) -> str:
    cleaned = ref.strip()
    if not KERNEL_REF_RE.fullmatch(cleaned):
        raise ProfileError(f"Invalid notebook ref: {ref!r} (expected owner/notebook-slug)")
    return cleaned


def _run_kgm(profile: str, cmd_args: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    load_profile(profile)
    command = [sys.executable, "-m", "kgm", "--profile", profile, *cmd_args]
    try:
        return subprocess.run(command, capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ProfileError(f"Command timed out after {timeout}s") from exc


def _failure_detail(result: subprocess.CompletedProcess[str], fallback: str) -> str:
    lines = (result.stderr or result.stdout or "").strip().splitlines()
    return lines[-1] if lines else fallback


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
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProfileError("Unexpected response from kernels list") from exc
    if not isinstance(items, list):
        return []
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


def get_kernel_status(profile: str, ref: str) -> dict:
    """Return normalized worker status for ``ref``."""
    cleaned_ref = _validate_ref(ref)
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


def get_kernel_logs(profile: str, ref: str) -> dict:
    """Fetch and parse execution logs (stdout/stderr) for ``ref``."""
    cleaned_ref = _validate_ref(ref)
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


def download_kernel_output(profile: str, ref: str, dest: str | None = None) -> dict:
    """Download output artifacts of ``ref`` into ``dest`` (or ``~/kaggle-outputs/<slug>``)."""
    cleaned_ref = _validate_ref(ref)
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
