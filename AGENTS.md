# cowtx — Agent Rules

## Stack & Hard Constraints
- Python 3.12+ using **standard library only** (`ctypes`, `sqlite3`, `ast`, `subprocess`, `pathlib`, `argparse`, `json`). Zero third-party runtime dependencies.
- Package/env management via `uv` (`uv run pytest`, `uv run python -m cowtx`).
- Target macOS APFS (`libc.clonefile` via `ctypes`) first, with Linux `FICLONE` (`fcntl.ioctl`) and a clean copy fallback.

## Working Style
- Build one milestone at a time. Do not scaffold future milestones early.
- Write a failing `pytest` test for each behavior before implementing it; run targeted tests first (`uv run pytest tests/test_x.py -q`), then the full suite before finishing a milestone.
- Keep functions small, typed, and explicit. No speculative abstractions, no silent `except Exception: pass`.
- Never run destructive filesystem commands (`rm -rf`) outside `tmp_path` or `.cowtx/workspaces/`.
- Keep responses concise: list files changed, test results, and any blockers—skip narrative recaps.
