"""Allow ``python -m kgm`` (used by per-profile subprocesses)."""

from kgm.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
