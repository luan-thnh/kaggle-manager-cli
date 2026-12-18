<p align="center">
  <img src="https://raw.githubusercontent.com/luan-thnh/kaggle-manager-cli/main/docs/assets/banner.svg" alt="Kaggle Manager CLI (kgm)" width="100%" />
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Kaggle_CLI-2.2.5-20BEFF?style=flat-square&logo=kaggle&logoColor=white" alt="Kaggle CLI 2.2.5" />
  <img src="https://img.shields.io/badge/Web_UI-kgm_ui-F9C80E?style=flat-square" alt="Local Web UI" />
  <img src="https://img.shields.io/badge/License-Apache--2.0-56D364?style=flat-square" alt="License Apache-2.0" />
</p>

<p align="center">
  <a href="https://luan-thnh.github.io/kaggle-manager-cli/"><strong>Interactive Docs &amp; Web Page →</strong></a>
</p>

# Kaggle Manager CLI (`kgm`)

## About

**Kaggle Manager CLI (`kgm`)** is a profile-aware wrapper around the official **[Kaggle CLI](https://github.com/Kaggle/kaggle-cli)** (`2.2.5`, vendored) combined with the isolated profile-directory design of **[kaggle-switch](https://github.com/ridh21/kaggle-switch)** and a local **dark-mode Web Dashboard (`kgm ui`)**.

Instead of manually swapping `~/.kaggle/kaggle.json` or `access_token` files and risking credential leaks across terminals, `kgm` stores each account in its own locked-down profile directory (`0700` / `0600`), isolates every command at runtime, and gives you one clean interface to:

- Switch between authorized Kaggle accounts in one command (`kgm accounts use <name>`)
- Check live **GPU/TPU quota hours** across all profiles in parallel (`kgm accounts quota`)
- Browse **Notebooks, Inputs, Output Folder Trees, and Live Logs** in your browser without downloading heavy checkpoints (`kgm ui`)
- Store essential dev/ML tokens (`GITHUB_TOKEN`, `HF_TOKEN`, `WANDB_API_KEY`, ...) in a local vault (`kgm secrets`)
- Inspect and safely clear temporary CLI/output caches without touching credentials (`kgm cache`)

> **Intended use.** Profiles are for authorized accounts of distinct people (shared lab machine, team members) or a personal plus an organization account. Kaggle allows one account per person; using extra accounts to bypass GPU or submission limits can get all of them banned. `kgm` deliberately has **no automatic rotation or quota-based switching**.

---

## Key Features

| Area | What you get |
| :--- | :--- |
| **Isolated Multi-Profile CLI** | Every upstream `kaggle` command (`competitions`, `datasets`, `kernels`, `models`, `files`, `quota`, `search`, ...) works unchanged under a single selected profile. |
| **Local Dark Web UI (`kgm ui`)** | Localhost-only (`127.0.0.1`) dashboard protected by a per-session `X-KGM-Token` + `Origin` check. |
| **Inline GPU & TPU Quota** | Parallel subprocess quota check per profile showing remaining weekly GPU/TPU hours and reset timestamps. |
| **Notebook & Output Inspector** | Split-pane notebook browser with **Notebook** (rendered Markdown + Python syntax highlighting), **Input**, **Output** (collapsible folder tree + in-memory text/image preview), and **Logs** (`stdout`/`stderr` + auto-refresh) + version picker. |
| **Secret Keys Vault** | Store `GITHUB_TOKEN`, `HF_TOKEN`, `WANDB_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, or custom keys in `~/.config/kaggle-accounts/secrets.json` (`0600`). |
| **Safe Cache Manager** | Inspect and clear Kaggle token-introspection caches (`~/.cache/kaggle`) or downloaded outputs (`~/kaggle-outputs`) via CLI or UI without touching credentials. |

---

## Quick Start

### 1. Install (Python 3.11+)

```bash
pipx install kaggle-manager-cli
# or with pip:
python -m pip install kaggle-manager-cli
```

> **Prefer `pipx`** so an upstream `pip install -U kaggle` in another environment cannot overwrite the vendored managed-profile guard.

### 2. Add a Kaggle profile

```bash
kgm accounts add lab --token                     # prompt for KGAT_ API token
kgm accounts use lab                             # set default active profile
kgm accounts quota                               # check live GPU/TPU hours
```

### 3. Open the Web Dashboard (optional)

```bash
kgm ui                                           # opens http://127.0.0.1:8791
kgm ui --port 9000 --no-browser                  # custom port / headless
```

---

## Web UI Walkthrough (`kgm ui`)

### Accounts & Inline GPU/TPU Quota

Manage profiles (via `KGAT_` token, legacy `kaggle.json`, or file upload), switch the active profile, run `Doctor`, copy shell `env` exports, and monitor weekly GPU/TPU hours per account:

![Kaggle Accounts UI](https://raw.githubusercontent.com/luan-thnh/kaggle-manager-cli/main/docs/assets/ui-accounts.png)

### Notebooks, Version Picker & Output Folder Tree

Inspect notebook cells (with rendered Markdown tables/headings and highlighted Python), attached inputs, collapsible **Output folder trees** with zero-disk text/image previews, and live `stdout`/`stderr` logs across versions (`Latest`, `vN`, ...):

![Notebooks & Logs UI](https://raw.githubusercontent.com/luan-thnh/kaggle-manager-cli/main/docs/assets/ui-notebooks.png)

### Essential Secret Keys Vault

Manage common ML/dev tokens alongside your Kaggle profiles and export them into your shell in one command:

![Secret Keys UI](https://raw.githubusercontent.com/luan-thnh/kaggle-manager-cli/main/docs/assets/ui-secrets.png)

---

## CLI Cheat Sheet

### Profiles (`kgm accounts`)

```bash
kgm accounts add lab --token                     # KGAT_ API token
kgm accounts add colleague --file ~/kaggle.json  # legacy JSON, auto-detected
kgm accounts add work --file ~/access_token      # token file, auto-detected
kgm accounts add old --legacy                    # prompt username + legacy key
kgm accounts list                                # * marks active profile
kgm accounts use lab                             # set active profile
kgm accounts current                             # show active profile
kgm accounts doctor                              # offline format/permission checks
kgm accounts quota                               # live GPU/TPU quota per profile
kgm accounts env lab                             # shell exports for plain kaggle CLI
kgm accounts remove colleague                    # asks first; -y to skip
```

Profiles live in `~/.config/kaggle-accounts/<name>/` (override with `KGM_HOME`; an existing `kaggle-switch` store is reused via `KGS_HOME`). Directories are `700`, credential files `600`. A profile holds either an `access_token` (`KGAT_...`) or a legacy `kaggle.json` — never both.

### Running Kaggle Commands

```bash
kgm kernels list --mine                          # active profile
kgm --profile colleague datasets list --mine     # one command, another profile
kgm run colleague -- kernels list --mine         # kaggle-switch style
kgm kernels push -p ./experiment --accelerator NvidiaTeslaT4
kgm kernels push -p ./experiment --no-run        # save version without running
kgm kernels status owner/notebook
kgm kernels logs owner/notebook
kgm kernels output owner/notebook -p ./results
kgm datasets create -p ./dataset
kgm datasets version -p ./dataset -m "Update training data"
kgm quota
kgm search "unet"
kgm --default-auth kernels list --mine           # use ~/.kaggle / OAuth login
kgm kernels push --help                          # upstream help, forwarded
```

Attach inputs to a notebook through `kernel-metadata.json` (`dataset_sources`, `kernel_sources`, `competition_sources`, `model_sources`); see [docs/kernels.md](docs/kernels.md) and [docs/kernels_metadata.md](docs/kernels_metadata.md). Full upstream command reference is in [docs/](docs/README.md).

### Secret Keys (`kgm secrets`)

```bash
kgm secrets set GITHUB_TOKEN                     # prompts without echoing
kgm secrets list                                 # masked previews only
eval "$(kgm secrets env)"                        # export all into current shell
kgm secrets remove GITHUB_TOKEN
```

### Storage & Cache (`kgm cache`)

```bash
kgm cache status                                 # show token cache & output sizes
kgm cache clear                                  # clear token introspection cache only
kgm cache clear --outputs                        # also clear ~/kaggle-outputs
kgm cache clear --all -y                         # clear both without prompt
```

> Clearing cache **never** modifies or deletes credentials (`access_token`, `kaggle.json`, `.current`, or `secrets.json`).

---

## How Isolation Works

Before any upstream Kaggle code is imported, `kgm`:

1. Drops every inherited `KAGGLE_*` environment variable so shell state cannot override the selected profile.
2. Points `KAGGLE_CONFIG_DIR` at the profile directory so config and token-username cache stay per-profile.
3. Sets `KGM_MANAGED_PROFILE=1`, forcing the vendored CLI to authenticate as that exact profile or fail — never falling back to `~/.kaggle/access_token`, OAuth, or anonymous access.

`kgm accounts quota` runs each profile in its own subprocess, so in-process state can never leak between accounts.

Notes:
- `kgm auth ...` is disabled inside a managed profile (use `kgm --default-auth auth login` for default OAuth).
- `kgm config set/unset username|key|token` is blocked inside a profile to prevent accidental credential overwrites.
- Sharing a private dataset/notebook with collaborators is not exposed by the upstream CLI; do it on the Kaggle website.

---

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e . pytest
.venv/bin/python -m pytest tests/manager tests/unit
```

`tests/manager/` covers profile lifecycle, credential validation, isolation, UI endpoints, and CLI forwarding; `tests/unit/` is the upstream Kaggle CLI suite.

---

## Attribution & License

- **Official Kaggle CLI 2.2.5** — Apache-2.0, see [LICENSE.txt](LICENSE.txt). Vendored under `src/kaggle/` with marked managed-profile authentication guard and `kgm` entry-point recognition.
- **kaggle-switch 0.2.0** profile-directory design — MIT, see [LICENSE.kaggle-switch](LICENSE.kaggle-switch); original reference script kept in `upstream/kaggle-switch/`.
- **Kaggle Manager CLI profile & UI layer (`src/kgm/`)** — Apache-2.0.
