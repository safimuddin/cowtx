"""Realistic project benchmarks for cowtx v0.2 vs git worktree.

Measures:
  1. Realistic JS/TS monorepo tree (25,000 tiny files in node_modules/ + 200 tracked src files):
     separates raw clonefile(2) syscall time, total cowtx fork time, and git worktree + dep copy.
  2. Physical APFS container free-space delta (df -k /) vs logical du -sk.
  3. Multi-agent commit throughput & SQLITE_BUSY error rate (N = 1, 2, 4, 8):
     compares decoupled 3-epoch commits vs Bors batch-then-bisect commit_batch.
"""

from __future__ import annotations

import json
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from cowtx.queue import commit_batch
from cowtx.tx import TransactionManager


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def _df_avail_kb(path: Path) -> int:
    out = subprocess.check_output(["df", "-k", str(path)], text=True)
    lines = out.strip().splitlines()
    return int(lines[-1].split()[3])


def _du_kb(path: Path) -> int:
    out = subprocess.check_output(["du", "-sk", str(path)], text=True)
    return int(out.split()[0])


def _bench_realistic_monorepo(num_dep_files: int = 25000, num_agents: int = 4) -> dict[str, object]:
    """Benchmark a realistic 25,000-file small-file node_modules/ monorepo."""
    with tempfile.TemporaryDirectory(prefix="cowtx-real-js-") as tmp_str:
        tmp = Path(tmp_str)
        repo = tmp / "monorepo"
        state = tmp / "cowtx.noindex"
        repo.mkdir()

        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "bench@cowtx.local")
        _git(repo, "config", "user.name", "cowtx-bench")

        # 200 tracked source files.
        src = repo / "src"
        for i in range(200):
            pkg = src / f"feature_{i // 10:02d}"
            pkg.mkdir(parents=True, exist_ok=True)
            (pkg / f"index_{i:03d}.ts").write_text(
                f"export function compute{i}(n: number): number {{ return n * {i + 1}; }}\n",
                encoding="utf-8",
            )
        (repo / ".gitignore").write_text("node_modules/\ndist/\n.next/\n", encoding="utf-8")
        (repo / ".env").write_text("NODE_ENV=development\nAPI_URL=http://localhost:3000\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "initial monorepo")

        # Populate realistic nested small-file node_modules/ (avg ~2 KB per file).
        nm = repo / "node_modules"
        small_js = b"module.exports = function(x) { return x + 1; };\n" * 40  # ~1.9 KB
        for i in range(num_dep_files):
            pkg_dir = nm / f"@scope/pkg-{i % 250:03d}" / "lib"
            pkg_dir.mkdir(parents=True, exist_ok=True)
            (pkg_dir / f"m_{i:05d}.js").write_bytes(small_js)

        total_dep_mb = round((num_dep_files * len(small_js)) / (1024 * 1024), 1)

        # Arm A: cowtx v0.2 fork x num_agents
        tm = TransactionManager(repo, state_root=state)
        tm.init()

        avail_before_kb = _df_avail_kb(state)
        t0 = time.perf_counter()
        receipts = [tm.fork(f"agent-{i}") for i in range(num_agents)]
        cowtx_total_ms = (time.perf_counter() - t0) * 1000.0
        avail_after_kb = _df_avail_kb(state)
        cowtx_phys_delta_kb = max(0, avail_before_kb - avail_after_kb)
        cowtx_logical_kb = sum(_du_kb(r.fork_path) for r in receipts)

        # Verify .env and node_modules are immediately present in every fork.
        assert all((r.fork_path / ".env").exists() for r in receipts)
        assert all((r.fork_path / "node_modules").exists() for r in receipts)

        # Arm B: git worktree add x num_agents + copying node_modules & .env
        wt_root = tmp / "worktrees"
        wt_root.mkdir()
        wt_times_ms: list[float] = []
        wt_paths: list[Path] = []
        t0 = time.perf_counter()
        for i in range(num_agents):
            ti = time.perf_counter()
            wt = wt_root / f"wt_{i}"
            _git(repo, "worktree", "add", "-b", f"agent-{i}", str(wt), "HEAD")
            shutil.copy2(repo / ".env", wt / ".env")
            shutil.copytree(repo / "node_modules", wt / "node_modules", symlinks=True)
            wt_times_ms.append(round((time.perf_counter() - ti) * 1000.0, 2))
            wt_paths.append(wt)
        wt_total_ms = (time.perf_counter() - t0) * 1000.0
        wt_logical_kb = sum(_du_kb(p) for p in wt_paths)

        speedup = wt_total_ms / cowtx_total_ms if cowtx_total_ms > 0 else 0.0
        return {
            "dep_files": num_dep_files,
            "approx_dep_mb": total_dep_mb,
            "tracked_src_files": 200,
            "agents": num_agents,
            "backend": receipts[0].backend,
            "cowtx_total_ms": round(cowtx_total_ms, 2),
            "cowtx_avg_fork_ms": round(cowtx_total_ms / num_agents, 2),
            "cowtx_clonefile_median_ms": round(statistics.median(r.clone_ms for r in receipts), 2),
            "cowtx_per_fork_clone_ms": [r.clone_ms for r in receipts],
            "cowtx_logical_du_kb": cowtx_logical_kb,
            "cowtx_physical_df_delta_kb": cowtx_phys_delta_kb,
            "worktree_total_ms": round(wt_total_ms, 2),
            "worktree_avg_fork_ms": round(wt_total_ms / num_agents, 2),
            "worktree_per_fork_ms": wt_times_ms,
            "worktree_logical_du_kb": wt_logical_kb,
            "speedup_x": round(speedup, 2),
        }


def _bench_batch_vs_individual(agent_counts: tuple[int, ...] = (1, 2, 4, 8)) -> list[dict[str, object]]:
    """Compare individual decoupled commits vs Bors batch-then-bisect commit_batch."""
    rows: list[dict[str, object]] = []
    # Simulate a 250ms test suite per verify run so batching savings are clearly visible.
    verify_cmd = f'"{sys.executable}" -c "import time; time.sleep(0.25)"'

    for n in agent_counts:
        # Mode 1: Individual concurrent 3-epoch commits.
        with tempfile.TemporaryDirectory(prefix=f"cowtx-indiv-{n}-") as tmp_str:
            tmp = Path(tmp_str)
            repo = tmp / "repo"
            state = tmp / "state.noindex"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "bench@cowtx.local")
            _git(repo, "config", "user.name", "cowtx-bench")
            for i in range(n):
                (repo / f"f_{i}.py").write_text(f"VAL = {i}\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "init")

            tm = TransactionManager(repo, state_root=state)
            tm.init()
            forks = [tm.fork(f"agent-{i}") for i in range(n)]
            for i, fk in enumerate(forks):
                (fk.fork_path / f"f_{i}.py").write_text(f"VAL = {i + 100}\n", encoding="utf-8")

            errors: list[str] = []
            statuses: list[str] = []
            retries_total = 0
            lock = threading.Lock()

            def _worker(tx_id: str) -> None:
                nonlocal retries_total
                try:
                    res = tm.commit(tx_id, verify_cmd=verify_cmd, max_retries=max(5, n + 2))
                    with lock:
                        statuses.append(res.status)
                        retries_total += res.retries
                except Exception as exc:
                    with lock:
                        errors.append(f"{type(exc).__name__}: {exc}")

            t0 = time.perf_counter()
            threads = [threading.Thread(target=_worker, args=(fk.tx_id,)) for fk in forks]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            indiv_ms = (time.perf_counter() - t0) * 1000.0
            indiv_committed = sum(1 for s in statuses if s == "COMMITTED")

        # Mode 2: Bors batch commit (commit_batch).
        with tempfile.TemporaryDirectory(prefix=f"cowtx-batch-{n}-") as tmp_str:
            tmp = Path(tmp_str)
            repo = tmp / "repo"
            state = tmp / "state.noindex"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "bench@cowtx.local")
            _git(repo, "config", "user.name", "cowtx-bench")
            for i in range(n):
                (repo / f"f_{i}.py").write_text(f"VAL = {i}\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "init")

            tm = TransactionManager(repo, state_root=state)
            tm.init()
            forks = [tm.fork(f"agent-{i}") for i in range(n)]
            for i, fk in enumerate(forks):
                (fk.fork_path / f"f_{i}.py").write_text(f"VAL = {i + 100}\n", encoding="utf-8")

            t0 = time.perf_counter()
            bres = commit_batch(tm, [fk.tx_id for fk in forks], verify_cmd=verify_cmd)
            batch_ms = (time.perf_counter() - t0) * 1000.0

        rows.append(
            {
                "agents": n,
                "individual_ms": round(indiv_ms, 1),
                "individual_committed": indiv_committed,
                "individual_retries": retries_total,
                "sqlite_busy_errors": sum(1 for e in errors if "locked" in e.lower()),
                "batch_ms": round(batch_ms, 1),
                "batch_committed": len(bres.committed),
                "batch_verify_runs": bres.verify_runs,
                "batch_speedup_vs_indiv_x": round(indiv_ms / batch_ms, 2) if batch_ms > 0 else 0.0,
            }
        )

    return rows


def main() -> int:
    print("Running Benchmark 1: 25,000-file realistic node_modules/ monorepo (4 agents)...")
    mono = _bench_realistic_monorepo(num_dep_files=25000, num_agents=4)

    print("Running Benchmark 2: Multi-agent scaling N in {1, 2, 4, 8} (decoupled vs Bors batch)...")
    scaling = _bench_batch_vs_individual((1, 2, 4, 8))

    results = {
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "realistic_monorepo": mono,
        "multi_agent_scaling": scaling,
    }

    out_path = Path(__file__).resolve().parent / "REAL_PROJECT_BENCH_RESULTS.json"
    out_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    print("\n## Realistic Monorepo Benchmark (25,000 files in `node_modules/`)\n")
    print("| Metric | `cowtx` v0.2 (`apfs_clonefile`) | `git worktree` + copy |")
    print("| --- | --- | --- |")
    print(f"| 4 Parallel Workspaces (total) | **{mono['cowtx_total_ms']} ms** | {mono['worktree_total_ms']} ms |")
    print(f"| Avg per Workspace | **{mono['cowtx_avg_fork_ms']} ms** | {mono['worktree_avg_fork_ms']} ms |")
    print(f"| Median raw `clonefile(2)` syscall | {mono['cowtx_clonefile_median_ms']} ms | N/A |")
    print(f"| Physical `df -k` delta | **{mono['cowtx_physical_df_delta_kb']} KB** | (full copy) |")
    print(f"| Logical `du -sk` sum | {mono['cowtx_logical_du_kb']} KB | {mono['worktree_logical_du_kb']} KB |")
    print(f"| Speedup | **{mono['speedup_x']}× faster** | 1.00× |\n")

    print("## Multi-Agent Commit Scaling (250 ms simulated test suite)\n")
    print("| Agents ($N$) | Decoupled 3-Epoch (ms) | `SQLITE_BUSY` | Retries | Bors Batch (ms) | Verify Runs | Batch Speedup |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    for r in scaling:
        print(
            f"| {r['agents']} | {r['individual_ms']} | {r['sqlite_busy_errors']} | "
            f"{r['individual_retries']} | {r['batch_ms']} | {r['batch_verify_runs']} | "
            f"**{r['batch_speedup_vs_indiv_x']}×** |"
        )
    print(f"\nSaved JSON report to `{out_path}`")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
