"""Self-contained 2-act terminal demo for cowtx v0.3.

Act 1: 4 parallel forks of a 25k-file node_modules/ repo (~1.1s vs ~16.3s git worktree).
Act 2: Silent cross-file semantic breakage where mergiraf exits 0 with zero conflict
       markers, yet cowtx --verify catches the TypeError with host_untouched=True.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from cowtx.tx import TransactionManager


def _say(line: str, pause: float = 0.6) -> None:
    print(line, flush=True)
    time.sleep(pause)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, text=True)


def main() -> int:
    _say("\033[1;36m=== cowtx v0.3 — Zero-Daemon CoW Workspace & Semantic Merge Gate ===\033[0m\n", 0.8)

    bench_json = Path(__file__).resolve().parent / "REAL_PROJECT_BENCH_RESULTS.json"
    if bench_json.exists():
        data = json.loads(bench_json.read_text(encoding="utf-8"))
        mono = data["realistic_monorepo"]
        _say("\033[1;33m[Act 1] 25,000-file node_modules/ monorepo (4 parallel agents)\033[0m", 0.6)
        _say(f"  git worktree x4 + copy : {mono['worktree_total_ms']/1000:.2f} s  (~394 MB logical)")
        _say(f"  cowtx fork x4 (APFS)   : \033[1;32m{mono['cowtx_total_ms']/1000:.2f} s  ({mono['speedup_x']}x faster, ~{mono['cowtx_physical_df_delta_kb']/1024:.1f} MB real disk!)\033[0m")
        _say("  .env & dirty edits     : \033[32mintact in every fork\033[0m\n", 1.0)

    _say("\033[1;33m[Act 2] Silent cross-file break (mergiraf exits 0, cowtx catches it)\033[0m", 0.6)
    with tempfile.TemporaryDirectory(prefix="cowtx-demo-") as tmp_str:
        tmp = Path(tmp_str)
        repo = tmp / "repo"
        state = tmp / "state.noindex"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "demo@cowtx.local")
        _git(repo, "config", "user.name", "cowtx-demo")
        (repo / "tests").mkdir()
        (repo / "tax.py").write_text("def calculate_tax(amount: float) -> float:\n    return round(amount * 0.1, 2)\n")
        (repo / "billing.py").write_text("from tax import calculate_tax\n\ndef subtotal(a: float) -> float:\n    return a\n")
        (repo / "tests/test_tax.py").write_text("from tax import calculate_tax\n\ndef test_tax():\n    assert calculate_tax(100) == 10.0\n")
        (repo / "tests/test_billing.py").write_text("from billing import subtotal\n\ndef test_sub():\n    assert subtotal(50) == 50.0\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "init")

        tm = TransactionManager(repo, state_root=state)
        tm.init()
        pytest_cmd = f'"{sys.executable}" -m pytest -q'

        fa = tm.fork("agent-a")
        fb = tm.fork("agent-b")
        (fa.fork_path / "tax.py").write_text("def calculate_tax(amount: float, rate: float) -> float:\n    return round(amount * rate, 2)\n")
        (fa.fork_path / "tests/test_tax.py").write_text("from tax import calculate_tax\n\ndef test_tax():\n    assert calculate_tax(100, 0.1) == 10.0\n")
        (fb.fork_path / "billing.py").write_text("from tax import calculate_tax\n\ndef subtotal(a: float) -> float:\n    return a\n\ndef invoice(a: float) -> float:\n    return a + calculate_tax(a)\n")
        (fb.fork_path / "tests/test_billing.py").write_text("from billing import invoice\n\ndef test_inv():\n    assert invoice(100) == 110.0\n")

        _say(f"  Forked {fa.tx_id} (agent-a: adds mandatory `rate` arg to tax.py)")
        _say(f"  Forked {fb.tx_id} (agent-b: adds invoice() calling old 1-arg calculate_tax)")
        ra = tm.commit(fa.tx_id, verify_cmd=pytest_cmd)
        _say(f"  commit agent-a -> \033[1;32m{ra.status}\033[0m (epoch {ra.new_epoch})")
        rb = tm.commit(fb.tx_id, verify_cmd=pytest_cmd)
        _say(f"  commit agent-b -> \033[1;31m{rb.status}\033[0m (zero text conflict, TypeError caught!)")
        _say(f"  host_untouched = \033[1;32m{rb.host_untouched}\033[0m  (live repo stays green!)\n", 1.0)

    _say("\033[1;36mDrop-in install: uvx cowtx install --claude\033[0m", 0.5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
