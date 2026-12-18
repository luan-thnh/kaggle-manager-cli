<p align="center">
  <img src="docs/assets/banner.svg" alt="Kaggle Manager CLI (kgm)" width="100%" />
</p>

# Kaggle Manager CLI (`kgm`)

Profile-aware Kaggle CLI: the **full official [Kaggle CLI](https://github.com/Kaggle/kaggle-cli)**
(2.2.5, vendored) plus the **profile-directory design of
[kaggle-switch](https://github.com/ridh21/kaggle-switch)**, integrated into one
installable command.

Every upstream command works unchanged — competitions, datasets,
kernels/notebooks, models, files, forums, benchmarks, config, auth, quota and
search — and each command runs as exactly one selected account profile.

> **Intended use.** Profiles are for authorized accounts of distinct people
> (shared lab machine, team members) or a personal plus an organisation
> account. Kaggle allows one account per person; using extra accounts to get
> around GPU or submission limits can get all of them banned. `kgm`
> deliberately has **no automatic rotation or quota-based switching**.

## Install

Python 3.11+:

```bash
pipx install git+https://github.com/luan-thnh/kaggle-manager-cli
# or, from a checkout:
python -m pip install .
```

This installs `kgm` (alias `kaggle-manager`). **Prefer `pipx`** so the vendored
`kaggle` package cannot be overwritten by an upstream `pip install -U kaggle`
in the same environment (which would disable the managed-profile guard). Use
`kgm` wherever you would use `kaggle`, plus profile selection.

## Profiles

```bash
kgm accounts add lab --token                       # prompt for a KGAT_ API token
kgm accounts add colleague --file ~/kaggle.json    # legacy JSON, auto-detected
kgm accounts add work --file ~/access_token        # token file, auto-detected
kgm accounts add old --legacy                      # prompt username + legacy key
kgm accounts list                                  # * marks the active profile
kgm accounts use lab                               # default profile for kgm
kgm accounts current
kgm accounts doctor                                # offline format/permission checks
kgm accounts quota                                 # GPU/TPU quota per profile (live)
kgm accounts env lab                               # shell exports for plain kaggle CLI
kgm accounts remove colleague                      # asks first; -y to skip
kgm accounts add lab --token --force               # replace stored credentials
```

Profiles live in `~/.config/kaggle-accounts/<name>/` (override with
`KGM_HOME`; an existing kaggle-switch store is reused via `KGS_HOME`).
Directories are `700`, credential files `600`. A profile holds either an
`access_token` (modern `KGAT_...`) or a legacy `kaggle.json`
(`{"username": ..., "key": ...}`) — never both.

## Running Kaggle commands

```bash
kgm kernels list --mine                            # active profile
kgm --profile colleague datasets list --mine       # one command, another profile
kgm run colleague -- kernels list --mine           # same, kaggle-switch style
kgm kernels push -p ./experiment --accelerator NvidiaTeslaT4
kgm kernels push -p ./experiment --no-run          # save version without running
kgm kernels status owner/notebook
kgm kernels logs owner/notebook
kgm kernels output owner/notebook -p ./results
kgm datasets create -p ./dataset
kgm datasets version -p ./dataset -m "Update training data"
kgm quota
kgm search "unet"
kgm --default-auth kernels list --mine             # your ~/.kaggle / OAuth login
kgm kernels push --help                            # upstream help, forwarded
```

Attach inputs to a notebook through `kernel-metadata.json`
(`dataset_sources`, `kernel_sources`, `competition_sources`, `model_sources`)
and push as usual; see [docs/kernels.md](docs/kernels.md) and
[docs/kernels_metadata.md](docs/kernels_metadata.md). The full upstream
command reference is in [docs/](docs/README.md).

Notes:

* `kgm auth ...` is disabled inside a managed profile (OAuth credentials live
  outside profiles). Use `kgm --default-auth auth login` for the default
  login.
* `kgm config set/unset username|key|token` is blocked inside a profile so a
  stray command cannot overwrite its credentials; other config keys
  (`path`, `competition`, ...) work and are stored per profile.
* Sharing a private dataset/notebook with collaborators is not exposed by
  the upstream CLI; do it on the Kaggle website.

## Local Web UI (`kgm ui`)

Launch a Kaggle-themed local dark-mode dashboard to manage Kaggle accounts
(add via `KGAT_` token, legacy key, or file upload, switch active profile, run
Doctor, check **per-account GPU/TPU quota hours**, copy `env` exports) and
essential developer secret keys:

```bash
kgm ui                                             # binds 127.0.0.1:8791 and opens browser
kgm ui --port 9000 --no-browser
```

The UI server binds to `127.0.0.1` by default and protects every `/api/*` call
with a per-session `X-KGM-Token` header and `Origin` check.

### Kaggle Accounts & Inline GPU/TPU Quota

![Kaggle Accounts UI](docs/assets/ui-accounts.png)

### Notebooks, Version Picker & Output Preview

Inspect logs (`stdout`/`stderr`), switch between notebook versions (`Latest`,
`vN`, ...), and preview text or image output files directly in the browser
without downloading large checkpoints to disk:

![Notebooks & Logs UI](docs/assets/ui-notebooks.png)

### Essential Secret Keys Vault

![Secret Keys UI](docs/assets/ui-secrets.png)

## Essential Secret Keys (`kgm secrets`)

Store common ML/dev tokens (`GITHUB_TOKEN`, `HF_TOKEN`, `WANDB_API_KEY`,
`OPENAI_API_KEY`, `GEMINI_API_KEY`, or custom keys) alongside your profiles in
`~/.config/kaggle-accounts/secrets.json` (`0600`):

```bash
kgm secrets set GITHUB_TOKEN                       # prompts without echoing
kgm secrets list                                   # masked previews only
eval "$(kgm secrets env)"                          # export all into current shell
kgm secrets remove GITHUB_TOKEN
```

## How isolation works

Before any upstream code is imported, `kgm`:

1. drops every inherited `KAGGLE_*` variable, so shell credentials can never
   override the selected profile;
2. points `KAGGLE_CONFIG_DIR` at the profile directory, so config and the
   token-username cache are per-profile;
3. sets `KGM_MANAGED_PROFILE=1`, which makes the vendored CLI authenticate as
   exactly that profile or fail — no fallback to a stray
   `~/.kaggle/access_token`, OAuth credentials, or anonymous access. A legacy
   profile therefore cannot be silently replaced by somebody else's token
   file, which is the classic kaggle-switch footgun.

`kgm accounts quota` runs each profile in its own subprocess, so in-process
state can never leak between accounts.

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e . pytest
.venv/bin/python -m pytest tests/manager tests/unit
```

`tests/manager/` covers profile lifecycle, credential validation, isolation
and CLI forwarding; `tests/unit/` is the upstream Kaggle CLI suite. Live API
tests are not run by default (they need real credentials); verify a profile
against the real API with `kgm --profile <name> quota` or
`kgm --profile <name> kernels list --mine`.

## Attribution & license

* Official Kaggle CLI 2.2.5 — Apache-2.0, see [LICENSE.txt](LICENSE.txt).
  Vendored under `src/kaggle/` with two small, marked changes: managed-profile
  authentication guard and `kgm` entry-point recognition.
* kaggle-switch 0.2.0 profile-directory design — MIT, see
  [LICENSE.kaggle-switch](LICENSE.kaggle-switch); the original script is kept
  for reference in `upstream/kaggle-switch/`.
* Kaggle Manager CLI profile layer (`src/kgm/`) — Apache-2.0.
