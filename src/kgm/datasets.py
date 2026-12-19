"""Subprocess-isolated Kaggle dataset collaborator/sharing helpers."""

from __future__ import annotations

import json
import re
import subprocess
import sys

from kgm.cli import ProfileError, configure, load_profile

DATASET_REF_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_VALID_ROLES = {"reader", "writer"}


def validate_dataset_ref(ref: str) -> str:
    cleaned = ref.strip().strip("/")
    if not DATASET_REF_RE.fullmatch(cleaned):
        raise ProfileError(f"Invalid dataset ref {ref!r} (expected owner/dataset-slug)")
    return cleaned


def validate_username(username: str) -> str:
    cleaned = username.strip()
    if not USERNAME_RE.fullmatch(cleaned):
        raise ProfileError(f"Invalid Kaggle username {username!r}")
    return cleaned


def validate_role(role: str) -> str:
    cleaned = role.strip().lower()
    if cleaned not in _VALID_ROLES:
        raise ProfileError(f"Invalid role {role!r} (must be 'reader' or 'writer')")
    return cleaned


def _run_worker(args: list[str], *, timeout: int = 45) -> dict | list:
    result = subprocess.run(
        [sys.executable, "-m", "kgm.datasets", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise ProfileError(detail)
    raw = result.stdout.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProfileError(f"Unexpected response from dataset worker: {raw[:200]}") from exc


def list_profile_datasets(profile: str, page_size: int = 20) -> list[dict]:
    """List datasets owned by ``profile`` in an isolated subprocess."""
    load_profile(profile)
    bounded = max(1, min(100, int(page_size)))
    data = _run_worker(["_list", profile, str(bounded)], timeout=45)
    if not isinstance(data, list):
        raise ProfileError("Unexpected dataset list payload")
    return data


def get_dataset_collaborators(profile: str, ref: str) -> dict:
    """Fetch dataset metadata and current collaborators for ``ref``."""
    load_profile(profile)
    cleaned_ref = validate_dataset_ref(ref)
    data = _run_worker(["_get", profile, cleaned_ref], timeout=45)
    if not isinstance(data, dict):
        raise ProfileError("Unexpected dataset metadata payload")
    return data


def update_dataset_collaborator(
    profile: str,
    ref: str,
    action: str,
    username: str,
    role: str = "reader",
) -> dict:
    """Add/update or remove a collaborator on ``ref`` via Kaggle's metadata API."""
    load_profile(profile)
    cleaned_ref = validate_dataset_ref(ref)
    cleaned_user = validate_username(username)
    cleaned_action = action.strip().lower()
    if cleaned_action not in {"add", "remove"}:
        raise ProfileError(f"Invalid share action {action!r} (expected 'add' or 'remove')")
    cleaned_role = validate_role(role) if cleaned_action == "add" else "reader"
    data = _run_worker(
        ["_update", profile, cleaned_ref, cleaned_action, cleaned_user, cleaned_role],
        timeout=45,
    )
    if not isinstance(data, dict):
        raise ProfileError("Unexpected dataset share payload")
    return data


def _serialize_collaborators(items: object) -> list[dict]:
    out: list[dict] = []
    for item in items or []:
        uname = str(getattr(item, "username", "") or "").strip()
        group = str(getattr(item, "group_slug", "") or "").strip()
        raw_role = str(getattr(item, "role", "") or "")
        role_name = raw_role.split(".")[-1].lower() if "." in raw_role else raw_role.lower()
        if role_name in {"collaborator_type_unspecified", ""}:
            role_name = "reader"
        out.append(
            {
                "username": uname or group,
                "is_group": bool(group and not uname),
                "role": role_name,
            }
        )
    return out


def _worker_list(profile: str, page_size: int) -> list[dict]:
    configure(profile)
    from kaggle.api.kaggle_api_extended import KaggleApi

    api = KaggleApi()
    api.authenticate()
    items = api.dataset_list(mine=True, page_size=page_size) or []
    rows: list[dict] = []
    for item in items:
        ref = str(getattr(item, "ref", "") or "")
        if not ref:
            continue
        rows.append(
            {
                "ref": ref,
                "title": str(getattr(item, "title", "") or ref),
                "isPrivate": bool(getattr(item, "isPrivate", getattr(item, "is_private", False))),
                "lastUpdated": str(getattr(item, "lastUpdated", getattr(item, "last_updated", "")) or ""),
            }
        )
    return rows


def _worker_get_collaborators(profile: str, ref: str) -> dict:
    configure(profile)
    from kaggle.api.kaggle_api_extended import KaggleApi
    from kagglesdk.datasets.types.dataset_api_service import ApiGetDatasetMetadataRequest

    api = KaggleApi()
    api.authenticate()
    owner, slug = ref.split("/", 1)
    with api.build_kaggle_client() as client:
        req = ApiGetDatasetMetadataRequest()
        req.owner_slug = owner
        req.dataset_slug = slug
        resp = client.datasets.dataset_api_client.get_dataset_metadata(req)

    err = str(getattr(resp, "error_message", "") or getattr(resp, "errorMessage", "") or "").strip()
    if err:
        raise ProfileError(err)
    info = resp.info
    return {
        "profile": profile,
        "ref": ref,
        "title": str(getattr(info, "title", "") or slug),
        "is_private": bool(getattr(info, "is_private", False)),
        "collaborators": _serialize_collaborators(getattr(info, "collaborators", None)),
    }


def _worker_update_collaborator(
    profile: str,
    ref: str,
    action: str,
    username: str,
    role: str,
) -> dict:
    configure(profile)
    from kaggle.api.kaggle_api_extended import KaggleApi
    from kagglesdk.datasets.types.dataset_api_service import (
        ApiGetDatasetMetadataRequest,
        ApiUpdateDatasetMetadataRequest,
    )
    from kagglesdk.datasets.types.dataset_types import DatasetCollaborator, DatasetSettings
    from kagglesdk.users.types.users_enums import CollaboratorType

    api = KaggleApi()
    api.authenticate()
    owner, slug = ref.split("/", 1)

    with api.build_kaggle_client() as client:
        get_req = ApiGetDatasetMetadataRequest()
        get_req.owner_slug = owner
        get_req.dataset_slug = slug
        get_resp = client.datasets.dataset_api_client.get_dataset_metadata(get_req)
        err = str(getattr(get_resp, "error_message", "") or getattr(get_resp, "errorMessage", "") or "").strip()
        if err:
            raise ProfileError(err)
        info = get_resp.info

        existing = list(getattr(info, "collaborators", None) or [])
        updated_collabs: list[DatasetCollaborator] = []
        target_lower = username.lower()
        replaced = False

        role_enum = CollaboratorType.WRITER if role == "writer" else CollaboratorType.READER
        for c in existing:
            c_user = str(getattr(c, "username", "") or "").strip()
            if c_user and c_user.lower() == target_lower:
                if action == "remove":
                    continue
                nc = DatasetCollaborator()
                nc.username = c_user
                nc.role = role_enum
                updated_collabs.append(nc)
                replaced = True
            else:
                updated_collabs.append(c)

        if action == "add" and not replaced:
            nc = DatasetCollaborator()
            nc.username = username
            nc.role = role_enum
            updated_collabs.append(nc)

        settings = DatasetSettings()
        settings.title = getattr(info, "title", "") or ""
        settings.subtitle = getattr(info, "subtitle", "") or ""
        settings.description = getattr(info, "description", "") or ""
        settings.is_private = bool(getattr(info, "is_private", False))
        if getattr(info, "keywords", None):
            settings.keywords = list(info.keywords)
        if getattr(info, "licenses", None):
            settings.licenses = list(info.licenses)
        settings.collaborators = updated_collabs
        if getattr(info, "data", None):
            settings.data = list(info.data)
        if getattr(info, "expected_update_frequency", None) is not None:
            settings.expected_update_frequency = info.expected_update_frequency
        if getattr(info, "user_specified_sources", None):
            settings.user_specified_sources = list(info.user_specified_sources)

        upd_req = ApiUpdateDatasetMetadataRequest()
        upd_req.owner_slug = owner
        upd_req.dataset_slug = slug
        upd_req.settings = settings
        upd_resp = client.datasets.dataset_api_client.update_dataset_metadata(upd_req)

    errs = list(getattr(upd_resp, "errors", None) or [])
    if errs:
        raise ProfileError("; ".join(str(e) for e in errs))

    return {
        "profile": profile,
        "ref": ref,
        "title": settings.title or slug,
        "is_private": settings.is_private,
        "action": action,
        "username": username,
        "role": role,
        "collaborators": _serialize_collaborators(updated_collabs),
    }


def _main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "_list":
        print(json.dumps(_worker_list(argv[1], int(argv[2]))))
        return 0
    if len(argv) == 3 and argv[0] == "_get":
        print(json.dumps(_worker_get_collaborators(argv[1], argv[2])))
        return 0
    if len(argv) == 6 and argv[0] == "_update":
        print(json.dumps(_worker_update_collaborator(argv[1], argv[2], argv[3], argv[4], argv[5])))
        return 0
    print("Invalid kgm.datasets invocation", file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover
    try:
        raise SystemExit(_main(sys.argv[1:]))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
