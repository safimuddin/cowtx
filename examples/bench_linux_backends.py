"""Experiment 4B: Linux Btrfs (cp --reflink=always) & ext4 rootless OverlayFS benchmark.

Intended to run on a Linux host or inside a disposable Lima/OrbStack VM via
``examples/run_linux_bench_lima.sh``.
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

from cowtx.cow import cow_clone_tree
from cowtx.tx import TransactionManager


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, text=True)


def _populate_monorepo(repo: Path, num_dep_files: int = 25000) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "bench@cowtx.local")
    _git(repo, "config", "user.name", "cowtx-bench")

    src = repo / "src"
    for i in range(200):
        pkg = src / f"feature_{i // 10:02d}"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / f"index_{i:03d}.ts").write_text(
            f"export function compute{i}(n: number): number {{ return n * {i + 1}; }}\n",
            encoding="utf-8",
        )
    (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    (repo / ".env").write_text("NODE_ENV=development\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial monorepo")

    nm = repo / "node_modules"
    small_js = b"module.exports = function(x) { return x + 1; };\n" * 40
    for i in range(num_dep_files):
        pkg_dir = nm / f"@scope/pkg-{i % 250:03d}" / "lib"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / f"m_{i:05d}.js").write_bytes(small_js)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", required=True, help="Directory on target Btrfs or ext4 FS.")
    parser.add_argument("--mode", choices=("btrfs", "overlayfs"), required=True)
    parser.add_argument("--agents", type=int, default=4)
    args = parser.parse_args()

    if not sys.platform.startswith("linux"):
        print("bench_linux_backends.py must be run on Linux (use examples/run_linux_bench_lima.sh).")
        return 1

    work_dir = Path(args.work_dir).resolve()
    repo = work_dir / "monorepo"
    state = work_dir / "cowtx-state"
    _populate_monorepo(repo)

    results: dict[str, object] = {
        "mode": args.mode,
        "platform": sys.platform,
        "agents": args.agents,
    }

    if args.mode == "btrfs":
        tm = TransactionManager(repo, state_root=state)
        tm.init()
        t0 = time.perf_counter()
        receipts = [tm.fork(f"agent-{i}") for i in range(args.agents)]
        total_ms = (time.perf_counter() - t0) * 1000.0
        results["cowtx_total_ms"] = round(total_ms, 2)
        results["cowtx_median_clone_ms"] = round(statistics.median(r.clone_ms for r in receipts), 2)
        if shutil.which("btrfs"):
            du = subprocess.run(
                ["btrfs", "filesystem", "du", "-s", str(repo), *(str(r.fork_path) for r in receipts)],
                capture_output=True,
                text=True,
            )
            results["btrfs_du"] = du.stdout.strip()
        sample = receipts[0].fork_path / "node_modules/@scope/pkg-000/lib/m_00000.js"
        if shutil.which("filefrag") and sample.exists():
            ff = subprocess.run(["filefrag", "-v", str(sample)], capture_output=True, text=True)
            results["filefrag_sample"] = ff.stdout.strip()
    else:
        clones_dir = work_dir / "overlays"
        clones_dir.mkdir(parents=True, exist_ok=True)
        times: list[float] = []
        backends: list[str] = []
        for i in range(args.agents):
            dst = clones_dir / f"ov_{i}"
            res = cow_clone_tree(repo, dst, prefer_backend="overlayfs")
            times.append(res.elapsed_ms)
            backends.append(res.backend)
        results["backends"] = backends
        results["median_ms"] = round(statistics.median(times), 2)
        results["total_ms"] = round(sum(times), 2)

    # Baseline git worktree + copy
    wt_root = work_dir / "worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    for i in range(args.agents):
        wt = wt_root / f"wt_{i}"
        _git(repo, "worktree", "add", "-b", f"agent-{i}", str(wt), "HEAD")
        shutil.copytree(repo / "node_modules", wt / "node_modules", symlinks=True)
    results["worktree_total_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    out_path = Path(__file__).resolve().parent / "LINUX_BACKEND_RESULTS.json"
    out_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
