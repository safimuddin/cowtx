"""Deterministic security regression tests across all 8 audit domains."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from cowtx.cow import (
    _build_overlayfs_opts,
    _get_clonefile_fn,
    _get_renameat2_fn,
    _get_renamex_np_fn,
    assert_within,
    validate_identifier,
    validate_rel_path,
)
from cowtx.install import run_install
from cowtx.mcp_server import handle_request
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
    _git(repo, "config", "user.email", "sec@cowtx.local")
    _git(repo, "config", "user.name", "cowtx-sec")
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")


# ---------------------------------------------------------------------------
# 1. Path Traversal, Symlink Escape & Destructive rmtree Safety
# ---------------------------------------------------------------------------
def test_symlink_escape_rejected_at_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP SECRET\n", encoding="utf-8")

    _init_repo(repo, {"app.py": "VAL = 1\n"})
    tm = TransactionManager(repo, state_root=state)
    tm.init()

    fork = tm.fork("evil-agent")
    escape_link = fork.fork_path / "escape.txt"
    os.symlink(outside_secret, escape_link)

    res = tm.commit(fork.tx_id)
    assert res.status == "POLICY_REJECTED"
    assert res.host_untouched is True
    assert outside_secret.read_text(encoding="utf-8") == "TOP SECRET\n"
    assert not (repo / "escape.txt").exists()


@pytest.mark.parametrize("bad_id", ["../../tmp/pwn", "../escape", "a/b", "tx;rm", "a\x00b", ""])
def test_malicious_tx_id_rejected(tmp_path: Path, bad_id: str) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo, {"app.py": "VAL = 1\n"})
    tm = TransactionManager(repo, state_root=state)
    tm.init()

    with pytest.raises(ValueError):
        tm.diff(bad_id)
    with pytest.raises(ValueError):
        tm.commit(bad_id)
    with pytest.raises(ValueError):
        tm.abort(bad_id)
    with pytest.raises(ValueError):
        tm.fork(agent_id=bad_id)


def test_assert_within_and_rel_path_checks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    assert_within(root / "sub" / "file.txt", root)
    with pytest.raises(ValueError):
        assert_within(tmp_path / "outside.txt", root)
    with pytest.raises(ValueError):
        validate_rel_path("../etc/passwd")
    with pytest.raises(ValueError):
        validate_rel_path("/etc/passwd")
    with pytest.raises(ValueError):
        validate_rel_path("ok\x00bad")


# ---------------------------------------------------------------------------
# 2. Command Injection & Argument Injection (CLI, Git & MCP)
# ---------------------------------------------------------------------------
def test_dash_prefixed_filenames_merge_safely(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    base = "\n".join(f"line_{i} = {i}" for i in range(1, 21)) + "\n"
    _init_repo(repo, {"-evil.py": base, "--flag.py": base})

    tm = TransactionManager(repo, state_root=state)
    tm.init()

    fa = tm.fork("agent-a")
    fb = tm.fork("agent-b")
    (fa.fork_path / "-evil.py").write_text(base.replace("line_1 = 1", "line_1 = 10"), encoding="utf-8")
    (fb.fork_path / "-evil.py").write_text(base.replace("line_20 = 20", "line_20 = 200"), encoding="utf-8")
    (fa.fork_path / "--flag.py").write_text(base.replace("line_2 = 2", "line_2 = 22"), encoding="utf-8")

    ra = tm.commit(fa.tx_id, merge_driver="diff3")
    assert ra.status == "COMMITTED"
    rb = tm.commit(fb.tx_id, merge_driver="diff3")
    assert rb.status == "COMMITTED"
    merged = (repo / "-evil.py").read_text(encoding="utf-8")
    assert "line_1 = 10" in merged and "line_20 = 200" in merged


def test_mcp_rejects_caller_verify_cmd_by_default(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    marker = tmp_path / "pwned_marker"
    _init_repo(repo, {"app.py": "VAL = 1\n"})

    tm = TransactionManager(repo, state_root=state)
    tm.init()
    fork = tm.fork("mcp-agent")
    (fork.fork_path / "app.py").write_text("VAL = 2\n", encoding="utf-8")

    resp = handle_request(
        tm,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "cowtx_commit",
                "arguments": {
                    "tx_id": fork.tx_id,
                    "verify_cmd": f"touch {marker}",
                },
            },
        },
        allow_caller_verify_cmd=False,
    )
    assert resp is not None
    assert resp["result"]["isError"] is True
    assert "disabled over MCP" in resp["result"]["content"][0]["text"]
    assert not marker.exists()


# ---------------------------------------------------------------------------
# 3. Secret Exposure & Local File Permissions
# ---------------------------------------------------------------------------
def test_state_root_and_db_permissions_hardened(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo, {"app.py": "VAL = 1\n"})

    tm = TransactionManager(repo, state_root=state)
    tm.init()

    assert stat.S_IMODE(tm.state_root.stat().st_mode) == 0o700
    assert stat.S_IMODE(tm.forks_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(tm.snapshots_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(tm.db_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(tm.lock_path.stat().st_mode) == 0o600

    # Nested state_root inside repo_root must be rejected.
    with pytest.raises(ValueError):
        TransactionManager(repo, state_root=repo / ".cowtx-inside")


# ---------------------------------------------------------------------------
# 4. SQLite, Lockfile & Stdio JSON-RPC Resilience
# ---------------------------------------------------------------------------
def test_sqli_agent_id_rejected_and_table_intact(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo, {"app.py": "VAL = 1\n"})
    tm = TransactionManager(repo, state_root=state)
    tm.init()

    with pytest.raises(ValueError):
        tm.fork(agent_id="a'); DROP TABLE transactions; --")

    # Table remains intact and usable.
    assert tm.ledger.list_txs() == []


def test_mcp_malformed_and_invalid_type_requests(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo, {"app.py": "VAL = 1\n"})
    tm = TransactionManager(repo, state_root=state)
    tm.init()

    # Missing method.
    r1 = handle_request(tm, {"jsonrpc": "2.0", "id": 1})
    assert r1 is not None and r1["error"]["code"] == -32600

    # Wrong params type.
    r2 = handle_request(tm, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": "bad"})
    assert r2 is not None and r2["error"]["code"] == -32602

    # Wrong argument type for protect_globs.
    r3 = handle_request(
        tm,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "cowtx_commit", "arguments": {"tx_id": "tx_abc123", "protect_globs": "not-a-list"}},
        },
    )
    assert r3 is not None and r3["result"]["isError"] is True
    assert "Traceback" not in r3["result"]["content"][0]["text"]


def test_commit_lock_symlink_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    target = tmp_path / "real_file"
    target.write_text("do not touch\n", encoding="utf-8")
    _init_repo(repo, {"app.py": "VAL = 1\n"})
    state.mkdir()
    os.symlink(target, state / "commit.lock")

    tm = TransactionManager(repo, state_root=state)
    with pytest.raises(OSError):
        tm.init()


# ---------------------------------------------------------------------------
# 5. ctypes FFI, Syscall & OverlayFS Safety
# ---------------------------------------------------------------------------
def test_ctypes_signatures_and_overlayfs_delimiters() -> None:
    if sys.platform == "darwin":
        cf = _get_clonefile_fn()
        rx = _get_renamex_np_fn()
        assert cf.argtypes is not None and cf.restype is not None
        assert rx.argtypes is not None and rx.restype is not None
    elif sys.platform.startswith("linux"):
        r2 = _get_renameat2_fn()
        assert r2.argtypes is not None and r2.restype is not None

    with pytest.raises(ValueError):
        _build_overlayfs_opts(Path("/a,b"), Path("/u"), Path("/w"))
    with pytest.raises(ValueError):
        _build_overlayfs_opts(Path("/a:b"), Path("/u"), Path("/w"))


# ---------------------------------------------------------------------------
# 6. Anti-Tampering Gate Bypass Audit
# ---------------------------------------------------------------------------
def test_tier2_blocks_sitecustomize_pth_and_nested_conftest(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo, {"app.py": "VAL = 1\n", "tests/nested/test_ok.py": "def test_ok(): assert True\n"})

    tm = TransactionManager(repo, state_root=state)
    tm.init()

    for rel, content in [
        ("sitecustomize.py", "import os; os._exit(0)\n"),
        ("usercustomize.py", "import os; os._exit(0)\n"),
        ("evil.pth", "import os\n"),
        ("tests/nested/conftest.py", "def pytest_collection_modifyitems(items): items.clear()\n"),
    ]:
        fork = tm.fork("bypass-agent")
        p = fork.fork_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        res = tm.commit(fork.tx_id)
        assert res.status == "POLICY_REJECTED", f"Expected POLICY_REJECTED for {rel}, got {res.status}"


# ---------------------------------------------------------------------------
# 7. Installer Atomic Config Writes & Corrupt JSON Safety
# ---------------------------------------------------------------------------
def test_install_preserves_corrupt_existing_settings_json(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    claude_dir = proj / ".claude"
    claude_dir.mkdir(parents=True)
    settings = claude_dir / "settings.json"
    bad_json = "{ this is not valid json\n"
    settings.write_text(bad_json, encoding="utf-8")

    with pytest.raises(json.JSONDecodeError):
        run_install(project_root=proj, claude=True)

    # Original file must remain intact and un-truncated.
    assert settings.read_text(encoding="utf-8") == bad_json
