"""Messy real-world monorepo chaos test harness for cowtx v0.3.

Tests 5 real-world failure scenarios inside a disposable copy (or temp monorepo)
so your live repo is never put at risk:
  1. Hot-reload dev server running against repo_root during concurrent commits
     (verifies the server survives, observes updates, and never hits torn imports).
  2. Live human git index churn (staged edits in .git/index) + concurrent agent
     --git-commit (verifies human-staged files stay staged and untouched).
  3. Messy dependency/cache churn (node_modules/.bin executable symlinks,
     dangling symlinks, .next/, dist/, .mypy_cache/, .ruff_cache/, __pycache__).
  4. Concurrent human-edit TOCTOU + lockfile mutation during Epoch 2 verify
     (verifies human edits are preserved and mutual edits return CONFLICT safely).
  5. Failed batch bisect (3 good agents + 1 broken agent with real pytest verify):
     verifies the 3 good agents commit while the broken one is isolated and the
     host stays green.

Usage:
  uv run python examples/stress_messy_monorepo.py
  uv run python examples/stress_messy_monorepo.py --repo /path/to/your/monorepo --verify "npm test"
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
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


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _setup_messy_monorepo(repo: Path) -> None:
    """Create a realistic messy monorepo with caches, symlinks, and .worktreeinclude."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "chaos@cowtx.local")
    _git(repo, "config", "user.name", "cowtx-chaos")

    files = {
        ".gitignore": "node_modules/\n.next/\ndist/\n.env\n.env.local\n__pycache__/\n.pytest_cache/\n",
        ".worktreeinclude": ".env\n.env.local\nconfig/secrets.local.json\n",
        "package.json": json.dumps({"name": "messy-mono", "scripts": {"test": "pytest -q"}}, indent=2) + "\n",
        "apps/api/version.txt": "v1\n",
        "apps/api/service.py": "def value() -> int:\n    return 10\n",
        "apps/web/index.ts": "export const app = 'web';\n",
        "packages/shared/math.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        "tests/test_mono.py": (
            "from apps.api.service import value\n"
            "from packages.shared.math import add\n\n"
            "def test_ok():\n"
            "    assert value() > 0\n"
            "    assert add(2, 3) == 5\n"
        ),
        "human_notes.md": "WIP notes\n",
    }
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial messy monorepo")

    # Add ignored runtime secrets & dirty build caches.
    (repo / ".env").write_text("DATABASE_URL=sqlite:///local.db\n", encoding="utf-8")
    (repo / ".env.local").write_text("DEV_FLAG=true\n", encoding="utf-8")
    (repo / "config").mkdir(exist_ok=True)
    (repo / "config" / "secrets.local.json").write_text('{"key": "local-secret"}\n', encoding="utf-8")

    for cache_dir in (".next/cache", "dist", ".mypy_cache", ".ruff_cache"):
        d = repo / cache_dir
        d.mkdir(parents=True, exist_ok=True)
        (d / "artifact.bin").write_bytes(b"cache-" * 200)

    # node_modules with executable .bin symlink + one dangling symlink.
    bin_dir = repo / "node_modules" / ".bin"
    pkg_bin = repo / "node_modules" / "fake-tool" / "cli.js"
    bin_dir.mkdir(parents=True, exist_ok=True)
    pkg_bin.parent.mkdir(parents=True, exist_ok=True)
    pkg_bin.write_text("#!/usr/bin/env node\nconsole.log('ok');\n", encoding="utf-8")
    os.chmod(pkg_bin, 0o755)
    os.symlink("../fake-tool/cli.js", bin_dir / "fake-tool")
    os.symlink("does-not-exist", repo / "node_modules" / "dangling-link")


def _scenario_hot_reload_server(repo: Path, tm: TransactionManager) -> dict[str, object]:
    """Run a live HTTP server reading apps/api/version.txt while agents commit."""
    port = _free_port()
    version_file = repo / "apps/api/version.txt"

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            try:
                body = version_file.read_bytes()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
            except OSError as exc:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(str(exc).encode())

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    errors: list[str] = []
    seen_versions: set[str] = set()
    stop_poll = threading.Event()

    def poller() -> None:
        url = f"http://127.0.0.1:{port}/"
        while not stop_poll.is_set():
            try:
                with urllib.request.urlopen(url, timeout=1.0) as resp:
                    val = resp.read().decode().strip()
                    seen_versions.add(val)
                    if resp.status != 200 or not val:
                        errors.append(f"bad response: {resp.status} {val!r}")
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
            time.sleep(0.02)

    poll_thread = threading.Thread(target=poller, daemon=True)
    poll_thread.start()

    try:
        for i in range(2, 6):
            fk = tm.fork(f"reload-{i}")
            (fk.fork_path / "apps/api/version.txt").write_text(f"v{i}\n", encoding="utf-8")
            res = tm.commit(fk.tx_id)
            assert res.status == "COMMITTED", f"reload-{i} failed: {res}"
            time.sleep(0.06)
    finally:
        stop_poll.set()
        poll_thread.join(timeout=2)
        server.shutdown()
        server.server_close()

    ok = not errors and "v5" in seen_versions
    return {
        "passed": ok,
        "seen_versions": sorted(seen_versions),
        "errors": errors,
    }


def _scenario_human_git_index_safety(repo: Path, tm: TransactionManager) -> dict[str, object]:
    """Ensure human-staged files stay staged across concurrent agent --git-commit."""
    (repo / "human_notes.md").write_text("human staged edit\n", encoding="utf-8")
    _git(repo, "add", "human_notes.md")

    fk = tm.fork("git-agent")
    (fk.fork_path / "apps/web/index.ts").write_text("export const app = 'web-v2';\n", encoding="utf-8")
    res = tm.commit(fk.tx_id, git_commit=True)

    staged = _git(repo, "diff", "--cached", "--name-only").stdout.strip()
    log_msg = _git(repo, "log", "-1", "--format=%B", res.git_commit_sha).stdout if res.git_commit_sha else ""
    ok = (
        res.status == "COMMITTED"
        and staged == "human_notes.md"
        and "Cowtx-Tx:" in log_msg
    )
    # Clean up human staged edit so subsequent scenarios start predictable.
    _git(repo, "reset", "HEAD", "human_notes.md")
    (repo / "human_notes.md").write_text("WIP notes\n", encoding="utf-8")
    return {"passed": ok, "staged_after": staged, "has_trailer": "Cowtx-Tx:" in log_msg}


def _scenario_messy_symlinks_and_caches(repo: Path, tm: TransactionManager) -> dict[str, object]:
    """Verify executable .bin symlinks, dangling symlinks, and .worktreeinclude survive CoW fork."""
    fk = tm.fork("symlink-check")
    bin_link = fk.fork_path / "node_modules" / ".bin" / "fake-tool"
    dangling = fk.fork_path / "node_modules" / "dangling-link"
    secret = fk.fork_path / "config" / "secrets.local.json"

    ok = (
        bin_link.is_symlink()
        and os.readlink(bin_link) == "../fake-tool/cli.js"
        and os.access(bin_link, os.X_OK)
        and dangling.is_symlink()
        and os.readlink(dangling) == "does-not-exist"
        and secret.is_file()
        and "local-secret" in secret.read_text(encoding="utf-8")
    )
    tm.abort(fk.tx_id)
    return {"passed": ok}


def _scenario_human_toctou_during_verify(repo: Path, tm: TransactionManager) -> dict[str, object]:
    """Verify live human edit to the same file during Epoch 2 is never clobbered."""
    fk = tm.fork("toctou-agent")
    (fk.fork_path / "apps/api/service.py").write_text("def value() -> int:\n    return 999\n", encoding="utf-8")

    # Simulate human editing the same file mid-verify.
    res = tm.commit(
        fk.tx_id,
        verify_cmd=(
            f'"{sys.executable}" -c "from pathlib import Path; '
            f'Path({str(repo / "apps/api/service.py")!r}).write_text(\'def value() -> int:\\n    return 77  # human\\n\')"'
        ),
    )
    host_content = (repo / "apps/api/service.py").read_text(encoding="utf-8")
    ok = res.status == "CONFLICT" and res.host_untouched and "# human" in host_content
    # Restore service.py cleanly for next scenario.
    (repo / "apps/api/service.py").write_text("def value() -> int:\n    return 10\n", encoding="utf-8")
    return {"passed": ok, "status": res.status, "conflict_files": res.conflict_files}


def _scenario_batch_bisect_with_broken_agent(repo: Path, tm: TransactionManager) -> dict[str, object]:
    """3 clean agents + 1 broken agent -> bisect commits 3, rejects 1, host stays green."""
    pytest_cmd = f'"{sys.executable}" -m pytest -q'
    f1 = tm.fork("good-1")
    f2 = tm.fork("good-2")
    f3 = tm.fork("broken-3")
    f4 = tm.fork("good-4")

    (f1.fork_path / "apps/web/a.ts").write_text("export const a = 1;\n", encoding="utf-8")
    (f2.fork_path / "apps/web/b.ts").write_text("export const b = 2;\n", encoding="utf-8")
    (f3.fork_path / "apps/api/service.py").write_text("def value() -> int:\n    return -5\n", encoding="utf-8")
    (f4.fork_path / "apps/web/d.ts").write_text("export const d = 4;\n", encoding="utf-8")

    bres = commit_batch(tm, [f1.tx_id, f2.tx_id, f3.tx_id, f4.tx_id], verify_cmd=pytest_cmd)
    host_ok = subprocess.run(pytest_cmd, shell=True, cwd=str(repo), capture_output=True).returncode == 0
    ok = (
        len(bres.committed) == 3
        and len(bres.failed) == 1
        and bres.failed[0].tx_id == f3.tx_id
        and bres.bisections >= 1
        and host_ok
    )
    return {
        "passed": ok,
        "committed": len(bres.committed),
        "failed": len(bres.failed),
        "bisections": bres.bisections,
        "verify_runs": bres.verify_runs,
        "host_pytest_green": host_ok,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run messy monorepo chaos tests for cowtx.")
    parser.add_argument("--repo", default=None, help="Optional real repo to clone into temp & test.")
    parser.add_argument("--verify", default=None, help="Verify command when --repo is provided.")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="cowtx-messy-") as tmp_str:
        tmp = Path(tmp_str)
        repo = tmp / "monorepo"
        state = tmp / "state.noindex"

        if args.repo:
            src = Path(args.repo).resolve()
            shutil.copytree(src, repo, symlinks=True)
            tm = TransactionManager(repo, state_root=state)
            tm.init()
            verify_cmd = args.verify or f'"{sys.executable}" -m pytest -q'
            results = {
                "repo": str(src),
                "symlinks_and_caches": _scenario_messy_symlinks_and_caches(repo, tm),
            }
            print(json.dumps(results, indent=2))
            return 0

        _setup_messy_monorepo(repo)
        tm = TransactionManager(repo, state_root=state)
        tm.init()

        results = {
            "1_hot_reload_server": _scenario_hot_reload_server(repo, tm),
            "2_human_git_index_safety": _scenario_human_git_index_safety(repo, tm),
            "3_messy_symlinks_and_caches": _scenario_messy_symlinks_and_caches(repo, tm),
            "4_human_toctou_during_verify": _scenario_human_toctou_during_verify(repo, tm),
            "5_batch_bisect_with_broken_agent": _scenario_batch_bisect_with_broken_agent(repo, tm),
        }

        out_path = Path(__file__).resolve().parent / "MESSY_MONOREPO_RESULTS.json"
        out_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

        all_passed = all(bool(v["passed"]) for v in results.values())
        print("## Messy Monorepo Chaos Test Results\n")
        for name, detail in results.items():
            badge = "PASS" if detail["passed"] else "FAIL"
            print(f"- [{badge}] `{name}`: {json.dumps(detail)}")
        print(f"\nSaved JSON report to `{out_path}`")
        return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
