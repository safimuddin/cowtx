"""Native Claude Code WorktreeCreate / WorktreeRemove hook adapters."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import TextIO

from cowtx.cow import validate_identifier
from cowtx.tx import TransactionManager

MAX_HOOK_STDIN_BYTES = 4 * 1024 * 1024  # 4 MB


def _resolve_repo_root(cwd: str | Path) -> Path:
    cur = Path(cwd).resolve()
    while True:
        if (cur / ".git").exists():
            return cur
        parent = cur.parent
        if parent == cur:
            return Path(cwd).resolve()
        cur = parent


def _read_payload(stdin: TextIO) -> dict[str, object]:
    raw = stdin.read(MAX_HOOK_STDIN_BYTES + 1)
    if len(raw.encode("utf-8", errors="replace")) > MAX_HOOK_STDIN_BYTES:
        raise ValueError("Hook payload exceeds 4 MB limit")
    raw = raw.strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Hook payload must be a JSON object")
    return data


def handle_claude_worktree_create(
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Handle Claude Code ``WorktreeCreate`` hook.

    Writes ONLY valid JSON to stdout containing ``hookSpecificOutput.worktreePath``.
    """
    in_s = stdin if stdin is not None else sys.stdin
    out_s = stdout if stdout is not None else sys.stdout
    err_s = stderr if stderr is not None else sys.stderr

    try:
        payload = _read_payload(in_s)
        cwd = payload.get("cwd") or os.getcwd()
        repo_root = _resolve_repo_root(str(cwd))

        session_id = str(payload.get("session_id") or "session")
        raw_agent_id = (
            str(payload["name"])
            if payload.get("name")
            else str(payload["agent_id"])
            if payload.get("agent_id")
            else f"claude-{session_id[:8]}"
        )
        agent_id = re.sub(r"[^a-zA-Z0-9_-]", "-", raw_agent_id)[:64] or "claude-agent"
        validate_identifier(agent_id, "agent_id")

        tm = TransactionManager(repo_root)
        tm.init()
        receipt = tm.fork(agent_id=agent_id)

        response = {
            "hookSpecificOutput": {
                "worktreePath": str(receipt.fork_path),
            }
        }
        out_s.write(json.dumps(response) + "\n")
        out_s.flush()
        return 0
    except Exception as exc:
        err_s.write(f"cowtx hook claude-worktree-create error: {exc}\n")
        err_s.flush()
        return 1


def handle_claude_worktree_remove(
    *,
    stdin: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Handle Claude Code ``WorktreeRemove`` hook safely (exits 0 on non-fatal outcomes)."""
    in_s = stdin if stdin is not None else sys.stdin
    err_s = stderr if stderr is not None else sys.stderr

    try:
        payload = _read_payload(in_s)
        cwd = payload.get("cwd") or os.getcwd()
        repo_root = _resolve_repo_root(str(cwd))

        ws_raw = payload.get("worktreePath") or payload.get("worktree_path")
        if not ws_raw:
            return 0

        tm = TransactionManager(repo_root)
        if not tm.db_path.exists():
            return 0

        rec = tm.ledger.get_tx_by_workspace_path(str(ws_raw))
        if rec is None or rec.status != "ACTIVE":
            return 0

        auto_commit = os.environ.get("COWTX_AUTO_COMMIT") == "1"
        if auto_commit:
            verify_cmd = os.environ.get("COWTX_VERIFY_CMD") or None
            git_commit = os.environ.get("COWTX_GIT_COMMIT") == "1"
            res = tm.commit(
                rec.tx_id,
                verify_cmd=verify_cmd,
                strict_base_tests=True,
                git_commit=git_commit,
            )
            if res.status != "COMMITTED":
                reason = res.policy_reason or res.verify_output or f"status={res.status}"
                err_s.write(
                    f"cowtx auto-commit did not promote {rec.tx_id} ({res.status}): {reason}\n"
                    f"Workspace preserved at {rec.fork_path}\n"
                )
                err_s.flush()
            return 0

        td = tm.diff(rec.tx_id)
        if td.is_empty():
            tm.abort(rec.tx_id)
            return 0

        err_s.write(
            f"cowtx preserved dirty transaction {rec.tx_id} ({len(td.all_changed())} changed file(s)).\n"
            f"  Inspect: cowtx diff {rec.tx_id}\n"
            f"  Commit:  cowtx commit {rec.tx_id}\n"
            f"  Abort:   cowtx abort {rec.tx_id}\n"
        )
        err_s.flush()
        return 0
    except Exception as exc:
        err_s.write(f"cowtx hook claude-worktree-remove warning: {exc}\n")
        err_s.flush()
        return 0
