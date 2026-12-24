"""Experiment 4C: Real open-source repository stress test for cowtx v0.3."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from pathlib import Path

from cowtx.queue import commit_batch
from cowtx.tx import TransactionManager


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Stress-test cowtx on a real local repo.")
    parser.add_argument("--repo", required=True, help="Path to target Git repository.")
    parser.add_argument("--verify", required=True, help="Verification command (e.g. 'npm test' or 'pytest -q').")
    args = parser.parse_args()

    repo = Path(args.repo).resolve()
    verify_cmd = args.verify

    # 1. Verify initial state passes.
    t0 = time.perf_counter()
    init_v = subprocess.run(verify_cmd, shell=True, cwd=str(repo), capture_output=True, text=True)
    if init_v.returncode != 0:
        print(f"Initial --verify failed (exit {init_v.returncode}):\n{init_v.stdout}\n{init_v.stderr}")
        return 1
    init_verify_ms = (time.perf_counter() - t0) * 1000.0

    # 2. Fork 4 parallel workspaces.
    tm = TransactionManager(repo)
    tm.init()
    t0 = time.perf_counter()
    receipts = [tm.fork(f"oss-agent-{i}") for i in range(4)]
    fork_total_ms = (time.perf_counter() - t0) * 1000.0

    # Check node_modules/.bin symlinks if present.
    symlink_check = "not_present"
    host_bin = repo / "node_modules" / ".bin"
    if host_bin.is_dir():
        ok = True
        for entry in host_bin.iterdir():
            if entry.is_symlink():
                expected = os.readlink(entry)
                for r in receipts:
                    cloned = r.fork_path / "node_modules" / ".bin" / entry.name
                    if not cloned.is_symlink() or os.readlink(cloned) != expected:
                        ok = False
        symlink_check = "ok" if ok else "mismatch"

    # 3. Apply 4 disjoint non-invasive marker edits.
    marker_files: list[str] = []
    for i, r in enumerate(receipts):
        rel = f".cowtx_stress_agent_{i}.txt"
        marker_files.append(rel)
        (r.fork_path / rel).write_text(f"cowtx stress marker {i}\n", encoding="utf-8")

    # 4. Run Bors batch commit with --git-commit.
    t0 = time.perf_counter()
    bres = commit_batch(tm, [r.tx_id for r in receipts], verify_cmd=verify_cmd, git_commit=True)
    batch_ms = (time.perf_counter() - t0) * 1000.0

    git_status_after = _git(repo, "status", "--porcelain").stdout.strip()
    git_log_tail = _git(repo, "log", "-n", "4", "--format=%B").stdout

    results = {
        "repo": str(repo),
        "verify_cmd": verify_cmd,
        "initial_verify_ms": round(init_verify_ms, 2),
        "fork_4_total_ms": round(fork_total_ms, 2),
        "node_modules_bin_symlinks": symlink_check,
        "committed_count": len(bres.committed),
        "failed_count": len(bres.failed),
        "batch_verify_runs": bres.verify_runs,
        "batch_commit_ms": round(batch_ms, 2),
        "git_status_after": git_status_after,
        "has_cowtx_trailers": "Cowtx-Tx:" in git_log_tail,
    }

    out_path = Path(__file__).resolve().parent / "OSS_STRESS_RESULTS.json"
    out_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, indent=2))
    return 0 if len(bres.committed) == 4 and bres.verify_runs == 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())
