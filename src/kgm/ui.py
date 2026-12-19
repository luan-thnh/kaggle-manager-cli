"""Local dark-mode web UI for managing Kaggle profiles and essential secret keys."""

from __future__ import annotations

import argparse
import hmac
import json
import secrets
import sys
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from kgm import __version__
from kgm.datasets import (
    get_dataset_collaborators,
    list_profile_datasets,
    update_dataset_collaborator,
)
from kgm.kernels import (
    download_kernel_output,
    get_kernel_bundle,
    get_kernel_detail,
    get_kernel_logs,
    get_kernel_status,
    get_kernel_versions,
    list_all_sessions,
    list_kernel_output_files,
    list_profile_kernels,
    preview_kernel_output_file,
)
from kgm.cli import (
    TOKEN_RE,
    ProfileError,
    _parse_legacy_json,
    _validate_legacy,
    check_quotas,
    clear_cache,
    current,
    diagnose_profiles,
    format_env_exports,
    get_cache_stats,
    list_profiles,
    remove_profile,
    root,
    save_profile,
    set_active_profile,
)
from kgm.secrets import (
    SECRET_PRESETS,
    get_secret_value,
    list_secrets,
    remove_secret,
    set_secret,
)

_ASSETS_DIR = Path(__file__).resolve().parent / "ui_assets"
_MAX_BODY_BYTES = 64 * 1024
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _load_index_html(session_token: str) -> bytes:
    html_path = _ASSETS_DIR / "index.html"
    template = html_path.read_text(encoding="utf-8")
    return template.replace("{{KGM_TOKEN}}", session_token).encode("utf-8")


def _detect_raw_credential(raw_text: str) -> tuple[str, object]:
    text = raw_text.strip()
    if not text:
        raise ProfileError("Credential content cannot be empty")
    if TOKEN_RE.fullmatch(text):
        return "token", text
    if text.startswith("{"):
        data = _parse_legacy_json(text, "uploaded file")
        return "legacy", _validate_legacy(data.get("username"), data.get("key"), "uploaded file")
    raise ProfileError(
        "Content is neither a KGAT_ token nor a legacy kaggle.json "
        '({"username": "...", "key": "..."})'
    )


def _error_status(exc: ProfileError) -> int:
    msg = str(exc)
    if "already exists" in msg:
        return HTTPStatus.CONFLICT
    if msg.startswith("Unknown "):
        return HTTPStatus.NOT_FOUND
    return HTTPStatus.BAD_REQUEST


def _sanitize_profile(info: dict[str, Any], active_name: str | None) -> dict[str, Any]:
    return {
        "name": info["name"],
        "type": info["type"],
        "username": info["username"],
        "active": info["name"] == active_name,
        "path": str(info["path"]),
        **({"error": info["error"]} if "error" in info else {}),
    }


def _make_handler(session_token: str) -> type[BaseHTTPRequestHandler]:
    html_bytes = _load_index_html(session_token)

    class KgmUiHandler(BaseHTTPRequestHandler):
        server_version = f"kgm-ui/{__version__}"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            # Keep terminal clean unless debugging.
            return

        def _send_security_headers(self) -> None:
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self._send_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, body: bytes) -> None:
            self.send_response(HTTPStatus.OK)
            self._send_security_headers()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorize_api(self) -> bool:
            token = self.headers.get("X-KGM-Token", "")
            if not token or not hmac.compare_digest(token, session_token):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid or missing session token"})
                return False
            origin = self.headers.get("Origin")
            if origin is not None:
                parsed = urlparse(origin)
                host_header = self.headers.get("Host", "")
                if parsed.scheme != "http" or not host_header or parsed.netloc != host_header:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request rejected"})
                    return False
            return True

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return {}
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ProfileError("Invalid Content-Length header") from exc
            if length < 0 or length > _MAX_BODY_BYTES:
                raise ProfileError(f"Request body too large (max {_MAX_BODY_BYTES} bytes)")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ProfileError("Request body must be valid JSON") from exc
            if not isinstance(data, dict):
                raise ProfileError("JSON body must be an object")
            return data

        def _handle_api(self, method: str) -> None:
            if not self._authorize_api():
                return
            path = urlparse(self.path).path
            try:
                if method == "GET" and path == "/api/overview":
                    active = current()
                    profiles = list_profiles()
                    secrets_list = list_secrets()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "version": __version__,
                            "store_path": str(root()),
                            "active_profile": active,
                            "profile_count": len(profiles),
                            "secret_count": len(secrets_list),
                            "presets": SECRET_PRESETS,
                        },
                    )
                    return

                if method == "GET" and path == "/api/profiles":
                    active = current()
                    profiles = [_sanitize_profile(p, active) for p in list_profiles()]
                    self._send_json(HTTPStatus.OK, {"active": active, "profiles": profiles})
                    return

                if method == "POST" and path == "/api/profiles":
                    body = self._read_json_body()
                    name = str(body.get("name") or "").strip()
                    mode = str(body.get("mode") or "").strip()
                    force = bool(body.get("force", False))
                    if mode == "token":
                        kind, secret = "token", str(body.get("token") or "")
                    elif mode == "legacy":
                        kind = "legacy"
                        secret = (str(body.get("username") or ""), str(body.get("key") or ""))
                    elif mode == "raw":
                        kind, secret = _detect_raw_credential(str(body.get("raw") or ""))
                    else:
                        raise ProfileError("mode must be 'token', 'legacy', or 'raw'")
                    saved = save_profile(name, kind, secret, force=force)
                    status = HTTPStatus.OK if saved["updated"] else HTTPStatus.CREATED
                    self._send_json(status, saved)
                    return

                if method == "GET" and path == "/api/profiles/doctor":
                    self._send_json(
                        HTTPStatus.OK,
                        {"active": current(), "diagnostics": diagnose_profiles()},
                    )
                    return

                if method == "POST" and path == "/api/profiles/quota":
                    entries, failures = check_quotas()
                    self._send_json(HTTPStatus.OK, {"entries": entries, "failures": failures})
                    return

                if method == "GET" and path == "/api/sessions":
                    qs = parse_qs(urlparse(self.path).query)
                    prof = str((qs.get("profile") or [""])[0]).strip()
                    limit_raw = str((qs.get("limit") or ["8"])[0]).strip()
                    try:
                        limit_val = max(1, min(20, int(limit_raw)))
                    except ValueError:
                        limit_val = 8
                    res = list_all_sessions([prof] if prof else None, limit=limit_val)
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path.startswith("/api/profiles/"):
                    rest = path[len("/api/profiles/") :]
                    parts = [unquote(p) for p in rest.split("/") if p]
                    if method == "POST" and len(parts) == 2 and parts[1] == "use":
                        active_name = set_active_profile(parts[0])
                        self._send_json(HTTPStatus.OK, {"active": active_name})
                        return
                    if method == "POST" and len(parts) == 2 and parts[1] == "quota":
                        entries, failures = check_quotas([parts[0]])
                        self._send_json(HTTPStatus.OK, {"entries": entries, "failures": failures})
                        return
                    if method == "GET" and len(parts) == 2 and parts[1] == "env":
                        self._send_json(
                            HTTPStatus.OK,
                            {"name": parts[0], "shell": format_env_exports(parts[0])},
                        )
                        return
                    if method == "DELETE" and len(parts) == 1:
                        remove_profile(parts[0])
                        self._send_json(HTTPStatus.OK, {"removed": parts[0], "active": current()})
                        return

                if method == "GET" and path == "/api/secrets":
                    self._send_json(
                        HTTPStatus.OK,
                        {"secrets": list_secrets(), "presets": SECRET_PRESETS},
                    )
                    return

                if method == "POST" and path == "/api/secrets":
                    body = self._read_json_body()
                    key = str(body.get("key") or "")
                    value = str(body.get("value") or "")
                    label = body.get("label")
                    saved = set_secret(key, value, label=str(label) if label is not None else None)
                    status = HTTPStatus.OK if saved["updated"] else HTTPStatus.CREATED
                    self._send_json(status, saved)
                    return

                if path.startswith("/api/secrets/"):
                    rest = path[len("/api/secrets/") :]
                    parts = [unquote(p) for p in rest.split("/") if p]
                    if method == "POST" and len(parts) == 2 and parts[1] == "reveal":
                        self._send_json(
                            HTTPStatus.OK,
                            {"key": parts[0], "value": get_secret_value(parts[0])},
                        )
                        return
                    if method == "DELETE" and len(parts) == 1:
                        remove_secret(parts[0])
                        self._send_json(HTTPStatus.OK, {"removed": parts[0]})
                        return

                if method == "GET" and path == "/api/datasets":
                    qs = parse_qs(urlparse(self.path).query)
                    profile = str((qs.get("profile") or [current() or ""])[0]).strip()
                    if not profile:
                        raise ProfileError("Missing profile")
                    page_raw = str((qs.get("page_size") or ["20"])[0]).strip()
                    try:
                        page_size = max(1, min(100, int(page_raw)))
                    except ValueError:
                        page_size = 20
                    self._send_json(
                        HTTPStatus.OK,
                        {"profile": profile, "datasets": list_profile_datasets(profile, page_size=page_size)},
                    )
                    return

                if method == "POST" and path == "/api/datasets/collaborators":
                    body = self._read_json_body()
                    profile = str(body.get("profile") or current() or "").strip()
                    ref = str(body.get("ref") or "").strip()
                    if not profile:
                        raise ProfileError("Missing profile")
                    self._send_json(HTTPStatus.OK, get_dataset_collaborators(profile, ref))
                    return

                if method == "POST" and path == "/api/datasets/share":
                    body = self._read_json_body()
                    profile = str(body.get("profile") or current() or "").strip()
                    ref = str(body.get("ref") or "").strip()
                    action = str(body.get("action") or "").strip()
                    username = str(body.get("username") or "").strip()
                    role = str(body.get("role") or "reader").strip()
                    if not profile:
                        raise ProfileError("Missing profile")
                    self._send_json(
                        HTTPStatus.OK,
                        update_dataset_collaborator(profile, ref, action, username, role=role),
                    )
                    return

                if method == "GET" and path == "/api/kernels":
                    qs = parse_qs(urlparse(self.path).query)
                    profile = (qs.get("profile") or [current() or ""])[0].strip()
                    if not profile:
                        raise ProfileError("No active profile; select a profile to list notebooks")
                    raw_size = (qs.get("page_size") or ["15"])[0]
                    try:
                        page_size = int(raw_size)
                    except ValueError as exc:
                        raise ProfileError("page_size must be an integer") from exc
                    kernels = list_profile_kernels(profile, page_size=page_size)
                    self._send_json(HTTPStatus.OK, {"profile": profile, "kernels": kernels})
                    return

                if method == "GET" and path == "/api/cache":
                    self._send_json(HTTPStatus.OK, get_cache_stats())
                    return

                if method == "POST" and path == "/api/cache/clear":
                    body = self._read_json_body()
                    token_cache = bool(body.get("token_cache", True))
                    outputs = bool(body.get("outputs", False))
                    self._send_json(HTTPStatus.OK, clear_cache(token_cache=token_cache, outputs=outputs))
                    return

                if method == "POST" and path == "/api/kernels/bundle":
                    body = self._read_json_body()
                    profile = str(body.get("profile") or current() or "").strip()
                    ref = str(body.get("ref") or "").strip()
                    version = body.get("version")
                    include_detail = bool(body.get("include_detail", True))
                    if not profile:
                        raise ProfileError("Missing profile")
                    self._send_json(
                        HTTPStatus.OK,
                        get_kernel_bundle(profile, ref, version, include_detail=include_detail),
                    )
                    return

                if method == "POST" and path == "/api/kernels/versions":
                    body = self._read_json_body()
                    profile = str(body.get("profile") or current() or "").strip()
                    ref = str(body.get("ref") or "").strip()
                    if not profile:
                        raise ProfileError("Missing profile")
                    self._send_json(HTTPStatus.OK, get_kernel_versions(profile, ref))
                    return

                if method == "POST" and path == "/api/kernels/detail":
                    body = self._read_json_body()
                    profile = str(body.get("profile") or current() or "").strip()
                    ref = str(body.get("ref") or "").strip()
                    if not profile:
                        raise ProfileError("Missing profile")
                    self._send_json(HTTPStatus.OK, get_kernel_detail(profile, ref))
                    return

                if method == "POST" and path == "/api/kernels/status":
                    body = self._read_json_body()
                    profile = str(body.get("profile") or current() or "").strip()
                    ref = str(body.get("ref") or "").strip()
                    version = body.get("version")
                    if not profile:
                        raise ProfileError("Missing profile")
                    self._send_json(HTTPStatus.OK, get_kernel_status(profile, ref, version))
                    return

                if method == "POST" and path == "/api/kernels/logs":
                    body = self._read_json_body()
                    profile = str(body.get("profile") or current() or "").strip()
                    ref = str(body.get("ref") or "").strip()
                    version = body.get("version")
                    if not profile:
                        raise ProfileError("Missing profile")
                    self._send_json(HTTPStatus.OK, get_kernel_logs(profile, ref, version))
                    return

                if method == "POST" and path == "/api/kernels/files":
                    body = self._read_json_body()
                    profile = str(body.get("profile") or current() or "").strip()
                    ref = str(body.get("ref") or "").strip()
                    version = body.get("version")
                    if not profile:
                        raise ProfileError("Missing profile")
                    self._send_json(HTTPStatus.OK, list_kernel_output_files(profile, ref, version))
                    return

                if method == "POST" and path == "/api/kernels/preview":
                    body = self._read_json_body()
                    profile = str(body.get("profile") or current() or "").strip()
                    ref = str(body.get("ref") or "").strip()
                    filename = str(body.get("filename") or "").strip()
                    version = body.get("version")
                    if not profile:
                        raise ProfileError("Missing profile")
                    self._send_json(HTTPStatus.OK, preview_kernel_output_file(profile, ref, filename, version))
                    return

                if method == "POST" and path == "/api/kernels/output":
                    body = self._read_json_body()
                    profile = str(body.get("profile") or current() or "").strip()
                    ref = str(body.get("ref") or "").strip()
                    dest = body.get("path")
                    version = body.get("version")
                    if not profile:
                        raise ProfileError("Missing profile")
                    self._send_json(
                        HTTPStatus.OK,
                        download_kernel_output(profile, ref, str(dest) if dest is not None else None, version),
                    )
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {method} {path}"})
            except ProfileError as exc:
                self._send_json(_error_status(exc), {"error": str(exc)})

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in {"/", "/index.html"}:
                self._send_html(html_bytes)
                return
            if path.startswith("/api/"):
                self._handle_api("GET")
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            if urlparse(self.path).path.startswith("/api/"):
                self._handle_api("POST")
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_DELETE(self) -> None:  # noqa: N802
            if urlparse(self.path).path.startswith("/api/"):
                self._handle_api("DELETE")
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    return KgmUiHandler


def create_server(host: str = "127.0.0.1", port: int = 8791) -> tuple[ThreadingHTTPServer, str]:
    """Create the local UI HTTP server and return ``(server, session_token)``."""
    session_token = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer((host, port), _make_handler(session_token))
    return server, session_token


def ui_cli(argv: list[str]) -> int:
    """CLI entry point for ``kgm ui``."""
    parser = argparse.ArgumentParser(
        prog="kgm ui",
        description="Launch the local dark-mode web UI for managing Kaggle accounts and secret keys.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8791, help="listen port (default: 8791)")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser tab automatically")
    args = parser.parse_args(argv)

    if args.host not in _LOCAL_HOSTS:
        print(
            f"kgm: warning: binding UI to non-loopback address {args.host!r}; "
            "this exposes account & secret management over the network",
            file=sys.stderr,
        )

    try:
        server, _token = create_server(args.host, args.port)
    except OSError as exc:
        raise ProfileError(f"Cannot start UI server on {args.host}:{args.port}: {exc.strerror or exc}") from exc

    bound_host, bound_port = server.server_address[:2]
    url = f"http://{bound_host}:{bound_port}/"
    print(f"Kaggle Manager UI running at {url}")
    print(f"Store: {root()}")
    print("Press Ctrl+C to stop.")

    if not args.no_browser and bound_port != 0:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped UI server.")
    finally:
        server.server_close()
    return 0
