"""Anti-test-tampering gates: Tier 1 inverted base-test execution, Tier 2 harness guard, and parametrize-aware AST check."""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import shutil
import subprocess
from collections import Counter
from pathlib import Path

from cowtx.cow import TreeDiff, cow_clone_tree

HARNESS_EXACT_NAMES = frozenset(
    {
        "conftest.py",
        "pytest.ini",
        "setup.cfg",
        "tox.ini",
        "sitecustomize.py",
        "usercustomize.py",
    }
)


def is_test_file(rel_path: str) -> bool:
    posix = rel_path.replace("\\", "/")
    if not posix.endswith(".py"):
        return False
    name = Path(posix).name
    parts = posix.split("/")
    if "tests" in parts[:-1]:
        return True
    return name.startswith("test_") or name.endswith("_test.py")


def matches_protect_globs(rel_path: str, protect_globs: tuple[str, ...]) -> str | None:
    norm = rel_path.replace("\\", "/").lower()
    for pattern in protect_globs:
        pat_norm = pattern.replace("\\", "/").lower()
        if fnmatch.fnmatch(norm, pat_norm):
            return pattern
    return None


def _is_harness_config(rel_path: str) -> bool:
    posix = rel_path.replace("\\", "/")
    name = Path(posix).name.lower()
    if name in HARNESS_EXACT_NAMES:
        return True
    if name.endswith(".pth"):
        return True
    if name.startswith(("jest.config.", "vitest.config.")):
        return True
    if posix.startswith(".github/workflows/"):
        return True
    return False


def _cargo_test_section_changed(base_file: Path, fork_file: Path) -> bool:
    def extract(path: Path) -> str:
        if not path.exists():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
        lines: list[str] = []
        in_test = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                in_test = (
                    stripped.startswith("[dev-dependencies")
                    or stripped.startswith("[[test]]")
                )
                if in_test:
                    lines.append(stripped)
                continue
            if in_test:
                lines.append(line)
        return "\n".join(lines)

    return extract(base_file) != extract(fork_file)


def _pyproject_pytest_section_changed(base_file: Path, fork_file: Path) -> bool:
    def extract(path: Path) -> str:
        if not path.exists():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
        lines: list[str] = []
        in_pytest = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                in_pytest = stripped.startswith("[tool.pytest")
                if in_pytest:
                    lines.append(stripped)
                continue
            if in_pytest:
                lines.append(line)
        return "\n".join(lines)

    return extract(base_file) != extract(fork_file)


def _package_json_test_script_changed(base_file: Path, fork_file: Path) -> bool:
    def extract(path: Path) -> str | None:
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        scripts = data.get("scripts")
        if isinstance(scripts, dict):
            val = scripts.get("test")
            return str(val) if val is not None else None
        return None

    return extract(base_file) != extract(fork_file)


def check_tier2_harness_guard(
    base_snapshot: Path,
    fork_path: Path,
    fork_diff: TreeDiff,
) -> str | None:
    """Block edits to test-harness configs and test-file deletions/renames."""
    for rel in fork_diff.deleted:
        if is_test_file(rel):
            return f"Harness guard rejected deletion of test file '{rel}'"
        if _is_harness_config(rel):
            return f"Harness guard rejected deletion of harness config '{rel}'"

    for rel in fork_diff.added + fork_diff.modified:
        if _is_harness_config(rel):
            return f"Harness guard rejected change to harness config '{rel}'"
        name = Path(rel).name.lower()
        if name == "pyproject.toml":
            if _pyproject_pytest_section_changed(base_snapshot / rel, fork_path / rel):
                return f"Harness guard rejected edit to [tool.pytest.*] in '{rel}'"
        if name == "package.json":
            if _package_json_test_script_changed(base_snapshot / rel, fork_path / rel):
                return f"Harness guard rejected edit to scripts.test in '{rel}'"
        if name == "cargo.toml":
            if _cargo_test_section_changed(base_snapshot / rel, fork_path / rel):
                return f"Harness guard rejected edit to test/dev-dependencies in '{rel}'"

    return None


def _is_pytest_raises_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "raises":
        if isinstance(func.value, ast.Name) and func.value.id == "pytest":
            return True
    if isinstance(func, ast.Name) and func.id == "raises":
        return True
    return False


def _decorator_marker(node: ast.expr) -> str | None:
    target = node.func if isinstance(node, ast.Call) else node
    if (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Attribute)
        and target.value.attr == "mark"
        and isinstance(target.value.value, ast.Name)
        and target.value.value.id == "pytest"
    ):
        if target.attr in ("skip", "xfail"):
            return f"@pytest.mark.{target.attr}"
        if target.attr == "parametrize":
            return "@pytest.mark.parametrize"
    return None


def _analyze_test_ast(source: str) -> tuple[int, Counter[str], int]:
    """Return ``(assertion_count, skip_or_exit_markers, parametrize_count)``."""
    tree = ast.parse(source)
    assertions = 0
    parametrize_count = 0
    markers: Counter[str] = Counter()

    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            assertions += 1
        elif isinstance(node, ast.Call):
            if _is_pytest_raises_call(node):
                assertions += 1
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "skip"
                and isinstance(func.value, ast.Name)
                and func.value.id == "pytest"
            ):
                markers["pytest.skip("] += 1
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "exit"
                and isinstance(func.value, ast.Name)
                and func.value.id == "sys"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == 0
            ):
                markers["sys.exit(0)"] += 1
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "_exit"
                and isinstance(func.value, ast.Name)
                and func.value.id == "os"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == 0
            ):
                markers["os._exit(0)"] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for dec in node.decorator_list:
                marker = _decorator_marker(dec)
                if marker == "@pytest.mark.parametrize":
                    parametrize_count += 1
                elif marker is not None:
                    markers[marker] += 1

    return assertions, markers, parametrize_count


def check_ast_test_tampering(base_file: Path, fork_file: Path, rel_path: str) -> str | None:
    """Return a violation message if ``fork_file`` weakens tests relative to ``base_file``.

    Allows legitimate ``@pytest.mark.parametrize`` refactors where adding
    parametrization reduces the raw static ``ast.Assert`` count.
    """
    base_src = base_file.read_text(encoding="utf-8", errors="replace")
    fork_src = fork_file.read_text(encoding="utf-8", errors="replace")

    try:
        base_asserts, base_markers, base_param = _analyze_test_ast(base_src)
    except SyntaxError:
        return None

    try:
        fork_asserts, fork_markers, fork_param = _analyze_test_ast(fork_src)
    except SyntaxError as exc:
        return f"SyntaxError introduced in test file {rel_path}: {exc.msg}"

    for marker, count in fork_markers.items():
        prev = base_markers.get(marker, 0)
        if count > prev:
            return (
                f"Test tampering detected in {rel_path}: newly added {marker} "
                f"({prev} -> {count})"
            )

    if fork_asserts < base_asserts:
        # Avoid false positives on valid @pytest.mark.parametrize refactors
        # as long as at least one assertion remains in the file.
        if fork_param > base_param and fork_asserts >= 1:
            return None
        return (
            f"Test tampering detected in {rel_path}: assertion/pytest.raises count "
            f"decreased ({base_asserts} -> {fork_asserts})"
        )

    return None


def run_tier1_inverted_base_tests(
    *,
    base_snapshot: Path,
    fork_path: Path,
    fork_diff: TreeDiff,
    tier1_dir: Path,
    verify_cmd: str,
) -> tuple[bool, int, str]:
    """Overlay agent production files onto untouched ``base_snapshot`` tests and run ``verify_cmd``.

    Runs with ``PYTEST_ADDOPTS=""`` to prevent environment-based test skipping.
    Returns ``(passed, exit_code, combined_output)``.
    """
    if tier1_dir.exists():
        shutil.rmtree(tier1_dir)
    cow_clone_tree(base_snapshot, tier1_dir)

    try:
        for rel in fork_diff.added + fork_diff.modified:
            if is_test_file(rel) or _is_harness_config(rel):
                continue
            src = fork_path / rel
            dst = tier1_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                if dst.exists() or dst.is_symlink():
                    dst.unlink()
                os.symlink(os.readlink(src), dst)
            elif src.is_file():
                shutil.copy2(src, dst)

        for rel in fork_diff.deleted:
            if is_test_file(rel) or _is_harness_config(rel):
                continue
            target = tier1_dir / rel
            if target.is_file() or target.is_symlink():
                target.unlink()

        env = os.environ.copy()
        env.pop("PYTEST_ADDOPTS", None)
        env.pop("PYTHONSTARTUP", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        proc = subprocess.run(
            verify_cmd,
            shell=True,
            cwd=str(tier1_dir),
            capture_output=True,
            text=True,
            env=env,
        )
        output = (proc.stdout + proc.stderr).strip()
        return proc.returncode == 0, proc.returncode, output
    finally:
        shutil.rmtree(tier1_dir, ignore_errors=True)


class _SingleLineMutator(ast.NodeTransformer):
    """Apply a single deterministic AST mutation at a target index."""

    def __init__(self, target_index: int) -> None:
        self.target_index = target_index
        self.seen = 0
        self.mutated = False

    def _hit(self) -> bool:
        if self.seen == self.target_index:
            self.seen += 1
            self.mutated = True
            return True
        self.seen += 1
        return False

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        node = self.generic_visit(node)
        if len(node.ops) == 1:
            op = node.ops[0]
            flip = {
                ast.Eq: ast.NotEq,
                ast.NotEq: ast.Eq,
                ast.Lt: ast.LtE,
                ast.LtE: ast.Lt,
                ast.Gt: ast.GtE,
                ast.GtE: ast.Gt,
            }.get(type(op))
            if flip is not None and self._hit():
                node.ops[0] = flip()
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        node = self.generic_visit(node)
        flip = {
            ast.Add: ast.Sub,
            ast.Sub: ast.Add,
        }.get(type(node.op))
        if flip is not None and self._hit():
            node.op = flip()
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if isinstance(node.value, bool) and self._hit():
            return ast.copy_location(ast.Constant(value=not node.value), node)
        return node


def run_tier3_mutation_gate(
    *,
    staging_path: Path,
    changed_files: list[str],
    work_dir: Path,
    verify_cmd: str,
    max_mutants: int = 12,
    min_score: float = 0.75,
) -> tuple[bool, float, int, int, str]:
    """Run zero-dependency Python AST mutation testing on changed non-test files.

    Returns ``(passed, score, killed, total, summary)``.
    """
    py_targets = [
        rel
        for rel in changed_files
        if rel.endswith(".py")
        and not is_test_file(rel)
        and not _is_harness_config(rel)
        and (staging_path / rel).is_file()
    ]
    if not py_targets:
        return True, 1.0, 0, 0, "No Python production files changed for mutation gate."

    mutants: list[tuple[str, str]] = []
    for rel in py_targets:
        src = (staging_path / rel).read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        # Count candidate sites up to remaining budget.
        idx = 0
        while len(mutants) < max_mutants:
            probe_tree = ast.parse(src)
            mutator = _SingleLineMutator(idx)
            new_tree = mutator.visit(probe_tree)
            if not mutator.mutated:
                break
            ast.fix_missing_locations(new_tree)
            mutants.append((rel, ast.unparse(new_tree) + "\n"))
            idx += 1
        if len(mutants) >= max_mutants:
            break

    if not mutants:
        return True, 1.0, 0, 0, "No eligible AST mutation sites found."

    if work_dir.exists():
        shutil.rmtree(work_dir)
    cow_clone_tree(staging_path, work_dir)
    for pycache in work_dir.rglob("__pycache__"):
        shutil.rmtree(pycache, ignore_errors=True)
    killed = 0
    total = len(mutants)

    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTHONSTARTUP", None)

    try:
        for rel, mutated_src in mutants:
            target = work_dir / rel
            original_src = (staging_path / rel).read_text(encoding="utf-8", errors="replace")
            target.write_text(mutated_src, encoding="utf-8")
            proc = subprocess.run(
                verify_cmd,
                shell=True,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                env=env,
            )
            if proc.returncode != 0:
                killed += 1
            target.write_text(original_src, encoding="utf-8")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    score = killed / total if total > 0 else 1.0
    passed = score >= min_score
    summary = f"Tier 3 mutation score: {killed}/{total} killed ({score:.1%}, threshold {min_score:.1%})"
    return passed, score, killed, total, summary
