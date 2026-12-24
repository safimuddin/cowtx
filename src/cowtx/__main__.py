"""Allow running cowtx via `python -m cowtx`."""

from __future__ import annotations

from cowtx.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
