"""Kaggle Manager CLI (``kgm``): profile-aware front end for Kaggle CLI.

The full official Kaggle CLI (vendored under ``kaggle/``, Apache-2.0) does all
Kaggle work: competitions, datasets, kernels/notebooks, models, files, forums,
benchmarks, config, auth, quota and search. This module adds the profile
directory design of kaggle-switch (MIT): each authorized account lives in its
own owner-only directory and a command runs as exactly one selected profile.

Isolation rules, enforced before any upstream code is imported:

* every inherited ``KAGGLE_*`` variable is dropped, so a stray
  ``KAGGLE_USERNAME``/``KAGGLE_KEY``/``KAGGLE_API_TOKEN`` in the shell can
  never override the selected profile;
* ``KAGGLE_CONFIG_DIR`` points at the profile directory, so config and the
  access-token username cache are per-profile too;
* ``KGM_MANAGED_PROFILE=1`` tells the vendored CLI to refuse every fallback
  (another token file, OAuth credentials, anonymous access) if the selected
  profile's own credential does not authenticate. A command either runs as
  the profile you picked or it fails -- it never silently runs as somebody
  else.

Profiles are for authorized accounts of distinct people, or a personal plus an
organisation account. Kaggle allows one account per person; do not use
profiles to get around GPU or submission limits. There is deliberately no
automatic rotation or quota-based switching.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import getpass
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from kgm import __version__

TOKEN_RE = re.compile(r"KGAT_[0-9a-fA-F]{32}")
LEGACY_KEY_RE = re.compile(r"[0-9a-fA-F]{32}")
PROFILE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
USERNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

UPSTREAM_COMMANDS = (
    "competitions (c), datasets (d), kernels (k), models (m), files, "
    "forums (f), benchmarks (b), config, auth, quota, search"
)

# Config keys that are credentials. Changing them inside a managed profile
# would corrupt the profile, so they are managed only via `kgm accounts`.
_CREDENTIAL_CONFIG_KEYS = {"username", "key", "token", "api_token", "apiToken"}
_UPSTREAM_GLOBAL_FLAGS = {"-W", "--no-warn", "--debug"}


class ProfileError(ValueError):
    """A profile problem the user can fix; shown without a traceback."""


# --------------------------------------------------------------------------
# Locations
# --------------------------------------------------------------------------


def root() -> Path:
    """Directory holding all profiles.

    ``KGM_HOME`` wins, then ``KGS_HOME`` so an existing kaggle-switch store
    is reused as-is, then ``$XDG_CONFIG_HOME/kaggle-accounts``.
    """
    configured = os.environ.get("KGM_HOME") or os.environ.get("KGS_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return (base / "kaggle-accounts").resolve()


def profile_path(name: str) -> Path:
    if not name or not PROFILE_NAME_RE.fullmatch(name) or name in {".", ".."}:
        raise ProfileError(
            f"Invalid profile name: {name!r} "
            "(letters, digits, '.', '_' and '-', starting with a letter or digit)"
        )
    path = root() / name
    if path.is_symlink():
        raise ProfileError(f"Profile {name!r} is a symlink; symlinked profiles are not supported")
    return path


# Backwards-compatible alias (the first scaffold exposed ``profile()``).
profile = profile_path


def _ensure_private_dir(path: Path) -> None:
    if path.exists() and not path.is_dir():
        raise ProfileError(f"{path} exists and is not a directory")
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix":
            # Tighten a pre-existing loose directory we now store credentials in.
            os.chmod(path, 0o700)
    except OSError as exc:
        raise ProfileError(f"Cannot create profile directory {path}: {exc.strerror or exc}") from exc


def atomic_write(path: Path, value: str) -> None:
    """Write ``value`` to ``path`` atomically with owner-only permissions."""
    try:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    except OSError as exc:
        raise ProfileError(f"Cannot write {path}: {exc.strerror or exc}") from exc
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value)
        os.replace(tmp, path)
    except OSError as exc:
        raise ProfileError(f"Cannot write {path}: {exc.strerror or exc}") from exc
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _remove_file(path: Path) -> None:
    try:
        path.unlink()
    except OSError as exc:
        raise ProfileError(f"Cannot remove {path}: {exc.strerror or exc}") from exc


# --------------------------------------------------------------------------
# Credentials
# --------------------------------------------------------------------------


def _read_credential_file(path: Path) -> str:
    if path.is_symlink():
        raise ProfileError(f"{path} is a symlink; symlinked credential files are not supported")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ProfileError(f"Cannot read {path}: {exc}") from exc


def _parse_legacy_json(text: str, source: str) -> dict:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProfileError(f"{source} is not valid JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise ProfileError(f"{source} must contain a JSON object")
    return data


def _validate_legacy(username: object, key: object, source: str) -> tuple[str, str]:
    if not isinstance(username, str) or not USERNAME_RE.fullmatch(username.strip()):
        raise ProfileError(f"{source}: missing or invalid 'username'")
    if not isinstance(key, str) or not LEGACY_KEY_RE.fullmatch(key.strip()):
        raise ProfileError(
            f"{source}: 'key' must be the 32-character legacy API key "
            "(a KGAT_ token belongs in an access_token file, not kaggle.json)"
        )
    return username.strip(), key.strip()


def load_profile(name: str) -> dict:
    """Return validated profile info. Secrets stay inside the returned dict
    only under ``_secret`` and are never printed by this module."""
    path = profile_path(name)
    if not path.is_dir():
        raise ProfileError(f"Unknown profile: {name} (see 'kgm accounts list')")

    token_file = path / "access_token"
    json_file = path / "kaggle.json"
    settings: dict = {}
    legacy: tuple[str, str] | None = None
    if json_file.is_file():
        settings = _parse_legacy_json(_read_credential_file(json_file), str(json_file))
        if "username" in settings or "key" in settings:
            legacy = _validate_legacy(settings.get("username"), settings.get("key"), str(json_file))

    token: str | None = None
    if token_file.is_file():
        token = _read_credential_file(token_file).strip()
        if not TOKEN_RE.fullmatch(token):
            raise ProfileError(
                f"{token_file} does not contain a valid KGAT_ API token; "
                f"re-add the profile with 'kgm accounts add {name} --token --force'"
            )

    if token and legacy:
        raise ProfileError(
            f"Profile {name!r} has both access_token and legacy kaggle.json credentials; "
            f"keep one by re-adding it with 'kgm accounts add {name} --force ...'"
        )
    if token:
        return {"name": name, "path": path, "type": "token", "username": None, "_secret": token}
    if legacy:
        username, key = legacy
        return {"name": name, "path": path, "type": "legacy", "username": username, "_secret": key}
    raise ProfileError(
        f"Profile {name!r} has no credentials (expected access_token or kaggle.json); "
        f"re-add it with 'kgm accounts add {name} --force ...'"
    )


def list_profiles() -> list[dict]:
    base = root()
    if not base.is_dir():
        return []
    try:
        entries = sorted(base.iterdir())
    except OSError as exc:
        # Never report an unreadable store as "no profiles": callers use the
        # empty list to decide whether ambient auth may run.
        raise ProfileError(f"Cannot read profile store {base}: {exc.strerror or exc}") from exc
    profiles = []
    for entry in entries:
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            profiles.append(load_profile(entry.name))
        except ProfileError as exc:
            profiles.append(
                {"name": entry.name, "path": entry, "type": "invalid", "username": None, "error": str(exc)}
            )
    return profiles


def _current_marker() -> str | None:
    """Raw name stored in the .current marker, whether it still loads or not."""
    marker = root() / ".current"
    if marker.is_symlink() or not marker.is_file():
        return None
    try:
        name = marker.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return name or None


def current() -> str | None:
    name = _current_marker()
    if not name:
        return None
    try:
        load_profile(name)
    except ProfileError:
        return None
    return name


def _set_current(name: str) -> None:
    _ensure_private_dir(root())
    atomic_write(root() / ".current", name + "\n")


def configure(name: str, environ: dict | None = None) -> dict:
    """Point the process environment at profile ``name`` and nothing else."""
    info = load_profile(name)
    env = os.environ if environ is None else environ
    for key in [k for k in env if k.startswith("KAGGLE_") or k in {"KGM_MANAGED_PROFILE", "KGM_PROFILE", "KGM_PROFILE_TYPE"}]:
        del env[key]
    env["KAGGLE_CONFIG_DIR"] = str(info["path"])
    env["KGM_MANAGED_PROFILE"] = "1"
    env["KGM_PROFILE"] = name
    env["KGM_PROFILE_TYPE"] = info["type"]
    if info["type"] == "token":
        env["KAGGLE_API_TOKEN"] = info["_secret"]
    else:
        env["KAGGLE_USERNAME"] = info["username"]
        env["KAGGLE_KEY"] = info["_secret"]
    return {k: v for k, v in info.items() if k != "_secret"}


# --------------------------------------------------------------------------
# kgm accounts ...
# --------------------------------------------------------------------------


def _detect_file_credential(path: Path) -> tuple[str, object]:
    if not path.is_file():
        raise ProfileError(f"File not found: {path}")
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ProfileError(f"Cannot read {path}: {exc}") from exc
    if TOKEN_RE.fullmatch(text):
        return "token", text
    if text.startswith("{"):
        data = _parse_legacy_json(text, str(path))
        return "legacy", _validate_legacy(data.get("username"), data.get("key"), str(path))
    raise ProfileError(
        f"{path} is neither a KGAT_ token file nor a legacy kaggle.json "
        '({"username": "...", "key": "..."})'
    )


def save_profile(name: str, kind: str, secret: object, *, force: bool = False) -> dict:
    """Create or update a profile atomically with owner-only permissions."""
    path = profile_path(name)
    exists = path.is_dir()
    if exists and not force:
        # Validate the existing profile so the message is accurate either way.
        try:
            load_profile(name)
        except ProfileError:
            pass
        raise ProfileError(f"Profile {name!r} already exists; pass --force to replace its credentials")

    if kind == "token":
        if not isinstance(secret, str) or not TOKEN_RE.fullmatch(secret.strip()):
            raise ProfileError("Expected a modern KGAT_ API token (KGAT_ followed by 32 hex characters)")
        normalized_secret: object = secret.strip()
        username_out: str | None = None
    elif kind == "legacy":
        if not isinstance(secret, tuple) or len(secret) != 2:
            raise ProfileError("Legacy credentials require (username, key)")
        username, key = _validate_legacy(secret[0], secret[1], "input")
        normalized_secret = (username, key)
        username_out = username
    else:
        raise ProfileError(f"Unsupported profile type: {kind!r}")

    _ensure_private_dir(root())
    _ensure_private_dir(path)

    # Preserve non-credential settings (path, competition, proxy, ...) that
    # `kgm config set` may have stored in kaggle.json.
    settings: dict = {}
    json_file = path / "kaggle.json"
    if json_file.is_file() and not json_file.is_symlink():
        try:
            existing = _parse_legacy_json(json_file.read_text(encoding="utf-8"), str(json_file))
            settings = {k: v for k, v in existing.items() if k not in _CREDENTIAL_CONFIG_KEYS}
        except (ProfileError, OSError, UnicodeDecodeError):
            settings = {}

    if kind == "token":
        atomic_write(path / "access_token", str(normalized_secret) + "\n")
        if settings:
            atomic_write(json_file, json.dumps(settings, indent=2) + "\n")
        elif json_file.exists() or json_file.is_symlink():
            _remove_file(json_file)
    else:
        username, key = normalized_secret  # type: ignore[misc]
        merged = {**settings, "username": username, "key": key}
        atomic_write(json_file, json.dumps(merged, indent=2) + "\n")
        token_file = path / "access_token"
        if token_file.exists() or token_file.is_symlink():
            _remove_file(token_file)

    became_active = False
    if current() is None:
        _set_current(name)
        became_active = True

    return {
        "name": name,
        "type": kind,
        "username": username_out,
        "updated": exists,
        "active": current() == name,
        "became_active": became_active,
    }


def set_active_profile(name: str) -> str:
    """Validate profile ``name`` and set it as the active default."""
    load_profile(name)
    _set_current(name)
    return name


def remove_profile(name: str) -> None:
    """Delete profile ``name`` and clear ``.current`` if it owned the marker."""
    path = profile_path(name)
    if not path.is_dir():
        raise ProfileError(f"Unknown profile: {name}")
    # Compare against the raw marker, not current(): an invalid profile
    # still owns the marker and it must be cleaned up with the profile.
    was_current = _current_marker() == name
    try:
        shutil.rmtree(path)
    except OSError as exc:
        raise ProfileError(f"Cannot remove profile {name}: {exc.strerror or exc}") from exc
    if was_current:
        try:
            (root() / ".current").unlink()
        except OSError:
            pass


def _add_profile(args: argparse.Namespace) -> int:
    path = profile_path(args.name)
    exists = path.is_dir()
    if exists and not args.force:
        try:
            load_profile(args.name)
        except ProfileError:
            pass
        raise ProfileError(f"Profile {args.name!r} already exists; pass --force to replace its credentials")

    if args.file:
        kind, secret = _detect_file_credential(Path(args.file).expanduser())
    elif args.token:
        token = getpass.getpass("Kaggle API token (KGAT_...): ").strip()
        if not TOKEN_RE.fullmatch(token):
            raise ProfileError("Expected a modern KGAT_ API token (KGAT_ followed by 32 hex characters)")
        kind, secret = "token", token
    else:  # --legacy
        username = input("Kaggle username: ").strip()
        key = getpass.getpass("Kaggle legacy API key: ").strip()
        kind, secret = "legacy", _validate_legacy(username, key, "input")

    result = save_profile(args.name, kind, secret, force=args.force)
    print(f"{'Updated' if result['updated'] else 'Added'} profile {args.name} ({kind})")
    if result["became_active"]:
        print(f"Active profile: {args.name}")
    return 0


def diagnose_profiles(names: list[str] | None = None) -> list[dict]:
    """Run offline format, permission, and conflict checks on profiles."""
    if names:
        profiles: list[dict] = []
        for name in names:
            path = profile_path(name)
            if not path.is_dir():
                raise ProfileError(f"Unknown profile: {name} (see 'kgm accounts list')")
            try:
                profiles.append(load_profile(name))
            except ProfileError as exc:
                profiles.append(
                    {"name": name, "path": path, "type": "invalid", "username": None, "error": str(exc)}
                )
    else:
        profiles = list_profiles()

    stray_token = Path.home() / ".kaggle" / "access_token"
    results: list[dict] = []
    for info in profiles:
        name, path = info["name"], info["path"]
        issues: list[str] = []
        if info["type"] == "invalid":
            issues.append(info.get("error", "invalid profile"))
        if os.name == "posix":
            if stat.S_IMODE(path.stat().st_mode) & 0o077:
                issues.append("profile directory is readable by others (want chmod 700)")
            for filename in ("access_token", "kaggle.json"):
                credential = path / filename
                if credential.is_file() and stat.S_IMODE(credential.stat().st_mode) & 0o077:
                    issues.append(f"{filename} is readable by others (want chmod 600)")
        if info["type"] == "legacy" and stray_token.is_file():
            issues.append(
                "~/.kaggle/access_token exists; kgm ignores it for managed profiles, "
                "but the plain kaggle CLI would use it instead of this profile"
            )
        results.append(
            {
                "name": name,
                "type": info["type"],
                "username": info["username"],
                "path": str(path),
                "issues": issues,
                "ok": len(issues) == 0,
            }
        )
    return results


def _doctor(names: list[str]) -> int:
    diagnostics = diagnose_profiles(names)
    if not diagnostics:
        print("No profiles yet. Add one with: kgm accounts add <name> --token")
        return 0
    problems = 0
    for item in diagnostics:
        if item["issues"]:
            problems += len(item["issues"])
            for issue in item["issues"]:
                print(f"{item['name']}: {issue}")
        else:
            who = item["username"] or "api token"
            print(f"{item['name']}: ok ({item['type']}, {who})")
    if current() is None:
        print("No active profile; pick one with: kgm accounts use <name>")
    return 1 if problems else 0


def _check_single_quota(name: str, is_invalid: bool) -> tuple[list[dict], int]:
    if is_invalid:
        return [{"profile": name, "error": "invalid profile; run 'kgm accounts doctor'"}], 1
    command = [sys.executable, "-m", "kgm", "--profile", name, "quota", "-v"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=120)
    except subprocess.TimeoutExpired:
        return [{"profile": name, "error": "quota check timed out after 120s"}], 1
    rows = [line.split(",") for line in result.stdout.splitlines() if "," in line]
    rows = [row for row in rows if len(row) >= 5 and row[0] in {"GPU", "TPU"}]
    if result.returncode != 0 or not rows:
        detail = (result.stderr or result.stdout).strip().splitlines()
        return [{"profile": name, "error": detail[-1] if detail else "no quota returned"}], 1
    profile_entries: list[dict] = []
    for resource, used, remaining, total, refresh in (row[:5] for row in rows):
        refresh_clean = refresh.strip()
        resets = f"{refresh_clean.replace('T', ' ')[:16]} UTC" if refresh_clean else "-"
        profile_entries.append(
            {
                "profile": name,
                "resource": resource,
                "remaining": remaining,
                "used": used,
                "total": total,
                "resets": resets,
            }
        )
    return profile_entries, 0


def check_quotas(names: list[str] | None = None) -> tuple[list[dict], int]:
    """Query GPU/TPU quota per profile concurrently in isolated subprocesses."""
    if names:
        selected = list(names)
        for name in selected:
            load_profile(name)  # fail fast on a bad name before running anything
        invalid_names: set[str] = set()
    else:
        all_profiles = list_profiles()
        if not all_profiles:
            raise ProfileError("No profiles yet. Add one with: kgm accounts add <name> --token")
        selected = [p["name"] for p in all_profiles]
        invalid_names = {p["name"] for p in all_profiles if p["type"] == "invalid"}

    failures = 0
    entries: list[dict] = []
    if len(selected) <= 1:
        for name in selected:
            prof_entries, prof_fail = _check_single_quota(name, name in invalid_names)
            entries.extend(prof_entries)
            failures += prof_fail
        return entries, failures

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(selected))) as executor:
        futures = [executor.submit(_check_single_quota, name, name in invalid_names) for name in selected]
        for fut in futures:
            prof_entries, prof_fail = fut.result()
            entries.extend(prof_entries)
            failures += prof_fail
    return entries, failures


def _sessions(names: list[str], limit: int = 8, show_all: bool = False) -> int:
    from kgm.kernels import list_all_sessions

    bounded = max(1, min(20, int(limit)))
    res = list_all_sessions(names or None, limit=bounded)
    per_profile = res.get("profiles") or []
    rows: list[dict] = []
    errors = 0
    total_checked = 0
    for entry in per_profile:
        total_checked += int(entry.get("checked") or 0)
        if entry.get("error"):
            errors += 1
            print(f"{entry['profile']}: {entry['error']}", file=sys.stderr)
        rows.extend(entry.get("recent" if show_all else "active") or [])

    if rows:
        print(f"{'PROFILE':<16} {'STATUS':<14} {'NOTEBOOK':<38} {'LAST RUN'}")
        for r in rows:
            print(f"{r['profile']:<16} {r['status']:<14} {r['ref']:<38} {r.get('lastRunTime') or '-'}")
    elif not errors:
        print(f"No active sessions across {len(per_profile)} profile(s) (checked {total_checked} recent notebooks).")
    return 1 if errors else 0


def _outputs_dir() -> Path:
    return (Path.home() / "kaggle-outputs").resolve()


def _dir_size_and_count(directory: Path) -> tuple[int, int]:
    if not directory.is_dir() or directory.is_symlink():
        return 0, 0
    total_bytes = 0
    file_count = 0
    for item in directory.rglob("*"):
        if item.is_file() and not item.is_symlink():
            try:
                total_bytes += item.stat().st_size
                file_count += 1
            except OSError:
                pass
    return total_bytes, file_count


def get_cache_stats() -> dict:
    """Inspect non-credential cache & downloaded outputs sizes without touching secrets."""
    base = root()
    token_files = 0
    token_bytes = 0
    if base.is_dir():
        for entry in base.iterdir():
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                continue
            cache_file = entry / "access_token_cache.json"
            if cache_file.is_file() and not cache_file.is_symlink():
                try:
                    token_bytes += cache_file.stat().st_size
                    token_files += 1
                except OSError:
                    pass

    out_dir = _outputs_dir()
    out_bytes, out_files = _dir_size_and_count(out_dir)
    return {
        "token_cache": {"path": str(base), "files": token_files, "bytes": token_bytes},
        "outputs": {"path": str(out_dir), "files": out_files, "bytes": out_bytes},
        "total_bytes": token_bytes + out_bytes,
    }


def clear_cache(*, token_cache: bool = True, outputs: bool = False) -> dict:
    """Delete selected caches (never touches credentials, .current, or secrets.json)."""
    removed_files = 0
    freed_bytes = 0

    if token_cache:
        base = root()
        if base.is_dir():
            for entry in base.iterdir():
                if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                    continue
                cache_file = entry / "access_token_cache.json"
                if cache_file.is_file() and not cache_file.is_symlink():
                    try:
                        freed_bytes += cache_file.stat().st_size
                        cache_file.unlink()
                        removed_files += 1
                    except OSError:
                        pass

    if outputs:
        out_dir = _outputs_dir()
        if out_dir.is_dir() and not out_dir.is_symlink():
            out_bytes, out_files = _dir_size_and_count(out_dir)
            try:
                shutil.rmtree(out_dir)
                freed_bytes += out_bytes
                removed_files += out_files
            except OSError as exc:
                raise ProfileError(f"Cannot clear {out_dir}: {exc.strerror or exc}") from exc

    return {
        "removed_files": removed_files,
        "freed_bytes": freed_bytes,
        "stats": get_cache_stats(),
    }


def cache_cli(argv: list[str]) -> int:
    """CLI handler for ``kgm cache``."""
    parser = argparse.ArgumentParser(
        prog="kgm cache",
        description="Inspect or clear kgm caches (credentials and secrets are never touched).",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    status_p = sub.add_parser("status", help="show cache & downloaded output sizes")
    status_p.add_argument("--json", action="store_true", help="machine-readable output")

    clear_p = sub.add_parser("clear", help="clear selected caches")
    clear_p.add_argument("--outputs", action="store_true", help="clear ~/kaggle-outputs instead of token cache")
    clear_p.add_argument("--all", action="store_true", help="clear both token cache and ~/kaggle-outputs")

    args = parser.parse_args(argv)
    if args.action == "status":
        stats = get_cache_stats()
        if args.json:
            print(json.dumps(stats, indent=2))
        else:
            tc = stats["token_cache"]
            out = stats["outputs"]
            print(f"Token cache:        {tc['files']} file(s), {tc['bytes']} bytes ({tc['path']})")
            print(f"Downloaded outputs: {out['files']} file(s), {out['bytes']} bytes ({out['path']})")
        return 0
    if args.action == "clear":
        clear_tokens = True if args.all or not args.outputs else False
        clear_outs = bool(args.all or args.outputs)
        res = clear_cache(token_cache=clear_tokens, outputs=clear_outs)
        print(f"Cleared {res['removed_files']} file(s), freed {res['freed_bytes']} bytes")
        return 0
    parser.error(f"unknown action {args.action!r}")  # pragma: no cover
    return 2


def _quota(names: list[str]) -> int:
    """Show GPU/TPU quota per profile by running upstream `quota -v` in a
    subprocess per profile (in-process state can never leak between them)."""
    entries, failures = check_quotas(names)
    print(f"{'PROFILE':<20} {'RESOURCE':<9} {'LEFT':<9} {'USED':<9} {'TOTAL':<9} RESETS")
    for entry in entries:
        if "error" in entry:
            print(f"{entry['profile']:<20} error: {entry['error']}")
        else:
            print(
                f"{entry['profile']:<20} {entry['resource']:<9} {entry['remaining']:<9} "
                f"{entry['used']:<9} {entry['total']:<9} {entry['resets']}"
            )
    return 1 if failures else 0


def format_env_exports(name: str | None = None) -> str:
    """Return shell exports pointing the plain kaggle CLI at ``name`` without printing secrets."""
    target = name or current()
    if not target:
        raise ProfileError("No active profile; pass a name or run 'kgm accounts use <name>'")
    info = load_profile(target)
    lines = [
        "unset KAGGLE_USERNAME KAGGLE_KEY KAGGLE_API_TOKEN",
        f"export KAGGLE_CONFIG_DIR={shlex.quote(str(info['path']))}",
    ]
    if info["type"] == "token":
        token_path = shlex.quote(str(info["path"] / "access_token"))
        lines.append(f"IFS= read -r KAGGLE_API_TOKEN < {token_path} && export KAGGLE_API_TOKEN")
    else:
        lines.append("# note: ~/.kaggle/access_token, if present, overrides legacy profiles in the plain kaggle CLI")
    return "\n".join(lines)


def accounts(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="kgm accounts",
        description="Manage Kaggle account profiles (authorized accounts only).",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    add = sub.add_parser("add", help="add a profile from a KGAT_ token or legacy kaggle.json")
    add.add_argument("name")
    mode = add.add_mutually_exclusive_group(required=True)
    mode.add_argument("--token", action="store_true", help="prompt for a KGAT_ API token")
    mode.add_argument("--legacy", action="store_true", help="prompt for username + legacy API key")
    mode.add_argument("--file", help="import a token file or kaggle.json (auto-detected)")
    add.add_argument("--force", action="store_true", help="replace credentials of an existing profile")

    list_parser = sub.add_parser("list", help="list profiles (* = active)")
    list_parser.add_argument("--json", action="store_true", help="machine-readable output")

    sub.add_parser("current", help="print the active profile")
    use = sub.add_parser("use", help="make a profile the default for kgm commands")
    use.add_argument("name")

    remove = sub.add_parser("remove", help="delete a profile and its stored credentials")
    remove.add_argument("name")
    remove.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")

    doctor = sub.add_parser("doctor", help="offline checks: credential format, permissions, conflicts")
    doctor.add_argument("names", nargs="*", help="profiles to check (default: all)")

    quota = sub.add_parser("quota", help="GPU/TPU quota per profile (live API call per profile)")
    quota.add_argument("names", nargs="*", help="profiles to check (default: all)")

    sessions = sub.add_parser(
        "sessions", help="show currently running/queued notebook sessions per profile"
    )
    sessions.add_argument("names", nargs="*", help="profiles to check (default: all)")
    sessions.add_argument("--limit", type=int, default=8, help="recent notebooks checked per profile (default: 8)")
    sessions.add_argument("--all", action="store_true", help="also show recent non-running sessions")

    env_parser = sub.add_parser(
        "env", help="print shell exports pointing the plain kaggle CLI at a profile (no secret printed)"
    )
    env_parser.add_argument("name", nargs="?", help="profile (default: active)")

    args = parser.parse_args(argv)

    if args.action == "add":
        return _add_profile(args)
    if args.action == "list":
        active = current()
        profiles = list_profiles()
        if args.json:
            print(
                json.dumps(
                    [
                        {
                            "name": p["name"],
                            "type": p["type"],
                            "username": p["username"],
                            "active": p["name"] == active,
                            "path": str(p["path"]),
                        }
                        for p in profiles
                    ],
                    indent=2,
                )
            )
        elif not profiles:
            print("No profiles yet. Add one with: kgm accounts add <name> --token")
        else:
            for info in profiles:
                mark = "*" if info["name"] == active else " "
                who = info["username"] or ("api token" if info["type"] == "token" else info["type"])
                print(f"{mark} {info['name']:<20} {info['type']:<8} {who}")
        return 0
    if args.action == "current":
        print(current() or "(none)")
        return 0
    if args.action == "use":
        set_active_profile(args.name)
        print(f"Active profile: {args.name}")
        return 0
    if args.action == "remove":
        path = profile_path(args.name)
        if not path.is_dir():
            raise ProfileError(f"Unknown profile: {args.name}")
        if not args.yes and input(f"Remove profile {args.name} and its credentials? [y/N] ").strip().lower() not in {
            "y",
            "yes",
        }:
            print("Aborted")
            return 0
        remove_profile(args.name)
        print(f"Removed profile {args.name}")
        return 0
    if args.action == "doctor":
        return _doctor(args.names)
    if args.action == "quota":
        return _quota(args.names)
    if args.action == "sessions":
        return _sessions(args.names, limit=args.limit, show_all=args.all)
    if args.action == "env":
        print(format_env_exports(args.name))
        return 0
    parser.error(f"unknown action {args.action!r}")  # pragma: no cover
    return 2


# --------------------------------------------------------------------------
# Forwarding to the official Kaggle CLI
# --------------------------------------------------------------------------

_MANAGER_HELP = f"""Kaggle Manager CLI (kgm) {__version__} -- profile-aware Kaggle CLI

Usage:
  kgm accounts <add|list|current|use|remove|doctor|quota|sessions|env> ...
  kgm secrets <list|set|remove|env> ...
  kgm share dataset <owner/slug> <--list|--add USER [--role reader|writer]|--remove USER>
  kgm ui [--host 127.0.0.1] [--port 8791] [--no-browser]
  kgm [--profile NAME] <kaggle command> [options]
  kgm run NAME -- <kaggle command> [options]
  kgm --default-auth <kaggle command> [options]

Kaggle commands (full official Kaggle CLI, forwarded unchanged):
  {UPSTREAM_COMMANDS}
  Run 'kgm <command> --help' for a command's options, e.g. 'kgm kernels push --help'.

Examples:
  kgm accounts add lab --token
  kgm accounts add colleague --file ~/Downloads/kaggle.json
  kgm accounts use lab
  kgm kernels list --mine
  kgm --profile colleague datasets list --mine
  kgm kernels push -p ./experiment --accelerator NvidiaTeslaT4
  kgm kernels status owner/notebook
  kgm kernels output owner/notebook -p ./results
  kgm quota
  kgm accounts quota

Profiles live in {root()} (override with KGM_HOME; an existing kaggle-switch
store is reused via KGS_HOME). Use profiles only for accounts you are
authorized to use; Kaggle allows one account per person.
"""


class _SilentParser(argparse.ArgumentParser):
    """argparse that raises instead of printing usage and exiting."""

    def error(self, message: str) -> None:
        raise ValueError(message)

    def exit(self, status: int = 0, message: str | None = None) -> None:
        raise ValueError(message or "exit")


def _config_name_value(args: list[str]) -> str | None:
    """The -n/--name value of a config set/unset, parsed the way upstream
    argparse parses it -- joined short flags (``-nusername``) and long-flag
    abbreviations (``--na username``) included -- so the guard sees the value
    that would actually be written, not just the spellings it knows."""
    parser = _SilentParser(add_help=False)
    parser.add_argument("-n", "--name", dest="name")
    parser.add_argument("-v", "--value", dest="value")
    try:
        parsed, _unknown = parser.parse_known_args(args[2:])
    except ValueError:
        return None  # malformed; upstream argparse will report it
    return parsed.name


def _strip_upstream_global_flags(args: list[str]) -> list[str]:
    """Skip leading upstream global flags (-W, --no-warn, --debug) to find the subcommand."""
    index = 0
    while index < len(args) and args[index] in _UPSTREAM_GLOBAL_FLAGS:
        index += 1
    return args[index:]


def _guard_managed_command(args: list[str]) -> None:
    """Block upstream commands that would mutate or expose profile credentials."""
    stripped = _strip_upstream_global_flags(args)
    if not stripped:
        return
    command = stripped[0]
    if command == "auth":
        raise ProfileError(
            "'auth' manages OAuth credentials outside profiles and is disabled for managed "
            "profiles; use 'kgm --default-auth auth ...' for the default login, or "
            "'kgm accounts add/remove' for profiles"
        )
    if command == "config" and len(stripped) > 1 and stripped[1] in {"set", "unset"}:
        value = _config_name_value(stripped)
        if value in _CREDENTIAL_CONFIG_KEYS:
            raise ProfileError(
                f"config {stripped[1]} {value} would overwrite profile credentials; "
                "use 'kgm accounts add <name> --force ...' instead"
            )


def _is_help_request(args: list[str]) -> bool:
    for arg in args:
        if arg == "--":
            return False
        if arg in {"-h", "--help"}:
            return True
    return False


def _forward(args: list[str]) -> int:
    if not args:
        print(_MANAGER_HELP)
        return 0
    sys.argv = ["kgm", *args]
    from kaggle.cli import main as upstream_main

    if os.environ.get("KGM_MANAGED_PROFILE") == "1":
        from kaggle.api.kaggle_api_extended import KaggleApi

        if not getattr(KaggleApi, "_KGM_MANAGED_PROFILE_GUARD", False):
            raise ProfileError(
                "Imported 'kaggle' package lacks the kgm managed-profile guard "
                "(was upstream 'kaggle' installed over kaggle-manager-cli?). "
                "Reinstall kaggle-manager-cli or use pipx."
            )

    result = upstream_main()
    return int(result) if isinstance(result, int) else 0


def share_cli(argv: list[str], profile: str | None = None) -> int:
    """Share a dataset with specific Kaggle users (or explain notebook sharing limits)."""
    from kgm.datasets import get_dataset_collaborators, update_dataset_collaborator

    parser = argparse.ArgumentParser(
        prog="kgm share",
        description="Manage collaborators for a Kaggle dataset (notebooks must be shared on kaggle.com).",
    )
    sub = parser.add_subparsers(dest="kind", required=True)

    ds = sub.add_parser("dataset", help="list, add, or remove dataset collaborators")
    ds.add_argument("ref", help="dataset ref (owner/dataset-slug)")
    mode = ds.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="list current collaborators")
    mode.add_argument("--add", metavar="USERNAME", help="share dataset with USERNAME")
    mode.add_argument("--remove", metavar="USERNAME", help="remove USERNAME from collaborators")
    ds.add_argument("--role", choices=["reader", "writer"], default="reader", help="role for --add (default: reader)")

    nb = sub.add_parser("notebook", help="show instructions for sharing a private notebook")
    nb.add_argument("ref", help="notebook ref (owner/notebook-slug)")

    args = parser.parse_args(argv)
    if args.kind == "notebook":
        cleaned = args.ref.strip().strip("/")
        print(
            "Kaggle's official API does not expose private notebook collaborator sharing.\n"
            f"Open your notebook settings on Kaggle to share with specific users:\n"
            f"  https://www.kaggle.com/code/{cleaned}"
        )
        return 0

    prof = profile or current()
    if not prof:
        raise ProfileError("No active profile; pick one with 'kgm accounts use <name>' or pass --profile NAME")

    if args.list:
        res = get_dataset_collaborators(prof, args.ref)
        collabs = res.get("collaborators") or []
        print(f"Dataset: {res['ref']} ({'private' if res.get('is_private') else 'public'})")
        if not collabs:
            print("Collaborators: (none)")
        else:
            for c in collabs:
                print(f"  {c['username']:<24} {c['role']}")
        return 0

    if args.add:
        res = update_dataset_collaborator(prof, args.ref, "add", args.add, role=args.role)
        print(f"Shared {res['ref']} with {res['username']} ({res['role']}).")
        return 0

    res = update_dataset_collaborator(prof, args.ref, "remove", args.remove)
    print(f"Removed {res['username']} from {res['ref']}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args and args[0] in {"accounts", "account", "profiles"}:
            return accounts(args[1:])
        if args and args[0] in {"secrets", "secret"}:
            from kgm.secrets import secrets_cli

            return secrets_cli(args[1:])
        if args and args[0] == "ui":
            from kgm.ui import ui_cli

            return ui_cli(args[1:])
        if args and args[0] == "cache":
            return cache_cli(args[1:])
        if args and args[0] in {"-h", "--help", "help"}:
            print(_MANAGER_HELP)
            return 0
        if args and args[0] in {"-v", "--version", "version"}:
            print(f"Kaggle Manager CLI {__version__} (official Kaggle CLI 2.2.5, profile-aware)")
            return 0

        name: str | None = None
        if args and args[0] == "run":
            if len(args) < 3:
                raise ProfileError("Usage: kgm run NAME -- <kaggle command> [options]")
            name, args = args[1], args[2:]
            if args and args[0] == "--":
                args = args[1:]
            if args and args[0] in {"kaggle", "kgm"}:
                args = args[1:]
            if not args:
                raise ProfileError("Usage: kgm run NAME -- <kaggle command> [options]")
        elif args and (args[0] == "--profile" or args[0].startswith("--profile=")):
            if args[0] == "--profile":
                if len(args) < 3:
                    raise ProfileError("Usage: kgm --profile NAME <kaggle command> [options]")
                name, args = args[1], args[2:]
            else:
                name, args = args[0].split("=", 1)[1], args[1:]
                if not args:
                    raise ProfileError("Usage: kgm --profile NAME <kaggle command> [options]")
        elif args and args[0] == "--default-auth":
            args = args[1:]
            if not args:
                raise ProfileError("Usage: kgm --default-auth <kaggle command> [options]")
            # Default auth means the user's own ~/.kaggle / OAuth login:
            # make sure no managed-profile marker leaks into it.
            for key in [k for k in os.environ if k in {"KGM_MANAGED_PROFILE", "KGM_PROFILE", "KGM_PROFILE_TYPE"}]:
                del os.environ[key]
            return _forward(args)
        else:
            name = current()

        if args and args[0] == "share":
            return share_cli(args[1:], profile=name)

        if name:
            configure(name)
            _guard_managed_command(args)
        elif args and not _is_help_request(args):
            # Fail closed: with profiles on disk but none selected, never
            # silently run as the ambient/default account. --default-auth is
            # the explicit opt-in for the default login.
            if list_profiles():
                raise ProfileError(
                    "No active profile; pick one with 'kgm accounts use <name>', "
                    "or run 'kgm --default-auth ...' for your default Kaggle login"
                )
            print(
                "kgm: warning: no profiles yet, using default Kaggle auth; "
                "add one with 'kgm accounts add <name> --token'",
                file=sys.stderr,
            )
        return _forward(args)
    except ProfileError as exc:
        print(f"kgm: {exc}", file=sys.stderr)
        return 1
    except EOFError:
        print("kgm: input cancelled", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:  # pragma: no cover - piping into `head`
        return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
