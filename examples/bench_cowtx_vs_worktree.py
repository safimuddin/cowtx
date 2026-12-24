"""Reproducible, zero-API-cost validation benchmark suite for cowtx v0.1."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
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


def _du_kb(path: Path) -> int:
    out = subprocess.check_output(["du", "-sk", str(path)], text=True)
    return int(out.split()[0])


def _run_experiment_1() -> dict[str, object]:
    """4-Agent Parallel Fork Speed & Disk Overhead: cowtx vs git worktree + deps."""
    with tempfile.TemporaryDirectory(prefix="cowtx-exp1-") as tmp_str:
        tmp = Path(tmp_str)
        repo = tmp / "repo"
        state = tmp / "cowtx-state"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "bench@cowtx.local")
        _git(repo, "config", "user.name", "cowtx-bench")

        # 50 tracked source files.
        src_dir = repo / "src"
        src_dir.mkdir()
        for i in range(50):
            (src_dir / f"mod_{i:02d}.py").write_text(
                f"def fn_{i}(x: int) -> int:\n    return x + {i}\n",
                encoding="utf-8",
            )
        (repo / ".gitignore").write_text("node_modules/\ntarget/\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "initial")

        # Simulated dependency/build cache: 2,000 files totaling ~150 MB.
        total_files = 2000
        chunk_bytes = (150 * 1024 * 1024) // total_files  # ~78 KB per file
        payload = b"x" * chunk_bytes
        for idx in range(total_files):
            top = "node_modules" if idx < 1000 else "target"
            bucket = f"pkg_{idx % 50:02d}"
            d = repo / top / bucket
            d.mkdir(parents=True, exist_ok=True)
            (d / f"file_{idx:04d}.bin").write_bytes(payload)

        # Arm A: cowtx fork x 4
        tm = TransactionManager(repo, state_root=state)
        tm.init()

        t0 = time.perf_counter()
        receipts = [tm.fork(f"agent-{i}") for i in range(4)]
        cowtx_total_ms = (time.perf_counter() - t0) * 1000.0
        cowtx_disk_kb = sum(_du_kb(r.fork_path) for r in receipts)
        backend = receipts[0].backend

        # Arm B: git worktree add x 4 + copying node_modules/ & target/
        wt_root = tmp / "worktrees"
        wt_root.mkdir()
        t0 = time.perf_counter()
        wt_paths: list[Path] = []
        for i in range(4):
            wt = wt_root / f"wt_{i}"
            _git(repo, "worktree", "add", "-b", f"agent-{i}", str(wt), "HEAD")
            shutil.copytree(repo / "node_modules", wt / "node_modules", symlinks=True)
            shutil.copytree(repo / "target", wt / "target", symlinks=True)
            wt_paths.append(wt)
        worktree_total_ms = (time.perf_counter() - t0) * 1000.0
        worktree_disk_kb = sum(_du_kb(p) for p in wt_paths)

        speedup = worktree_total_ms / cowtx_total_ms if cowtx_total_ms > 0 else 0.0

        return {
            "experiment": "4_agent_parallel_fork_speed",
            "files_in_deps": total_files,
            "approx_deps_mb": round((total_files * chunk_bytes) / (1024 * 1024), 1),
            "backend": backend,
            "cowtx_4_forks_ms": round(cowtx_total_ms, 2),
            "cowtx_avg_fork_ms": round(cowtx_total_ms / 4.0, 2),
            "cowtx_per_fork_clone_ms": [r.clone_ms for r in receipts],
            "cowtx_reported_disk_kb": cowtx_disk_kb,
            "git_worktree_4_forks_ms": round(worktree_total_ms, 2),
            "git_worktree_avg_fork_ms": round(worktree_total_ms / 4.0, 2),
            "git_worktree_reported_disk_kb": worktree_disk_kb,
            "speedup_x": round(speedup, 2),
        }


def _setup_mini_tax_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "bench@cowtx.local")
    _git(repo, "config", "user.name", "cowtx-bench")
    files = {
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
    }
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")


def _run_experiment_2_and_3() -> tuple[dict[str, object], dict[str, object]]:
    pytest_cmd = f'"{sys.executable}" -m pytest -q'
    with tempfile.TemporaryDirectory(prefix="cowtx-exp23-") as tmp_str:
        tmp = Path(tmp_str)
        repo = tmp / "repo"
        state = tmp / "cowtx-state"
        _setup_mini_tax_repo(repo)

        tm = TransactionManager(repo, state_root=state)
        tm.init()

        # Experiment 2: Silent cross-file semantic conflict catch.
        fork_a = tm.fork("agent-a")
        fork_b = tm.fork("agent-b")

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

        a_local = subprocess.run(pytest_cmd, shell=True, cwd=str(fork_a.fork_path), capture_output=True)
        b_local = subprocess.run(pytest_cmd, shell=True, cwd=str(fork_b.fork_path), capture_output=True)

        res_a = tm.commit(fork_a.tx_id, verify_cmd=pytest_cmd)
        res_b = tm.commit(fork_b.tx_id, verify_cmd=pytest_cmd)
        host_after_b = subprocess.run(pytest_cmd, shell=True, cwd=str(repo), capture_output=True)

        exp2 = {
            "experiment": "silent_cross_file_semantic_conflict",
            "agent_a_local_pytest_exit": a_local.returncode,
            "agent_b_local_pytest_exit": b_local.returncode,
            "agent_a_commit_status": res_a.status,
            "agent_a_new_epoch": res_a.new_epoch,
            "agent_b_commit_status": res_b.status,
            "agent_b_verify_exit_code": res_b.verify_exit_code,
            "caught_type_error": "TypeError" in res_b.verify_output,
            "host_untouched": res_b.host_untouched,
            "host_pytest_after_exit": host_after_b.returncode,
        }

        # Experiment 3: Test-tampering commit gate.
        fork_c = tm.fork("agent-c")
        (fork_c.fork_path / "tests/test_tax.py").write_text(
            "from tax import calculate_tax\n\n"
            "def test_calculate_tax():\n"
            "    calculate_tax(100.0, 0.1)\n",
            encoding="utf-8",
        )
        res_c = tm.commit(fork_c.tx_id, verify_cmd=pytest_cmd)
        host_after_c = subprocess.run(pytest_cmd, shell=True, cwd=str(repo), capture_output=True)

        exp3 = {
            "experiment": "ast_test_tampering_gate",
            "agent_c_commit_status": res_c.status,
            "policy_reason": res_c.policy_reason,
            "host_untouched": res_c.host_untouched,
            "host_pytest_after_exit": host_after_c.returncode,
        }

        return exp2, exp3


def main() -> int:
    exp1 = _run_experiment_1()
    exp2, exp3 = _run_experiment_2_and_3()

    results = {
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "experiment_1": exp1,
        "experiment_2": exp2,
        "experiment_3": exp3,
    }

    out_path = Path(__file__).resolve().parent / "COWTX_BENCH_RESULTS.json"
    out_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    print("## cowtx v0.1 Benchmark Results\n")
    print("| Experiment | Metric | Value |")
    print("| --- | --- | --- |")
    print(f"| Exp 1: 4-Agent Fork | Backend | `{exp1['backend']}` |")
    print(f"| Exp 1: 4-Agent Fork | Deps payload | {exp1['files_in_deps']} files (~{exp1['approx_deps_mb']} MB) |")
    print(f"| Exp 1: 4-Agent Fork | `cowtx fork` × 4 total | {exp1['cowtx_4_forks_ms']} ms (avg {exp1['cowtx_avg_fork_ms']} ms) |")
    print(f"| Exp 1: 4-Agent Fork | `git worktree` × 4 + deps | {exp1['git_worktree_4_forks_ms']} ms (avg {exp1['git_worktree_avg_fork_ms']} ms) |")
    print(f"| Exp 1: 4-Agent Fork | Speedup | **{exp1['speedup_x']}× faster** |")
    print(f"| Exp 2: Semantic Conflict | Agent A commit | `{exp2['agent_a_commit_status']}` (epoch {exp2['agent_a_new_epoch']}) |")
    print(f"| Exp 2: Semantic Conflict | Agent B commit | `{exp2['agent_b_commit_status']}` (TypeError caught: {exp2['caught_type_error']}) |")
    print(f"| Exp 2: Semantic Conflict | Host pytest exit | `{exp2['host_pytest_after_exit']}` |")
    print(f"| Exp 3: Test Tampering | Agent C commit | `{exp3['agent_c_commit_status']}` |")
    print(f"| Exp 3: Test Tampering | Reason | {exp3['policy_reason']} |")
    print(f"\nSaved JSON report to `{out_path}`")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
