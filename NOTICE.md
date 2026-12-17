# Notices

This repository integrates two upstream projects:

- Kaggle CLI 2.2.5 (https://github.com/Kaggle/kaggle-cli), Apache-2.0,
  vendored under `src/kaggle/`, `docs/`, `skills/` and `tests/unit/`.
  Local changes are limited to the managed-profile authentication guard and
  `kgm` entry-point recognition in `src/kaggle/api/kaggle_api_extended.py`,
  plus packaging metadata in `pyproject.toml`.
- kaggle-switch 0.2.0 (https://github.com/ridh21/kaggle-switch), MIT.
  Its profile-directory design is reimplemented in `src/kgm/cli.py`; the
  original script and README are retained under `upstream/kaggle-switch/`
  for attribution.

See LICENSE.txt (Apache-2.0) and LICENSE.kaggle-switch (MIT).
