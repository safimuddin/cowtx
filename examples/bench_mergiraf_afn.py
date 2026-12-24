"""Experiment 4A: mergiraf vs git merge-file + cowtx --verify aFN catch.

Evaluates 24 deterministic 3-way merge pairs across Python, TypeScript, and Rust:
  - 16 structural non-conflicting pairs (adjacent imports, sibling methods, dict/struct fields, exports).
  - 8 semantic-conflict / silent aFN pairs where textual/CST merge exits 0 yet --verify catches the break.

Saves structured JSON to ``examples/MERGIRAF_AFN_RESULTS.json``.
"""

from __future__ import annotations

import json
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class MergeCase:
    name: str
    lang: str
    ext: str
    category: str  # "structural" | "semantic_afn"
    base: str
    ours: str
    theirs: str
    verify_py: str | None = None


def _build_cases() -> list[MergeCase]:
    cases: list[MergeCase] = []

    # 16 structural non-conflicting pairs (adjacent lines, imports, methods, fields, exports).
    for i in range(4):
        cases.append(
            MergeCase(
                name=f"py_adjacent_imports_{i}",
                lang="python",
                ext=".py",
                category="structural",
                base=f"import os\nimport sys\n\ndef f{i}():\n    return {i}\n",
                ours=f"import json\nimport os\nimport sys\n\ndef f{i}():\n    return {i}\n",
                theirs=f"import os\nimport pathlib\nimport sys\n\ndef f{i}():\n    return {i}\n",
            )
        )
    for i in range(4):
        cases.append(
            MergeCase(
                name=f"py_sibling_methods_{i}",
                lang="python",
                ext=".py",
                category="structural",
                base=f"class Service{i}:\n    def base(self):\n        return 0\n",
                ours=f"class Service{i}:\n    def base(self):\n        return 0\n\n    def alpha(self):\n        return 1\n",
                theirs=f"class Service{i}:\n    def base(self):\n        return 0\n\n    def beta(self):\n        return 2\n",
            )
        )
    for i in range(4):
        cases.append(
            MergeCase(
                name=f"ts_exports_{i}",
                lang="typescript",
                ext=".ts",
                category="structural",
                base=f"export const base{i} = 0;\n",
                ours=f"export const base{i} = 0;\nexport const a{i} = 1;\n",
                theirs=f"export const base{i} = 0;\nexport const b{i} = 2;\n",
            )
        )
    for i in range(4):
        cases.append(
            MergeCase(
                name=f"rs_struct_fields_{i}",
                lang="rust",
                ext=".rs",
                category="structural",
                base=f"pub struct Cfg{i} {{\n    pub host: String,\n}}\n",
                ours=f"pub struct Cfg{i} {{\n    pub host: String,\n    pub port: u16,\n}}\n",
                theirs=f"pub struct Cfg{i} {{\n    pub host: String,\n    pub tls: bool,\n}}\n",
            )
        )

    # 8 semantic-conflict / silent aFN pairs (merge cleanly, caught by Python --verify).
    for i in range(8):
        cases.append(
            MergeCase(
                name=f"py_sig_drift_afn_{i}",
                lang="python",
                ext=".py",
                category="semantic_afn",
                base=(
                    f"def calc_{i}(x: int) -> int:\n"
                    f"    return x + {i}\n\n"
                    f"def main_call() -> int:\n"
                    f"    return calc_{i}(10)\n"
                ),
                ours=(
                    f"def calc_{i}(x: int, factor: int) -> int:\n"
                    f"    return (x + {i}) * factor\n\n"
                    f"def main_call() -> int:\n"
                    f"    return calc_{i}(10, 2)\n"
                ),
                theirs=(
                    f"def calc_{i}(x: int) -> int:\n"
                    f"    return x + {i}\n\n"
                    f"def main_call() -> int:\n"
                    f"    return calc_{i}(10)\n\n"
                    f"def caller_{i}() -> int:\n"
                    f"    return calc_{i}(20)\n"
                ),
                verify_py=f"import mod; assert isinstance(mod.caller_{i}(), int)",
            )
        )

    return cases


def _run_driver(
    driver: str,
    base: Path,
    ours: Path,
    theirs: Path,
    out: Path,
) -> tuple[bool, float, str]:
    t0 = time.perf_counter()
    if driver == "mergiraf":
        proc = subprocess.run(
            ["mergiraf", "merge", str(base), str(ours), str(theirs), "-o", str(out)],
            capture_output=True,
            text=True,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        merged = out.read_text(encoding="utf-8", errors="replace") if out.exists() else ""
        return proc.returncode == 0, elapsed_ms, merged

    proc = subprocess.run(
        ["git", "merge-file", "-p", str(ours), str(base), str(theirs)],
        capture_output=True,
        text=True,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode == 0:
        out.write_text(proc.stdout, encoding="utf-8")
    return proc.returncode == 0, elapsed_ms, proc.stdout


def main() -> int:
    if shutil.which("mergiraf") is None:
        print(
            "mergiraf is not installed on PATH. Install it with:\n"
            "  brew install mergiraf\n"
            "Then re-run: uv run python examples/bench_mergiraf_afn.py"
        )
        return 1

    cases = _build_cases()
    git_latencies: list[float] = []
    mg_latencies: list[float] = []
    git_fp_conflicts = 0
    mg_fp_conflicts = 0
    mg_silent_afns = 0
    cowtx_escaped_afns = 0

    with tempfile.TemporaryDirectory(prefix="cowtx-mergiraf-") as tmp_str:
        tmp = Path(tmp_str)
        for case in cases:
            cdir = tmp / case.name
            cdir.mkdir()
            base_f = cdir / f"base{case.ext}"
            ours_f = cdir / f"ours{case.ext}"
            theirs_f = cdir / f"theirs{case.ext}"
            out_git = cdir / f"out_git{case.ext}"
            out_mg = cdir / f"out_mg{case.ext}"
            base_f.write_text(case.base, encoding="utf-8")
            ours_f.write_text(case.ours, encoding="utf-8")
            theirs_f.write_text(case.theirs, encoding="utf-8")

            git_ok, git_ms, _ = _run_driver("git", base_f, ours_f, theirs_f, out_git)
            mg_ok, mg_ms, mg_text = _run_driver("mergiraf", base_f, ours_f, theirs_f, out_mg)
            git_latencies.append(git_ms)
            mg_latencies.append(mg_ms)

            if case.category == "structural":
                if not git_ok:
                    git_fp_conflicts += 1
                if not mg_ok:
                    mg_fp_conflicts += 1
            elif case.category == "semantic_afn" and mg_ok and case.verify_py:
                mg_silent_afns += 1
                mod_file = cdir / "mod.py"
                mod_file.write_text(mg_text, encoding="utf-8")
                vproc = subprocess.run(
                    [sys.executable, "-c", case.verify_py],
                    cwd=str(cdir),
                    capture_output=True,
                    text=True,
                )
                if vproc.returncode == 0:
                    cowtx_escaped_afns += 1

    def _p95(vals: list[float]) -> float:
        s = sorted(vals)
        idx = max(0, int(round(0.95 * (len(s) - 1))))
        return round(s[idx], 2)

    results = {
        "total_cases": len(cases),
        "git_merge_file_fp_conflicts": git_fp_conflicts,
        "mergiraf_fp_conflicts": mg_fp_conflicts,
        "mergiraf_silent_afns_before_verify": mg_silent_afns,
        "cowtx_escaped_afns_after_verify": cowtx_escaped_afns,
        "git_merge_file_median_ms": round(statistics.median(git_latencies), 2),
        "git_merge_file_p95_ms": _p95(git_latencies),
        "mergiraf_median_ms": round(statistics.median(mg_latencies), 2),
        "mergiraf_p95_ms": _p95(mg_latencies),
    }

    out_path = Path(__file__).resolve().parent / "MERGIRAF_AFN_RESULTS.json"
    out_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, indent=2))
    assert cowtx_escaped_afns == 0, f"Unexpected escaped aFNs: {cowtx_escaped_afns}"
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
