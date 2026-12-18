"""Manager test setup.

Importing ``kaggle`` authenticates at module level, so give it fake legacy
credentials and no access token first (same approach as tests/unit) to keep
collection offline and away from any real ~/.kaggle.
"""

import os
from unittest.mock import patch

os.environ.pop("KAGGLE_API_TOKEN", None)
os.environ.pop("KGM_MANAGED_PROFILE", None)
os.environ["KAGGLE_USERNAME"] = "testuser"
os.environ["KAGGLE_KEY"] = "testkey"

with patch("kagglesdk.get_access_token_from_env", return_value=(None, None)):
    import kaggle  # noqa: F401

import pytest


@pytest.fixture(autouse=True)
def isolated_profile_store(tmp_path, monkeypatch):
    """Every manager test gets an empty profile store and a clean env."""
    monkeypatch.setenv("KGM_HOME", str(tmp_path / "profiles"))
    monkeypatch.delenv("KGS_HOME", raising=False)
    for key in list(os.environ):
        if key.startswith("KAGGLE_") or (key.startswith("KGM_") and key != "KGM_HOME"):
            monkeypatch.delenv(key, raising=False)
    try:
        yield tmp_path / "profiles"
    finally:
        for key in list(os.environ):
            if key.startswith("KAGGLE_") or (key.startswith("KGM_") and key != "KGM_HOME"):
                os.environ.pop(key, None)
