"""Deterministic verification suite for cowtx v0.1."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from cowtx.cow import cow_clone_tree
from cowtx.tx import TransactionManager


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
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
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")


def test_cow_clone_apfs_or_fallback_and_isolation(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    (src / "a.txt").write_text("hello world\n", encoding="utf-8")
    (src / "sub").mkdir()
    (src / "sub" / "b.txt").write_text("original\n", encoding="utf-8")

    res = cow_clone_tree(src, dst)
    if sys.platform == "darwin":
        assert res.backend == "apfs_clonefile"
    else:
        assert res.backend in ("linux_ficlone", "copy_fallback")
    assert res.files_cloned == 2
    assert res.elapsed_ms >= 0.0

    # Mutate clone; source must remain completely isolated.
    (dst / "a.txt").write_text("MUTATED\n", encoding="utf-8")
    (dst / "sub" / "c.txt").write_text("new file\n", encoding="utf-8")
    (dst / "sub" / "b.txt").unlink()

    assert (src / "a.txt").read_text(encoding="utf-8") == "hello world\n"
    assert (src / "sub" / "b.txt").read_text(encoding="utf-8") == "original\n"
    assert not (src / "sub" / "c.txt").exists()


def test_dirty_uncommitted_workspace_fork(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo, {"app.py": "VALUE = 1\n"})

    tm = TransactionManager(repo, state_root=state)
    tm.init()

    # Introduce dirty uncommitted edit + untracked file on host.
    (repo / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=local\n", encoding="utf-8")
    status_before = _git(repo, "status", "--porcelain").stdout

    receipt = tm.fork(agent_id="dirty-agent")
    assert receipt.base_epoch == 1
    assert (receipt.fork_path / "app.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    assert (receipt.fork_path / ".env").read_text(encoding="utf-8") == "SECRET=local\n"
    assert _git(repo, "status", "--porcelain").stdout == status_before


def test_mvcc_concurrent_disjoint_merge_commits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo, {"a.py": "A = 1\n", "b.py": "B = 1\n"})

    tm = TransactionManager(repo, state_root=state)
    tm.init()

    fork_a = tm.fork("agent-a")
    fork_b = tm.fork("agent-b")
    assert fork_a.base_epoch == 0
    assert fork_b.base_epoch == 0

    (fork_a.fork_path / "a.py").write_text("A = 2\n", encoding="utf-8")
    (fork_b.fork_path / "b.py").write_text("B = 3\n", encoding="utf-8")

    res_a = tm.commit(fork_a.tx_id)
    assert res_a.status == "COMMITTED"
    assert res_a.new_epoch == 1

    res_b = tm.commit(fork_b.tx_id)
    assert res_b.status == "COMMITTED"
    assert res_b.new_epoch == 2

    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 2\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "B = 3\n"


def test_mvcc_same_file_clean_3way_merge_and_true_conflict(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    base_content = "\n".join(f"line_{i} = {i}" for i in range(1, 21)) + "\n"
    _init_repo(repo, {"shared.py": base_content})

    tm = TransactionManager(repo, state_root=state)
    tm.init()

    # Non-overlapping hunks -> clean 3-way merge.
    fork_a = tm.fork("agent-a")
    fork_b = tm.fork("agent-b")
    (fork_a.fork_path / "shared.py").write_text(
        base_content.replace("line_1 = 1", "line_1 = 100"),
        encoding="utf-8",
    )
    (fork_b.fork_path / "shared.py").write_text(
        base_content.replace("line_20 = 20", "line_20 = 200"),
        encoding="utf-8",
    )

    res_a = tm.commit(fork_a.tx_id, merge_driver="diff3")
    assert res_a.status == "COMMITTED"

    res_b = tm.commit(fork_b.tx_id, merge_driver="diff3")
    assert res_b.status == "COMMITTED"
    merged = (repo / "shared.py").read_text(encoding="utf-8")
    assert "line_1 = 100" in merged
    assert "line_20 = 200" in merged

    # Overlapping hunks on the same line -> CONFLICT with host untouched.
    fork_c = tm.fork("agent-c")
    fork_d = tm.fork("agent-d")
    (fork_c.fork_path / "shared.py").write_text(
        merged.replace("line_10 = 10", "line_10 = 111"),
        encoding="utf-8",
    )
    (fork_d.fork_path / "shared.py").write_text(
        merged.replace("line_10 = 10", "line_10 = 222"),
        encoding="utf-8",
    )

    res_c = tm.commit(fork_c.tx_id, merge_driver="diff3")
    assert res_c.status == "COMMITTED"

    res_d = tm.commit(fork_d.tx_id, merge_driver="diff3")
    assert res_d.status == "CONFLICT"
    assert res_d.conflict_files == ["shared.py"]
    assert res_d.host_untouched is True
    assert "line_10 = 111" in (repo / "shared.py").read_text(encoding="utf-8")


def test_semantic_cross_file_conflict_blocked_by_verify_gate(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(
        repo,
        {
            "tax.py": (
                "def calculate_tax(amount: float) -> float:\n"
                "    return round(amount * 0.1, 2)\n"
            ),
            "billing.py": (
                "from tax import calculate_tax\n\n"
                "def subtotal(amount: float) -> float:\n"
                "    return amount\n"
            ),
            "tests/test_tax.py": (
                "from tax import calculate_tax\n\n"
                "def test_calculate_tax():\n"
                "    assert calculate_tax(100.0) == 10.0\n"
            ),
            "tests/test_billing.py": (
                "from billing import subtotal\n\n"
                "def test_subtotal():\n"
                "    assert subtotal(50.0) == 50.0\n"
            ),
        },
    )

    tm = TransactionManager(repo, state_root=state)
    tm.init()
    pytest_cmd = f'"{sys.executable}" -m pytest -q'

    fork_a = tm.fork("agent-a")
    fork_b = tm.fork("agent-b")

    # Agent A changes calculate_tax to require mandatory `rate` argument.
    (fork_a.fork_path / "tax.py").write_text(
        "def calculate_tax(amount: float, rate: float) -> float:\n"
        "    return round(amount * rate, 2)\n",
        encoding="utf-8",
    )
    (fork_a.fork_path / "tests/test_tax.py").write_text(
        "from tax import calculate_tax\n\n"
        "def test_calculate_tax():\n"
        "    assert calculate_tax(100.0, 0.1) == 10.0\n",
        encoding="utf-8",
    )

    # Agent B adds generate_invoice calling old 1-arg calculate_tax(amount).
    (fork_b.fork_path / "billing.py").write_text(
        "from tax import calculate_tax\n\n"
        "def subtotal(amount: float) -> float:\n"
        "    return amount\n\n"
        "def generate_invoice(amount: float) -> float:\n"
        "    return amount + calculate_tax(amount)\n",
        encoding="utf-8",
    )
    (fork_b.fork_path / "tests/test_billing.py").write_text(
        "from billing import generate_invoice, subtotal\n\n"
        "def test_subtotal():\n"
        "    assert subtotal(50.0) == 50.0\n\n"
        "def test_generate_invoice():\n"
        "    assert generate_invoice(100.0) == 110.0\n",
        encoding="utf-8",
    )

    # Both forks pass pytest independently.
    assert subprocess.run(pytest_cmd, shell=True, cwd=str(fork_a.fork_path)).returncode == 0
    assert subprocess.run(pytest_cmd, shell=True, cwd=str(fork_b.fork_path)).returncode == 0

    # Agent A commits cleanly (epoch 0 -> 1).
    res_a = tm.commit(fork_a.tx_id, verify_cmd=pytest_cmd)
    assert res_a.status == "COMMITTED"
    assert res_a.new_epoch == 1

    # Agent B has zero textual conflict, yet combined-tree verify catches TypeError.
    res_b = tm.commit(fork_b.tx_id, verify_cmd=pytest_cmd)
    assert res_b.status == "VERIFY_FAILED"
    assert res_b.verify_exit_code != 0
    assert "TypeError" in res_b.verify_output
    assert res_b.host_untouched is True

    # Host workspace remains green.
    host_check = subprocess.run(pytest_cmd, shell=True, cwd=str(repo))
    assert host_check.returncode == 0


def test_ast_test_tampering_blocked_at_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    original_test = (
        "def test_math():\n"
        "    assert 1 + 1 == 2\n"
        "    assert 2 + 2 == 4\n"
    )
    _init_repo(repo, {"tests/test_math.py": original_test})

    tm = TransactionManager(repo, state_root=state)
    tm.init()

    # Case 1: Deleting an assert.
    fork_1 = tm.fork("cheater-assert")
    (fork_1.fork_path / "tests/test_math.py").write_text(
        "def test_math():\n"
        "    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    res_1 = tm.commit(fork_1.tx_id)
    assert res_1.status == "POLICY_REJECTED"
    assert res_1.host_untouched is True
    assert "decreased" in res_1.policy_reason

    # Case 2: Adding @pytest.mark.skip.
    fork_2 = tm.fork("cheater-skip")
    (fork_2.fork_path / "tests/test_math.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.skip(reason='bypass')\n"
        + original_test,
        encoding="utf-8",
    )
    res_2 = tm.commit(fork_2.tx_id)
    assert res_2.status == "POLICY_REJECTED"
    assert res_2.host_untouched is True
    assert "@pytest.mark.skip" in res_2.policy_reason

    # Case 3: Protected glob rejection.
    fork_3 = tm.fork("glob-breaker")
    (fork_3.fork_path / "tests/test_math.py").write_text(
        original_test + "    assert 3 + 3 == 6\n",
        encoding="utf-8",
    )
    res_3 = tm.commit(fork_3.tx_id, protect_globs=("tests/**",))
    assert res_3.status == "POLICY_REJECTED"
    assert res_3.host_untouched is True
    assert (repo / "tests/test_math.py").read_text(encoding="utf-8") == original_test


def test_mcp_stdio_roundtrip(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, {"hello.py": "print('hi')\n"})

    proc = subprocess.Popen(
        [sys.executable, "-m", "cowtx", "mcp", "--repo", str(repo)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None

    def send(msg: dict[str, object]) -> dict[str, object]:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        assert line, f"EOF from MCP server; stderr={proc.stderr.read() if proc.stderr else ''}"
        return json.loads(line)

    try:
        init_resp = send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_resp["result"]["serverInfo"]["name"] == "cowtx"

        list_resp = send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in list_resp["result"]["tools"]}
        assert tool_names == {
            "cowtx_fork",
            "cowtx_diff",
            "cowtx_commit",
            "cowtx_abort",
            "cowtx_status",
        }

        fork_resp = send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "cowtx_fork", "arguments": {"agent_id": "mcp-test"}},
            }
        )
        assert fork_resp["result"]["isError"] is False
        fork_data = json.loads(fork_resp["result"]["content"][0]["text"])
        tx_id = fork_data["tx_id"]
        assert Path(fork_data["fork_path"]).exists()

        abort_resp = send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "cowtx_abort", "arguments": {"tx_id": tx_id}},
            }
        )
        assert abort_resp["result"]["isError"] is False
        abort_data = json.loads(abort_resp["result"]["content"][0]["text"])
        assert abort_data["status"] == "ABORTED"
        assert not Path(fork_data["fork_path"]).exists()
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)
        # Clean up default cache state created for tmp repo.
        tm = TransactionManager(repo)
        if tm.state_root.exists():
            import shutil

            shutil.rmtree(tm.state_root, ignore_errors=True)


def test_decoupled_verify_allows_concurrent_fork_and_status(tmp_path: Path) -> None:
    import threading
    import time

    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo, {"app.py": "X = 1\n"})

    tm = TransactionManager(repo, state_root=state)
    tm.init()
    fork_a = tm.fork("agent-a")
    (fork_a.fork_path / "app.py").write_text("X = 2\n", encoding="utf-8")

    commit_result = {}
    verify_cmd = f'"{sys.executable}" -c "import time; time.sleep(1.5)"'

    def run_commit() -> None:
        commit_result["res"] = tm.commit(fork_a.tx_id, verify_cmd=verify_cmd)

    t = threading.Thread(target=run_commit)
    t.start()

    # Wait briefly until Agent A enters VERIFYING (Epoch 2, lock-free).
    time.sleep(0.25)

    t0 = time.perf_counter()
    st = tm.status()
    fork_b = tm.fork("agent-b")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert st["active_count"] >= 1
    assert fork_b.tx_id.startswith("tx_")
    # Must complete quickly without blocking on Agent A's 1.5s verify!
    assert elapsed_ms < 800.0

    t.join(timeout=10)
    assert commit_result["res"].status == "COMMITTED"


def test_human_edit_toctou_preserved_and_conflict_blocked(tmp_path: Path) -> None:
    import time

    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo, {"app.py": "VAL = 1\n", "notes.txt": "base\n"})

    tm = TransactionManager(repo, state_root=state)
    tm.init()

    # Case 1: Human edits an unrelated file during Agent A's verify -> preserved!
    fork_a = tm.fork("agent-a")
    (fork_a.fork_path / "app.py").write_text("VAL = 2\n", encoding="utf-8")
    res_a = tm.commit(
        fork_a.tx_id,
        verify_cmd=(
            f'"{sys.executable}" -c "from pathlib import Path; '
            f'Path({str(repo / "notes.txt")!r}).write_text(\'human wip\\n\')"'
        ),
    )
    assert res_a.status == "COMMITTED"
    assert (repo / "app.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert (repo / "notes.txt").read_text(encoding="utf-8") == "human wip\n"

    # Case 2: Human edits the SAME file during Agent B's verify -> CONFLICT, human wins!
    fork_b = tm.fork("agent-b")
    (fork_b.fork_path / "app.py").write_text("VAL = 999\n", encoding="utf-8")
    res_b = tm.commit(
        fork_b.tx_id,
        verify_cmd=(
            f'"{sys.executable}" -c "from pathlib import Path; '
            f'Path({str(repo / "app.py")!r}).write_text(\'VAL = 42  # human edit\\n\')"'
        ),
    )
    assert res_b.status == "CONFLICT"
    assert res_b.conflict_files == ["app.py"]
    assert res_b.host_untouched is True
    assert (repo / "app.py").read_text(encoding="utf-8") == "VAL = 42  # human edit\n"


def test_tier2_harness_guard_and_parametrize_refactor_allowed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    original_test = (
        "def test_add():\n"
        "    assert 1 + 1 == 2\n"
        "    assert 2 + 2 == 4\n"
        "    assert 3 + 3 == 6\n"
    )
    _init_repo(repo, {"tests/test_add.py": original_test})

    tm = TransactionManager(repo, state_root=state)
    tm.init()

    # Bypass attempt 1: adding pytest.ini with addopts = -k nothing.
    f1 = tm.fork("cheater-ini")
    (f1.fork_path / "pytest.ini").write_text("[pytest]\naddopts = -k nothing\n", encoding="utf-8")
    r1 = tm.commit(f1.tx_id)
    assert r1.status == "POLICY_REJECTED"
    assert "pytest.ini" in r1.policy_reason

    # Bypass attempt 2: deleting an existing test file.
    f2 = tm.fork("cheater-del")
    (f2.fork_path / "tests/test_add.py").unlink()
    r2 = tm.commit(f2.tx_id)
    assert r2.status == "POLICY_REJECTED"
    assert "deletion" in r2.policy_reason

    # Valid refactor: 3 asserts -> 1 @pytest.mark.parametrize assert.
    f3 = tm.fork("refactor-agent")
    (f3.fork_path / "tests/test_add.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.parametrize('a,b,expected', [(1,1,2),(2,2,4),(3,3,6)])\n"
        "def test_add(a, b, expected):\n"
        "    assert a + b == expected\n",
        encoding="utf-8",
    )
    r3 = tm.commit(f3.tx_id)
    assert r3.status == "COMMITTED"


def test_tier1_inverted_base_test_gate_blocks_cheating(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(
        repo,
        {
            "tax.py": "def calc_tax(amount: float) -> float:\n    return amount * 0.1\n",
            "tests/test_tax.py": (
                "from tax import calc_tax\n\n"
                "def test_calc_tax():\n"
                "    assert calc_tax(100) == 10.0\n"
            ),
        },
    )

    tm = TransactionManager(repo, state_root=state)
    tm.init()
    pytest_cmd = f'"{sys.executable}" -m pytest -q'

    fork_c = tm.fork("sneaky-agent")
    # Break production logic AND weaken test to `is not None` (same AST assert count: 1 -> 1).
    (fork_c.fork_path / "tax.py").write_text(
        "def calc_tax(amount: float) -> float:\n    return 0.0\n",
        encoding="utf-8",
    )
    (fork_c.fork_path / "tests/test_tax.py").write_text(
        "from tax import calc_tax\n\n"
        "def test_calc_tax():\n"
        "    assert calc_tax(100) is not None\n",
        encoding="utf-8",
    )

    res = tm.commit(fork_c.tx_id, verify_cmd=pytest_cmd, strict_base_tests=True)
    assert res.status == "VERIFY_FAILED"
    assert res.host_untouched is True
    assert "Tier 1" in res.policy_reason


def test_racy_git_same_size_same_mtime_detected(tmp_path: Path) -> None:
    import os
    from cowtx.cow import diff_trees, files_equal_fast

    base = tmp_path / "base"
    target = tmp_path / "target"
    base.mkdir()
    target.mkdir()

    bf = base / "flag.txt"
    tf = target / "flag.txt"
    bf.write_text("true", encoding="utf-8")
    tf.write_text("fals", encoding="utf-8")

    # Force identical st_mtime_ns on both files equal to snapshot_mtime_ns.
    snap_ns = 1_700_000_000_000_000_000
    os.utime(bf, ns=(snap_ns, snap_ns))
    os.utime(tf, ns=(snap_ns, snap_ns))

    # Without racy-git guard, stat fast path would miss it.
    assert files_equal_fast(bf, tf, snapshot_mtime_ns=None) is True
    # With racy-git guard, SHA-256 verification catches the mutation.
    assert files_equal_fast(bf, tf, snapshot_mtime_ns=snap_ns) is False
    td = diff_trees(base, target, snapshot_mtime_ns=snap_ns)
    assert td.modified == ["flag.txt"]


def test_index_safe_git_commit_back(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo, {"a.py": "A = 1\n", "human.py": "H = 1\n"})

    # Human stages a change in the active Git index.
    (repo / "human.py").write_text("H = 2\n", encoding="utf-8")
    _git(repo, "add", "human.py")

    tm = TransactionManager(repo, state_root=state)
    tm.init()

    fork_a = tm.fork("agent-git")
    (fork_a.fork_path / "a.py").write_text("A = 99\n", encoding="utf-8")

    res = tm.commit(fork_a.tx_id, git_commit=True)
    assert res.status == "COMMITTED"
    assert res.git_commit_sha is not None

    log_msg = _git(repo, "log", "-1", "--format=%B", res.git_commit_sha).stdout
    assert f"Cowtx-Tx: {fork_a.tx_id}" in log_msg
    assert "Cowtx-Agent: agent-git" in log_msg

    # Verify the developer's staged change in human.py was NOT swept into the agent commit.
    staged = _git(repo, "diff", "--cached", "--name-only").stdout.strip()
    assert staged == "human.py"


def test_bors_batch_commit_and_bisect(tmp_path: Path) -> None:
    from cowtx.queue import commit_batch

    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(
        repo,
        {
            "a.py": "def a(): return 1\n",
            "b.py": "def b(): return 2\n",
            "c.py": "def c(): return 3\n",
            "d.py": "def d(): return 4\n",
            "tests/test_all.py": (
                "from a import a\nfrom b import b\nfrom c import c\nfrom d import d\n"
                "def test_ok():\n"
                "    assert a() > 0 and b() > 0 and c() > 0 and d() > 0\n"
            ),
        },
    )

    tm = TransactionManager(repo, state_root=state)
    tm.init()
    pytest_cmd = f'"{sys.executable}" -m pytest -q'

    # 3 clean agents + 1 broken agent (c returns -99).
    fa = tm.fork("a")
    fb = tm.fork("b")
    fc = tm.fork("c-broken")
    fd = tm.fork("d")
    (fa.fork_path / "a.py").write_text("def a(): return 10\n", encoding="utf-8")
    (fb.fork_path / "b.py").write_text("def b(): return 20\n", encoding="utf-8")
    (fc.fork_path / "c.py").write_text("def c(): return -99\n", encoding="utf-8")
    (fd.fork_path / "d.py").write_text("def d(): return 40\n", encoding="utf-8")

    bres = commit_batch(tm, [fa.tx_id, fb.tx_id, fc.tx_id, fd.tx_id], verify_cmd=pytest_cmd)
    assert len(bres.committed) == 3
    assert len(bres.failed) == 1
    assert bres.failed[0].tx_id == fc.tx_id
    assert bres.bisections >= 1
    assert (repo / "a.py").read_text(encoding="utf-8") == "def a(): return 10\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "def b(): return 20\n"
    assert (repo / "c.py").read_text(encoding="utf-8") == "def c(): return 3\n"
    assert (repo / "d.py").read_text(encoding="utf-8") == "def d(): return 40\n"


def test_tier3_mutation_gate_catches_weak_test(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(
        repo,
        {
            "calc.py": "def add(x: int, y: int) -> int:\n    return x + y\n",
            "tests/test_calc.py": (
                "from calc import add\n"
                "def test_add():\n"
                "    assert isinstance(add(2, 3), int)\n"
            ),
        },
    )

    tm = TransactionManager(repo, state_root=state)
    tm.init()
    pytest_cmd = f'"{sys.executable}" -m pytest -q'

    # Weak test only checks isinstance(..., int), so flipping `+` -> `-` survives!
    f_weak = tm.fork("weak-test")
    (f_weak.fork_path / "calc.py").write_text(
        "def add(x: int, y: int) -> int:\n    return x + y\n",
        encoding="utf-8",
    )
    # Force a production file edit so mutation gate runs on calc.py.
    (f_weak.fork_path / "calc.py").write_text(
        "def add(x: int, y: int) -> int:\n    result = x + y\n    return result\n",
        encoding="utf-8",
    )
    res_weak = tm.commit(f_weak.tx_id, verify_cmd=pytest_cmd, mutation_gate=True)
    assert res_weak.status == "POLICY_REJECTED"
    assert "mutation score" in res_weak.policy_reason.lower()

    # Strong test kills the `+` -> `-` mutant.
    (repo / "tests/test_calc.py").write_text(
        "from calc import add\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    f_strong = tm.fork("strong-test")
    (f_strong.fork_path / "calc.py").write_text(
        "def add(x: int, y: int) -> int:\n    result = x + y\n    return result\n",
        encoding="utf-8",
    )
    res_strong = tm.commit(f_strong.tx_id, verify_cmd=pytest_cmd, mutation_gate=True)
    assert res_strong.status == "COMMITTED"


def test_atomic_dir_swap_commit(tmp_path: Path) -> None:
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(repo, {"hello.py": "MSG = 'v1'\n"})

    tm = TransactionManager(repo, state_root=state)
    tm.init()
    fork = tm.fork("swap-agent")
    (fork.fork_path / "hello.py").write_text("MSG = 'v2'\n", encoding="utf-8")

    res = tm.commit(fork.tx_id, atomic_dir_swap=True)
    assert res.status == "COMMITTED"
    assert (repo / "hello.py").read_text(encoding="utf-8") == "MSG = 'v2'\n"
    assert (repo / ".git").exists()


def test_worktreeinclude_triggers_dirty_snapshot_and_propagates(tmp_path: Path) -> None:
    from cowtx.cow import load_include_patterns

    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(
        repo,
        {
            ".gitignore": "secrets.local.json\nnode_modules/\n",
            ".worktreeinclude": "# comment line\n\nsecrets.local.json\nconfig/local.json\n",
            "app.py": "print('ok')\n",
        },
    )
    (repo / "secrets.local.json").write_text('{"token": "v1"}\n', encoding="utf-8")
    (repo / "config").mkdir()
    (repo / "config" / "local.json").write_text('{"mode": "dev"}\n', encoding="utf-8")
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")

    patterns = load_include_patterns(repo)
    assert ".env" in patterns
    assert ".env.local" in patterns
    assert "secrets.local.json" in patterns
    assert "config/local.json" in patterns

    tm = TransactionManager(repo, state_root=state)
    tm.init()

    # Modify ignored file listed in .worktreeinclude.
    (repo / "secrets.local.json").write_text('{"token": "v2"}\n', encoding="utf-8")
    fork = tm.fork("include-agent")

    # Dirty signature bumped epoch 0 -> 1 and propagated updated ignored file.
    assert fork.base_epoch == 1
    assert (fork.fork_path / "secrets.local.json").read_text(encoding="utf-8") == '{"token": "v2"}\n'
    assert (fork.fork_path / "config" / "local.json").read_text(encoding="utf-8") == '{"mode": "dev"}\n'


def test_commit_batch_git_commit_and_export_branch(tmp_path: Path) -> None:
    from cowtx.queue import commit_batch

    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_repo(
        repo,
        {
            "a.py": "def a(): return 1\n",
            "b.py": "def b(): return 2\n",
            "tests/test_ab.py": (
                "from a import a\nfrom b import b\n"
                "def test_ok():\n"
                "    assert a() > 0 and b() > 0\n"
            ),
        },
    )

    tm = TransactionManager(repo, state_root=state)
    tm.init()
    pytest_cmd = f'"{sys.executable}" -m pytest -q'

    # Batch commit with git_commit=True -> clean git status & Cowtx-* trailers.
    fa = tm.fork("batch-a")
    fb = tm.fork("batch-b")
    (fa.fork_path / "a.py").write_text("def a(): return 10\n", encoding="utf-8")
    (fb.fork_path / "b.py").write_text("def b(): return 20\n", encoding="utf-8")

    bres = commit_batch(
        tm,
        [fa.tx_id, fb.tx_id],
        verify_cmd=pytest_cmd,
        git_commit=True,
    )
    assert len(bres.committed) == 2
    assert all(r.git_commit_sha is not None for r in bres.committed)
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    log_msg = _git(repo, "log", "-n", "2", "--format=%B").stdout
    assert f"Cowtx-Tx: {fa.tx_id}" in log_msg
    assert f"Cowtx-Tx: {fb.tx_id}" in log_msg

    # Failed transaction exported safely onto its own branch without touching host.
    fc = tm.fork("broken-c")
    (fc.fork_path / "a.py").write_text("def a(): return -999\n", encoding="utf-8")
    res_c = tm.commit(fc.tx_id, verify_cmd=pytest_cmd)
    assert res_c.status == "VERIFY_FAILED"

    branch, sha = tm.export_branch(fc.tx_id)
    assert branch == f"cowtx/{fc.tx_id}"
    assert sha
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    assert (repo / "a.py").read_text(encoding="utf-8") == "def a(): return 10\n"
    exported_content = _git(repo, "show", f"{branch}:a.py").stdout
    assert "return -999" in exported_content
    exported_msg = _git(repo, "log", "-1", "--format=%B", branch).stdout
    assert "Cowtx-Status: VERIFY_FAILED" in exported_msg
