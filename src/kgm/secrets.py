"""Essential developer secrets manager for ``kgm`` (GitHub, HF, W&B, OpenAI, Gemini, etc.).

Secrets are stored in ``<store>/secrets.json`` with owner-only permissions
(``0600``) and are never printed in plain text by ``list`` commands or UI
listing endpoints.
"""

from __future__ import annotations

import argparse
import getpass
import json
import re
import shlex
from datetime import datetime, timezone
from pathlib import Path

from kgm.cli import ProfileError, _ensure_private_dir, atomic_write, root

SECRET_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")

SECRET_PRESETS: list[dict[str, str]] = [
    {
        "key": "GITHUB_TOKEN",
        "label": "GitHub Token",
        "placeholder": "ghp_... / github_pat_...",
    },
    {
        "key": "HF_TOKEN",
        "label": "Hugging Face Token",
        "placeholder": "hf_...",
    },
    {
        "key": "WANDB_API_KEY",
        "label": "Weights & Biases API Key",
        "placeholder": "40-char API key",
    },
    {
        "key": "OPENAI_API_KEY",
        "label": "OpenAI API Key",
        "placeholder": "sk-...",
    },
    {
        "key": "GEMINI_API_KEY",
        "label": "Google Gemini API Key",
        "placeholder": "AIza...",
    },
]

_PRESET_LABELS: dict[str, str] = {item["key"]: item["label"] for item in SECRET_PRESETS}


def secrets_file() -> Path:
    """Path to the encrypted-at-rest-by-permissions secrets JSON store."""
    return root() / "secrets.json"


def _validate_key(key: str) -> str:
    cleaned = key.strip()
    if not SECRET_KEY_RE.fullmatch(cleaned):
        raise ProfileError(
            f"Invalid secret key: {key!r} "
            "(use uppercase letters, digits, and '_' starting with A-Z, e.g. GITHUB_TOKEN)"
        )
    return cleaned


def _validate_value(value: str) -> str:
    if not isinstance(value, str):
        raise ProfileError("Secret value must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ProfileError("Secret value cannot be empty")
    if "\n" in cleaned or "\r" in cleaned:
        raise ProfileError("Secret value must be a single line (no newlines)")
    return cleaned


def mask_secret(value: str) -> str:
    """Return a masked preview of a secret value without exposing the full key."""
    if len(value) <= 8:
        return "•" * max(6, len(value))
    return f"{value[:4]}••••{value[-4:]}"


def _read_store() -> dict[str, dict[str, str]]:
    path = secrets_file()
    if path.is_symlink():
        raise ProfileError(f"{path} is a symlink; symlinked secrets files are not supported")
    if not path.exists():
        return {}
    if not path.is_file():
        raise ProfileError(f"{path} exists and is not a regular file")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ProfileError(f"Cannot read {path}: {exc}") from exc
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProfileError(f"{path} is not valid JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise ProfileError(f"{path} must contain a JSON object")

    cleaned: dict[str, dict[str, str]] = {}
    for key, entry in data.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        val = entry.get("value")
        if not isinstance(val, str) or not val:
            continue
        cleaned[key] = {
            "value": val,
            "label": str(entry.get("label") or _PRESET_LABELS.get(key) or key),
            "updated_at": str(entry.get("updated_at") or ""),
        }
    return cleaned


def _write_store(data: dict[str, dict[str, str]]) -> None:
    _ensure_private_dir(root())
    path = secrets_file()
    if path.is_symlink():
        raise ProfileError(f"{path} is a symlink; symlinked secrets files are not supported")
    atomic_write(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def list_secrets() -> list[dict]:
    """Return all stored secrets with masked previews (never raw values)."""
    store = _read_store()
    result: list[dict] = []
    for key in sorted(store):
        entry = store[key]
        result.append(
            {
                "key": key,
                "label": entry["label"],
                "masked": mask_secret(entry["value"]),
                "updated_at": entry["updated_at"],
                "preset": key in _PRESET_LABELS,
            }
        )
    return result


def set_secret(key: str, value: str, label: str | None = None) -> dict:
    """Create or update a secret in ``secrets.json`` with ``0600`` permissions."""
    norm_key = _validate_key(key)
    norm_val = _validate_value(value)
    store = _read_store()
    updated = norm_key in store
    resolved_label = (label.strip() if label else "") or _PRESET_LABELS.get(norm_key) or norm_key
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    store[norm_key] = {
        "value": norm_val,
        "label": resolved_label,
        "updated_at": timestamp,
    }
    _write_store(store)
    return {
        "key": norm_key,
        "label": resolved_label,
        "masked": mask_secret(norm_val),
        "updated_at": timestamp,
        "preset": norm_key in _PRESET_LABELS,
        "updated": updated,
    }


def get_secret_value(key: str) -> str:
    """Return the raw secret value for ``key`` or raise ``ProfileError``."""
    norm_key = _validate_key(key)
    store = _read_store()
    if norm_key not in store:
        raise ProfileError(f"Unknown secret: {norm_key} (see 'kgm secrets list')")
    return store[norm_key]["value"]


def remove_secret(key: str) -> None:
    """Delete ``key`` from the secrets store."""
    norm_key = _validate_key(key)
    store = _read_store()
    if norm_key not in store:
        raise ProfileError(f"Unknown secret: {norm_key}")
    del store[norm_key]
    _write_store(store)


def format_secrets_env(keys: list[str] | None = None) -> str:
    """Format ``export KEY='value'`` lines for shell ``eval``."""
    store = _read_store()
    if keys:
        selected = [_validate_key(k) for k in keys]
        for key in selected:
            if key not in store:
                raise ProfileError(f"Unknown secret: {key}")
    else:
        selected = sorted(store)
    return "\n".join(f"export {key}={shlex.quote(store[key]['value'])}" for key in selected)


def secrets_cli(argv: list[str]) -> int:
    """CLI handler for ``kgm secrets``."""
    parser = argparse.ArgumentParser(
        prog="kgm secrets",
        description="Manage essential developer secret keys (GITHUB_TOKEN, HF_TOKEN, etc.).",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    list_parser = sub.add_parser("list", help="list saved secrets (masked)")
    list_parser.add_argument("--json", action="store_true", help="machine-readable output")

    set_parser = sub.add_parser("set", help="add or update a secret (prompts securely)")
    set_parser.add_argument("key", help="environment variable name (e.g. GITHUB_TOKEN)")
    set_parser.add_argument("--label", help="optional human-friendly label")

    remove_parser = sub.add_parser("remove", help="delete a saved secret")
    remove_parser.add_argument("key", help="secret key name")
    remove_parser.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")

    env_parser = sub.add_parser(
        "env", help="print shell export statements for eval (outputs raw secret values)"
    )
    env_parser.add_argument("keys", nargs="*", help="specific secret keys (default: all)")

    args = parser.parse_args(argv)

    if args.action == "list":
        items = list_secrets()
        if args.json:
            print(json.dumps(items, indent=2))
        elif not items:
            print("No secrets yet. Add one with: kgm secrets set GITHUB_TOKEN")
        else:
            for item in items:
                print(f"  {item['key']:<22} {item['masked']:<18} {item['label']}")
        return 0

    if args.action == "set":
        norm_key = _validate_key(args.key)
        value = getpass.getpass(f"Value for {norm_key}: ").strip()
        info = set_secret(norm_key, value, label=args.label)
        print(f"{'Updated' if info['updated'] else 'Added'} secret {info['key']} ({info['masked']})")
        return 0

    if args.action == "remove":
        norm_key = _validate_key(args.key)
        store = _read_store()
        if norm_key not in store:
            raise ProfileError(f"Unknown secret: {norm_key}")
        if not args.yes and input(f"Remove secret {norm_key}? [y/N] ").strip().lower() not in {"y", "yes"}:
            print("Aborted")
            return 0
        remove_secret(norm_key)
        print(f"Removed secret {norm_key}")
        return 0

    if args.action == "env":
        output = format_secrets_env(args.keys or None)
        if output:
            print(output)
        return 0

    parser.error(f"unknown action {args.action!r}")  # pragma: no cover
    return 2
