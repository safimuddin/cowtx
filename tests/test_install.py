"""Tests for the one-command `cowtx install` drop-in installer."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


def _run_install(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "cowtx", "install", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )


def test_install_all_idempotent_preserves_existing_and_uninstalls(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".codex").mkdir(parents=True)
    (proj / ".cursor").mkdir(parents=True)

    # Pre-populate existing user configs.
    claude_settings = proj / ".claude" / "settings.json"
    claude_settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": "echo existing-hook"}]}
                    ]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    mcp_json = proj / ".mcp.json"
    mcp_json.write_text(
        json.dumps(
            {"mcpServers": {"other-tool": {"command": "other", "args": ["serve"]}}},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    codex_toml = proj / ".codex" / "config.toml"
    codex_toml.write_text(
        'model = "o3"\n\n[mcp_servers.existing]\ncommand = "ex"\nargs = []\n',
        encoding="utf-8",
    )
    cursor_mcp = proj / ".cursor" / "mcp.json"
    cursor_mcp.write_text(
        json.dumps(
            {"mcpServers": {"cursor-existing": {"command": "cur", "args": []}}},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # Run --dry-run first: must NOT modify files.
    dry = _run_install("--all", "--dry-run", cwd=proj)
    assert dry.returncode == 0, dry.stderr
    assert "cowtx" not in codex_toml.read_text(encoding="utf-8")

    # Run install --all twice for idempotency.
    r1 = _run_install("--all", cwd=proj)
    assert r1.returncode == 0, r1.stderr
    r2 = _run_install("--all", cwd=proj)
    assert r2.returncode == 0, r2.stderr

    # Verify Claude settings.json preserved PreToolUse and added Worktree hooks exactly once.
    cs = json.loads(claude_settings.read_text(encoding="utf-8"))
    assert len(cs["hooks"]["PreToolUse"]) == 1
    assert len(cs["hooks"]["WorktreeCreate"]) == 1
    assert len(cs["hooks"]["WorktreeRemove"]) == 1

    # Verify .mcp.json preserved other-tool and added cowtx.
    mj = json.loads(mcp_json.read_text(encoding="utf-8"))
    assert "other-tool" in mj["mcpServers"]
    assert "cowtx" in mj["mcpServers"]

    # Verify Codex config.toml preserved model & existing table and added managed block once.
    ct = codex_toml.read_text(encoding="utf-8")
    assert 'model = "o3"' in ct
    assert "[mcp_servers.existing]" in ct
    assert ct.count("# BEGIN cowtx-managed") == 1
    assert "tool_timeout_sec = 300" in ct

    # Verify Cursor mcp.json preserved cursor-existing and added cowtx.
    cj = json.loads(cursor_mcp.read_text(encoding="utf-8"))
    assert "cursor-existing" in cj["mcpServers"]
    assert "cowtx" in cj["mcpServers"]

    # Uninstall cleanly.
    ru = _run_install("--all", "--uninstall", cwd=proj)
    assert ru.returncode == 0, ru.stderr

    cs_after = json.loads(claude_settings.read_text(encoding="utf-8"))
    assert "PreToolUse" in cs_after["hooks"]
    assert "WorktreeCreate" not in cs_after["hooks"]
    assert "WorktreeRemove" not in cs_after["hooks"]

    mj_after = json.loads(mcp_json.read_text(encoding="utf-8"))
    assert "other-tool" in mj_after["mcpServers"]
    assert "cowtx" not in mj_after["mcpServers"]

    ct_after = codex_toml.read_text(encoding="utf-8")
    assert "[mcp_servers.existing]" in ct_after
    assert "cowtx-managed" not in ct_after

    cj_after = json.loads(cursor_mcp.read_text(encoding="utf-8"))
    assert "cursor-existing" in cj_after["mcpServers"]
    assert "cowtx" not in cj_after["mcpServers"]
