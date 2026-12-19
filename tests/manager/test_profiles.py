"""Profile lifecycle, validation and isolation tests for kgm."""

import json
import os
import stat
import subprocess
import sys

import pytest

from kgm.cli import (
    ProfileError,
    accounts,
    configure,
    current,
    list_profiles,
    load_profile,
    main,
    profile_path,
    root,
)

TOKEN = "KGAT_" + "a" * 32
TOKEN2 = "KGAT_" + "b" * 32
LEGACY_KEY = "c" * 32


def add_token(tmp_path, name="lab", token=TOKEN):
    source = tmp_path / f"{name}.token"
    source.write_text(token + "\n")
    assert accounts(["add", name, "--file", str(source)]) == 0


def add_legacy(tmp_path, name="colleague", username="alice", key=LEGACY_KEY):
    source = tmp_path / f"{name}.json"
    source.write_text(json.dumps({"username": username, "key": key}))
    assert accounts(["add", name, "--file", str(source)]) == 0


# ---------------------------------------------------------------- lifecycle


def test_token_profile_lifecycle(tmp_path, capsys):
    add_token(tmp_path)
    assert current() == "lab"  # first profile becomes active
    assert accounts(["list"]) == 0
    out = capsys.readouterr().out
    assert "* lab" in out and "token" in out
    assert TOKEN not in out  # secrets are never printed

    assert accounts(["current"]) == 0
    assert capsys.readouterr().out.strip() == "lab"

    assert accounts(["remove", "lab", "-y"]) == 0
    assert current() is None
    assert list_profiles() == []


def test_legacy_profile_and_switching(tmp_path, capsys):
    add_token(tmp_path)
    add_legacy(tmp_path)
    assert current() == "lab"
    assert accounts(["use", "colleague"]) == 0
    assert current() == "colleague"
    capsys.readouterr()
    assert accounts(["list", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    by_name = {row["name"]: row for row in data}
    assert by_name["colleague"]["username"] == "alice"
    assert by_name["colleague"]["active"] is True
    assert by_name["lab"]["type"] == "token"
    assert LEGACY_KEY not in json.dumps(data)


def test_remove_non_current_keeps_current(tmp_path):
    add_token(tmp_path)
    add_legacy(tmp_path)
    assert accounts(["remove", "colleague", "-y"]) == 0
    assert current() == "lab"


def test_remove_unknown_and_use_unknown_fail():
    with pytest.raises(ProfileError):
        accounts(["remove", "nope", "-y"])
    with pytest.raises(ProfileError):
        accounts(["use", "nope"])


def test_duplicate_requires_force_and_force_replaces(tmp_path):
    add_token(tmp_path)
    with pytest.raises(ProfileError, match="--force"):
        add_token(tmp_path, token=TOKEN2)
    source = tmp_path / "new.token"
    source.write_text(TOKEN2)
    assert accounts(["add", "lab", "--file", str(source), "--force"]) == 0
    env = {}
    configure("lab", env)
    assert env["KAGGLE_API_TOKEN"] == TOKEN2


def test_force_switch_credential_type_preserves_settings(tmp_path):
    add_legacy(tmp_path, name="lab", username="alice")
    settings_file = profile_path("lab") / "kaggle.json"
    data = json.loads(settings_file.read_text())
    data["path"] = "/data/downloads"
    settings_file.write_text(json.dumps(data))

    source = tmp_path / "lab.token"
    source.write_text(TOKEN)
    assert accounts(["add", "lab", "--file", str(source), "--force"]) == 0
    info = load_profile("lab")
    assert info["type"] == "token"
    # Non-credential settings survive; legacy credentials are gone.
    remaining = json.loads(settings_file.read_text())
    assert remaining == {"path": "/data/downloads"}


def test_prompt_add_token_and_legacy(tmp_path, monkeypatch):
    monkeypatch.setattr("kgm.cli.getpass.getpass", lambda prompt: TOKEN)
    assert accounts(["add", "lab", "--token"]) == 0
    assert load_profile("lab")["type"] == "token"

    answers = iter(["bob"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr("kgm.cli.getpass.getpass", lambda prompt: LEGACY_KEY)
    assert accounts(["add", "bob", "--legacy"]) == 0
    assert load_profile("bob")["username"] == "bob"


# --------------------------------------------------------------- validation


@pytest.mark.parametrize("name", ["../bad", "", ".hidden", "a/b", "a b", "-x", "x" * 65])
def test_invalid_profile_names(name):
    with pytest.raises(ProfileError):
        profile_path(name)


@pytest.mark.parametrize(
    "content",
    [
        "not-a-token",
        "KGAT_too_short",
        "KGRT_" + "a" * 32,
        '{"username": "alice"}',
        '{"username": "alice", "key": "KGAT_' + "a" * 32 + '"}',
        '{"username": "", "key": "' + LEGACY_KEY + '"}',
        "[1, 2]",
    ],
)
def test_invalid_credential_files_rejected(tmp_path, content):
    source = tmp_path / "bad"
    source.write_text(content)
    with pytest.raises(ProfileError):
        accounts(["add", "lab", "--file", str(source)])
    assert list_profiles() == []


def test_missing_file_rejected(tmp_path):
    with pytest.raises(ProfileError, match="not found"):
        accounts(["add", "lab", "--file", str(tmp_path / "nope")])


def test_both_credential_types_is_ambiguous(tmp_path):
    add_token(tmp_path)
    (profile_path("lab") / "kaggle.json").write_text(
        json.dumps({"username": "alice", "key": LEGACY_KEY})
    )
    with pytest.raises(ProfileError, match="both"):
        load_profile("lab")
    # ...and it is reported, not hidden, in listings.
    assert list_profiles()[0]["type"] == "invalid"


def test_settings_only_kaggle_json_beside_token_is_fine(tmp_path):
    add_token(tmp_path)
    (profile_path("lab") / "kaggle.json").write_text(json.dumps({"path": "/data"}))
    assert load_profile("lab")["type"] == "token"


def test_symlinked_profile_and_credential_rejected(tmp_path):
    add_token(tmp_path)
    link = root() / "link"
    link.symlink_to(profile_path("lab"), target_is_directory=True)
    with pytest.raises(ProfileError, match="symlink"):
        load_profile("link")

    credential = profile_path("lab") / "access_token"
    target = tmp_path / "elsewhere"
    target.write_text(TOKEN)
    credential.unlink()
    credential.symlink_to(target)
    with pytest.raises(ProfileError, match="symlink"):
        load_profile("lab")


def test_dangling_current_marker_is_ignored(tmp_path):
    add_token(tmp_path)
    (root() / ".current").write_text("ghost\n")
    assert current() is None


# -------------------------------------------------------------- permissions


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_permissions_are_owner_only(tmp_path):
    add_token(tmp_path)
    add_legacy(tmp_path)
    assert stat.S_IMODE(root().stat().st_mode) == 0o700
    for name, filename in [("lab", "access_token"), ("colleague", "kaggle.json")]:
        assert stat.S_IMODE(profile_path(name).stat().st_mode) == 0o700
        assert stat.S_IMODE((profile_path(name) / filename).stat().st_mode) == 0o600


# ---------------------------------------------------------------- isolation


def test_configure_token_drops_inherited_kaggle_env(tmp_path):
    add_token(tmp_path)
    env = {
        "KAGGLE_USERNAME": "wrong",
        "KAGGLE_KEY": LEGACY_KEY,
        "KAGGLE_API_TOKEN": TOKEN2,
        "KAGGLE_CONFIG_DIR": "/somewhere/else",
        "KGM_MANAGED_PROFILE": "0",
        "PATH": "/usr/bin",
    }
    info = configure("lab", env)
    assert info["type"] == "token" and "_secret" not in info
    assert env["KAGGLE_API_TOKEN"] == TOKEN
    assert "KAGGLE_USERNAME" not in env and "KAGGLE_KEY" not in env
    assert env["KAGGLE_CONFIG_DIR"] == str(profile_path("lab"))
    assert env["KGM_MANAGED_PROFILE"] == "1"
    assert env["PATH"] == "/usr/bin"


def test_configure_legacy_sets_only_legacy_env(tmp_path):
    add_legacy(tmp_path)
    env = {"KAGGLE_API_TOKEN": TOKEN}
    configure("colleague", env)
    assert "KAGGLE_API_TOKEN" not in env
    assert env["KAGGLE_USERNAME"] == "alice"
    assert env["KAGGLE_KEY"] == LEGACY_KEY
    assert env["KGM_PROFILE_TYPE"] == "legacy"


def test_kgs_home_store_is_reused(tmp_path, monkeypatch):
    monkeypatch.delenv("KGM_HOME")
    monkeypatch.setenv("KGS_HOME", str(tmp_path / "kgs"))
    source = tmp_path / "t"
    source.write_text(TOKEN)
    assert accounts(["add", "lab", "--file", str(source)]) == 0
    assert (tmp_path / "kgs" / "lab" / "access_token").is_file()


# ------------------------------------------------------------------- doctor


def test_doctor_ok_and_problems(tmp_path, capsys, monkeypatch):
    add_token(tmp_path)
    assert accounts(["doctor"]) == 0
    assert "lab: ok" in capsys.readouterr().out

    if os.name == "posix":
        os.chmod(profile_path("lab") / "access_token", 0o644)
        assert accounts(["doctor", "lab"]) == 1
        assert "readable by others" in capsys.readouterr().out


def test_doctor_warns_about_stray_home_token_for_legacy(tmp_path, capsys, monkeypatch):
    add_legacy(tmp_path)
    fake_home = tmp_path / "home"
    (fake_home / ".kaggle").mkdir(parents=True)
    (fake_home / ".kaggle" / "access_token").write_text(TOKEN2)
    monkeypatch.setenv("HOME", str(fake_home))
    assert accounts(["doctor", "colleague"]) == 1
    assert "~/.kaggle/access_token" in capsys.readouterr().out


# ---------------------------------------------------------------------- env


def test_env_output_has_no_secret(tmp_path, capsys):
    add_token(tmp_path)
    assert accounts(["env", "lab"]) == 0
    out = capsys.readouterr().out
    assert "KAGGLE_CONFIG_DIR=" in out
    assert TOKEN not in out


# -------------------------------------------------------------------- quota


def test_quota_runs_each_profile_in_subprocess(tmp_path, capsys, monkeypatch):
    add_token(tmp_path)
    add_legacy(tmp_path)
    calls = []

    def fake_run(command, capture_output, text, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(
            command, 0, stdout="GPU,1.0,29.0,30.0,2026-12-20T00:00:00Z\nTPU,0,20,20,2026-12-20T00:00:00Z\n", stderr=""
        )

    monkeypatch.setattr("kgm.cli.subprocess.run", fake_run)
    assert accounts(["quota"]) == 0
    out = capsys.readouterr().out
    assert "lab" in out and "colleague" in out and "GPU" in out and "29.0" in out
    assert [call[4] for call in calls] == ["colleague", "lab"] or [call[4] for call in calls] == ["lab", "colleague"]
    assert all(call[1:3] == ["-m", "kgm"] for call in calls)


def test_quota_failure_is_reported(tmp_path, capsys, monkeypatch):
    add_token(tmp_path)
    monkeypatch.setattr(
        "kgm.cli.subprocess.run",
        lambda command, capture_output, text, **kwargs: subprocess.CompletedProcess(
            command, 1, stdout="", stderr="boom"
        ),
    )
    assert accounts(["quota", "lab"]) == 1
    assert "error: boom" in capsys.readouterr().out


# --------------------------------------------------------------- forwarding


def test_main_help_and_version_do_not_import_kaggle(capsys):
    assert main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "kgm accounts" in out and "kernels" in out
    assert main(["--version"]) == 0
    assert "Kaggle Manager CLI" in capsys.readouterr().out


def test_main_unknown_profile_is_clean_error(capsys):
    assert main(["--profile", "ghost", "kernels", "list"]) == 1
    assert "Unknown profile" in capsys.readouterr().err


def test_managed_auth_and_credential_config_are_blocked(tmp_path, capsys):
    add_token(tmp_path)
    assert main(["--profile", "lab", "auth", "login"]) == 1
    assert "disabled for managed" in capsys.readouterr().err
    assert main(["--profile", "lab", "config", "set", "-n", "username", "-v", "mallory"]) == 1
    assert "overwrite profile credentials" in capsys.readouterr().err
    assert main(["--profile", "lab", "config", "unset", "--name=key"]) == 1


def test_forwarding_passes_args_and_profile_env(tmp_path, monkeypatch):
    add_legacy(tmp_path)
    seen = {}

    class FakeUpstream:
        pass

    def fake_main():
        seen["argv"] = list(sys.argv)
        seen["username"] = os.environ.get("KAGGLE_USERNAME")
        seen["managed"] = os.environ.get("KGM_MANAGED_PROFILE")
        return 0

    fake_module = type(sys)("kaggle.cli")
    fake_module.main = fake_main
    monkeypatch.setitem(sys.modules, "kaggle.cli", fake_module)
    assert main(["run", "colleague", "--", "kaggle", "kernels", "list", "--mine"]) == 0
    assert seen["argv"] == ["kgm", "kernels", "list", "--mine"]
    assert seen["username"] == "alice"
    assert seen["managed"] == "1"


def test_default_auth_clears_managed_markers(monkeypatch):
    monkeypatch.setenv("KGM_MANAGED_PROFILE", "1")
    seen = {}
    fake_module = type(sys)("kaggle.cli")
    fake_module.main = lambda: seen.setdefault("managed", os.environ.get("KGM_MANAGED_PROFILE")) or 0
    monkeypatch.setitem(sys.modules, "kaggle.cli", fake_module)
    assert main(["--default-auth", "kernels", "list"]) == 0
    assert seen["managed"] is None


# ------------------------------------------------------- guard regressions


def _fake_upstream(monkeypatch, seen):
    fake_module = type(sys)("kaggle.cli")

    def fake_main():
        seen["argv"] = list(sys.argv)
        return 0

    fake_module.main = fake_main
    monkeypatch.setitem(sys.modules, "kaggle.cli", fake_module)


@pytest.mark.parametrize(
    "config_args",
    [
        ["config", "set", "-n", "username", "-v", "mallory"],
        ["config", "set", "--name", "username", "-v", "mallory"],
        ["config", "set", "--name=username", "-v", "mallory"],
        ["config", "set", "-nusername", "-v", "mallory"],
        ["config", "set", "--na", "username", "-v", "mallory"],
        ["config", "set", "--nam=key", "-v", "d" * 32],
        ["config", "set", "--n", "key", "-v", "d" * 32],
        ["config", "set", "-n", "proxy", "-n", "username", "-v", "mallory"],
        ["config", "unset", "-nkey"],
        ["config", "unset", "--na=token"],
    ],
)
def test_credential_config_guard_covers_every_argparse_form(tmp_path, capsys, config_args):
    add_legacy(tmp_path)
    before = (root() / "colleague" / "kaggle.json").read_text()
    assert main(["--profile", "colleague", *config_args]) == 1
    assert "overwrite profile credentials" in capsys.readouterr().err
    assert (root() / "colleague" / "kaggle.json").read_text() == before


def test_non_credential_config_still_forwards(tmp_path, monkeypatch):
    add_legacy(tmp_path)
    seen = {}
    _fake_upstream(monkeypatch, seen)
    assert main(["--profile", "colleague", "config", "set", "-nproxy", "-v", "http://127.0.0.1:9"]) == 0
    assert seen["argv"] == ["kgm", "config", "set", "-nproxy", "-v", "http://127.0.0.1:9"]


def test_no_active_profile_fails_closed(tmp_path, capsys, monkeypatch):
    add_legacy(tmp_path)
    (root() / ".current").unlink()
    seen = {}
    _fake_upstream(monkeypatch, seen)
    assert main(["kernels", "list", "--mine"]) == 1
    assert "No active profile" in capsys.readouterr().err
    assert "argv" not in seen  # never forwarded to ambient/default auth


def test_broken_current_marker_fails_closed(tmp_path, capsys, monkeypatch):
    add_legacy(tmp_path)
    (root() / ".current").write_text("ghost\n")
    seen = {}
    _fake_upstream(monkeypatch, seen)
    assert main(["kernels", "list"]) == 1
    assert "No active profile" in capsys.readouterr().err
    assert "argv" not in seen


def test_no_active_profile_still_allows_help(tmp_path, monkeypatch):
    add_legacy(tmp_path)
    (root() / ".current").unlink()
    seen = {}
    _fake_upstream(monkeypatch, seen)
    assert main(["kernels", "--help"]) == 0
    assert seen["argv"] == ["kgm", "kernels", "--help"]


def test_no_profiles_at_all_warns_and_forwards(capsys, monkeypatch):
    seen = {}
    _fake_upstream(monkeypatch, seen)
    assert main(["kernels", "list"]) == 0
    assert "no profiles yet" in capsys.readouterr().err
    assert seen["argv"] == ["kgm", "kernels", "list"]


def test_file_at_profile_path_is_clean_error(tmp_path, capsys):
    root().mkdir(parents=True)
    (root() / "blocked").write_text("not a directory")
    source = tmp_path / "tok.txt"
    source.write_text(TOKEN + "\n")
    assert main(["accounts", "add", "blocked", "--file", str(source)]) == 1
    assert "not a directory" in capsys.readouterr().err


def test_binary_credential_file_is_clean_error(tmp_path, capsys):
    source = tmp_path / "blob.bin"
    source.write_bytes(b"\xff\xfe\x00\x01" * 16)
    assert main(["accounts", "add", "lab", "--file", str(source)]) == 1
    assert "Cannot read" in capsys.readouterr().err


def test_remove_invalid_current_profile_cleans_marker(tmp_path):
    broken = root() / "broken"
    broken.mkdir(parents=True)
    (broken / "access_token").write_text("not-a-token\n")
    (root() / ".current").write_text("broken\n")
    assert accounts(["remove", "broken", "-y"]) == 0
    assert not broken.exists()
    assert not (root() / ".current").exists()


def test_quota_timeout_is_reported(tmp_path, capsys, monkeypatch):
    add_token(tmp_path)

    def hang(command, capture_output, text, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))

    monkeypatch.setattr("kgm.cli.subprocess.run", hang)
    assert accounts(["quota", "lab"]) == 1
    assert "timed out" in capsys.readouterr().out


def test_prompt_eof_is_clean_error(monkeypatch, capsys):
    def eof(prompt=""):
        raise EOFError

    monkeypatch.setattr("kgm.cli.getpass.getpass", eof)
    assert main(["accounts", "add", "lab", "--token"]) == 1
    assert "input cancelled" in capsys.readouterr().err


@pytest.mark.parametrize("global_flag", ["--debug", "-W", "--no-warn"])
def test_global_flags_cannot_bypass_auth_guard(tmp_path, capsys, monkeypatch, global_flag):
    add_token(tmp_path)
    seen = {}
    _fake_upstream(monkeypatch, seen)
    assert main(["--profile", "lab", global_flag, "auth", "login"]) == 1
    assert "disabled for managed" in capsys.readouterr().err
    assert "argv" not in seen


@pytest.mark.parametrize("global_flag", ["--debug", "-W", "--no-warn"])
def test_global_flags_cannot_bypass_config_guard(tmp_path, capsys, monkeypatch, global_flag):
    add_legacy(tmp_path)
    seen = {}
    _fake_upstream(monkeypatch, seen)
    before = (root() / "colleague" / "kaggle.json").read_text()
    assert main(["--profile", "colleague", global_flag, "config", "set", "-n", "username", "-v", "mallory"]) == 1
    assert "overwrite profile credentials" in capsys.readouterr().err
    assert (root() / "colleague" / "kaggle.json").read_text() == before
    assert "argv" not in seen


def test_double_dash_stops_help_bypass(tmp_path, capsys, monkeypatch):
    add_legacy(tmp_path)
    (root() / ".current").unlink()
    seen = {}
    _fake_upstream(monkeypatch, seen)
    assert main(["search", "--", "--help"]) == 1
    assert "No active profile" in capsys.readouterr().err
    assert "argv" not in seen


def test_missing_upstream_guard_attribute_fails_closed(tmp_path, capsys, monkeypatch):
    from kaggle.api.kaggle_api_extended import KaggleApi

    add_token(tmp_path)
    seen = {}
    _fake_upstream(monkeypatch, seen)
    monkeypatch.delattr(KaggleApi, "_KGM_MANAGED_PROFILE_GUARD")
    assert main(["--profile", "lab", "kernels", "list"]) == 1
    assert "lacks the kgm managed-profile guard" in capsys.readouterr().err
    assert "argv" not in seen


def test_env_token_profile_exports_via_file_read_without_secret(tmp_path, capsys):
    add_token(tmp_path)
    assert accounts(["env", "lab"]) == 0
    out = capsys.readouterr().out
    assert "IFS= read -r KAGGLE_API_TOKEN <" in out
    assert "&& export KAGGLE_API_TOKEN" in out
    assert TOKEN not in out


def test_doctor_named_invalid_and_valid_profiles_reports_both(tmp_path, capsys):
    add_token(tmp_path, name="good")
    broken = root() / "broken"
    broken.mkdir(parents=True)
    (broken / "access_token").write_text("bad-token\n")
    assert accounts(["doctor", "broken", "good"]) == 1
    out = capsys.readouterr().out
    assert "broken:" in out
    assert "good: ok" in out


def test_quota_reports_invalid_profile_and_empty_refresh(tmp_path, capsys, monkeypatch):
    add_token(tmp_path, name="good")
    broken = root() / "broken"
    broken.mkdir(parents=True)
    (broken / "access_token").write_text("bad-token\n")

    def fake_run(command, capture_output, text, **kwargs):
        return subprocess.CompletedProcess(
            command, 0, stdout="GPU,1.0,29.0,30.0,\n", stderr=""
        )

    monkeypatch.setattr("kgm.cli.subprocess.run", fake_run)
    assert accounts(["quota"]) == 1
    out = capsys.readouterr().out
    assert "broken" in out and "invalid profile" in out
    assert "good" in out
    assert " UTC" not in out
    assert " -" in out


def test_cache_stats_and_clear_preserves_credentials(tmp_path, capsys, monkeypatch):
    from kgm.cli import clear_cache, get_cache_stats

    add_token(tmp_path, name="lab")
    (profile_path("lab") / "access_token_cache.json").write_text('{"hash":"user"}')
    fake_home = tmp_path / "home"
    out_dir = fake_home / "kaggle-outputs" / "demo"
    out_dir.mkdir(parents=True)
    (out_dir / "result.txt").write_text("hello\n")
    monkeypatch.setenv("HOME", str(fake_home))

    stats = get_cache_stats()
    assert stats["token_cache"]["files"] == 1
    assert stats["outputs"]["files"] == 1
    assert stats["total_bytes"] > 0

    assert main(["cache", "status"]) == 0
    out = capsys.readouterr().out
    assert "Token cache:" in out and "Downloaded outputs:" in out

    cleared = clear_cache(token_cache=True, outputs=True)
    assert cleared["removed_files"] == 2
    assert not (profile_path("lab") / "access_token_cache.json").exists()
    assert not out_dir.exists()
    # Credentials must remain untouched
    assert (profile_path("lab") / "access_token").is_file()
    assert load_profile("lab")["type"] == "token"


def test_accounts_sessions_cli(tmp_path, capsys, monkeypatch):
    add_token(tmp_path, name="lab")
    monkeypatch.setattr(
        "kgm.kernels.list_all_sessions",
        lambda names=None, limit=8: {
            "profiles": [
                {
                    "profile": "lab",
                    "checked": 2,
                    "active": [
                        {
                            "profile": "lab",
                            "ref": "luanthnh/live-run",
                            "title": "live-run",
                            "status": "RUNNING",
                            "lastRunTime": "2026-12-19 01:00 UTC",
                            "active": True,
                        }
                    ],
                    "recent": [
                        {
                            "profile": "lab",
                            "ref": "luanthnh/live-run",
                            "title": "live-run",
                            "status": "RUNNING",
                            "lastRunTime": "2026-12-19 01:00 UTC",
                            "active": True,
                        }
                    ],
                }
            ],
            "active_sessions": [],
            "total_active": 1,
        },
    )
    assert accounts(["sessions"]) == 0
    out = capsys.readouterr().out
    assert "lab" in out and "RUNNING" in out and "luanthnh/live-run" in out
