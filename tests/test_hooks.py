"""Tests for native Claude Code WorktreeCreate / WorktreeRemove hooks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from cowtx.tx import TransactionManager


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(repo: Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@cowtx.local")
    _git(repo, "config", "user.name", "cowtx-test")
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")


def _run_hook(subcmd: str, payload: dict[str, object], env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "cowtx", "hook", subcmd],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
    )


def test_claude_worktree_create_and_remove_clean(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, {"app.py": "VAL = 1\n", ".gitignore": ".env\n"})
    (repo / ".env").write_text("TOKEN=abc\n", encoding="utf-8")

    try:
        proc = _run_hook(
            "claude-worktree-create",
            {"cwd": str(repo), "session_id": "sess-12345678", "name": "feat-x"},
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        wt_path = Path(data["hookSpecificOutput"]["worktreePath"])
        assert wt_path.exists()
        assert (wt_path / ".env").read_text(encoding="utf-8") == "TOKEN=abc\n"

        # Clean remove -> ABORTED and cleaned up.
        rem = _run_hook(
            "claude-worktree-remove",
            {"cwd": str(repo), "worktreePath": str(wt_path)},
        )
        assert rem.returncode == 0, rem.stderr
        assert not wt_path.exists()
        tm = TransactionManager(repo)
        rec = tm.ledger.get_tx_by_workspace_path(str(wt_path))
        assert rec is not None and rec.status == "ABORTED"
    finally:
        tm = TransactionManager(repo)
        if tm.state_root.exists():
            shutil.rmtree(tm.state_root, ignore_errors=True)


def test_claude_worktree_remove_dirty_preserves_by_default(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, {"app.py": "VAL = 1\n"})

    try:
        proc = _run_hook(
            "claude-worktree-create",
            {"cwd": str(repo), "session_id": "sess-dirty001"},
        )
        assert proc.returncode == 0, proc.stderr
        wt_path = Path(json.loads(proc.stdout)["hookSpecificOutput"]["worktreePath"])
        (wt_path / "app.py").write_text("VAL = 99\n", encoding="utf-8")

        rem = _run_hook(
            "claude-worktree-remove",
            {"cwd": str(repo), "worktree_path": str(wt_path)},
        )
        assert rem.returncode == 0
        assert wt_path.exists()
        assert "cowtx commit" in rem.stderr
        assert "cowtx diff" in rem.stderr
    finally:
        tm = TransactionManager(repo)
        if tm.state_root.exists():
            shutil.rmtree(tm.state_root, ignore_errors=True)


def test_claude_worktree_remove_auto_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(
        repo,
        {
            "app.py": "VAL = 1\n",
            "tests/test_app.py": "from app import VAL\ndef test_val():\n    assert VAL >= 1\n",
        },
    )

    try:
        proc = _run_hook(
            "claude-worktree-create",
            {"cwd": str(repo), "session_id": "sess-auto0001", "agent_id": "auto-bot"},
        )
        assert proc.returncode == 0, proc.stderr
        wt_path = Path(json.loads(proc.stdout)["hookSpecificOutput"]["worktreePath"])
        (wt_path / "app.py").write_text("VAL = 42\n", encoding="utf-8")

        rem = _run_hook(
            "claude-worktree-remove",
            {"cwd": str(repo), "worktreePath": str(wt_path)},
            env_extra={
                "COWTX_AUTO_COMMIT": "1",
                "COWTX_VERIFY_CMD": f'"{sys.executable}" -m pytest -q',
            },
        )
        assert rem.returncode == 0, rem.stderr
        assert (repo / "app.py").read_text(encoding="utf-8") == "VAL = 42\n"
    finally:
        tm = TransactionManager(repo)
        if tm.state_root.exists():
            shutil.rmtree(tm.state_root, ignore_errors=True)


def test_claude_worktree_remove_unknown_path_exits_zero(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, {"app.py": "VAL = 1\n"})
    try:
        rem = _run_hook(
            "claude-worktree-remove",
            {"cwd": str(repo), "worktreePath": str(tmp_path / "nonexistent-wt")},
        )
        assert rem.returncode == 0
    finally:
        tm = TransactionManager(repo)
        if tm.state_root.exists():
            shutil.rmtree(tm.state_root, ignore_errors=True)
