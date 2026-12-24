"""MVCC transaction engine v0.2: 3-epoch optimistic protocol, TOCTOU guard, and git plumbing."""

from __future__ import annotations

import fcntl
import hashlib
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Literal

from cowtx.cow import (
    TreeDiff,
    assert_within,
    atomic_swap_dirs,
    cow_clone_tree,
    diff_trees,
    fast_git_dirty_signature,
    files_equal_fast,
    load_include_patterns,
    validate_identifier,
    validate_rel_path,
)
from cowtx.gate import (
    check_ast_test_tampering,
    check_tier2_harness_guard,
    is_test_file,
    matches_protect_globs,
    run_tier1_inverted_base_tests,
    run_tier3_mutation_gate,
)
from cowtx.ledger import Ledger, TxRecord, TxStatus

MergeDriver = Literal["auto", "mergiraf", "diff3"]

TX_IGNORE_DIRS: frozenset[str] = frozenset(
    {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)


@dataclass(frozen=True)
class ForkReceipt:
    """Metadata returned when a transaction fork is created."""

    tx_id: str
    fork_path: Path
    base_epoch: int
    backend: str
    clone_ms: float

    def to_dict(self) -> dict[str, object]:
        return {
            "tx_id": self.tx_id,
            "fork_path": str(self.fork_path),
            "base_epoch": self.base_epoch,
            "backend": self.backend,
            "clone_ms": self.clone_ms,
        }


@dataclass(frozen=True)
class CommitResult:
    """Result returned by :meth:`TransactionManager.commit`."""

    tx_id: str
    status: TxStatus
    new_epoch: int | None = None
    merged_files: list[str] = field(default_factory=list)
    conflict_files: list[str] = field(default_factory=list)
    verify_exit_code: int | None = None
    verify_output: str = ""
    policy_reason: str = ""
    host_untouched: bool = True
    git_commit_sha: str | None = None
    retries: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "tx_id": self.tx_id,
            "status": self.status,
            "new_epoch": self.new_epoch,
            "merged_files": self.merged_files,
            "conflict_files": self.conflict_files,
            "verify_exit_code": self.verify_exit_code,
            "verify_output": self.verify_output,
            "policy_reason": self.policy_reason,
            "host_untouched": self.host_untouched,
            "git_commit_sha": self.git_commit_sha,
            "retries": self.retries,
        }


def _nearest_existing_parent(path: Path) -> Path:
    cur = path
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            return cur
        cur = parent
    return cur


def resolve_state_root(repo_root: Path, state_root: Path | None = None) -> Path:
    """Resolve a same-volume state directory outside ``repo_root``.

    On macOS, appends ``.noindex`` to the cache directory name so Spotlight
    (``mds``) skips indexing ephemeral CoW forks automatically.
    """
    resolved_repo = Path(repo_root).resolve()
    if state_root is not None:
        resolved_state = Path(state_root).resolve()
        if resolved_state == resolved_repo or resolved_state.is_relative_to(resolved_repo):
            raise ValueError(
                f"state_root ({resolved_state}) must not be nested inside repo_root ({resolved_repo})"
            )
        return resolved_state

    digest = hashlib.sha256(os.fsencode(resolved_repo)).hexdigest()
    sha16 = digest[:16]
    sha8 = digest[:8]

    cache_dir_name = "cowtx.noindex" if sys.platform == "darwin" else "cowtx"
    cache_candidate = Path.home() / ".cache" / cache_dir_name / sha16
    cache_parent = _nearest_existing_parent(cache_candidate)

    try:
        same_vol = os.stat(resolved_repo).st_dev == os.stat(cache_parent).st_dev
    except OSError:
        same_vol = False

    if same_vol:
        return cache_candidate
    suffix = ".noindex" if sys.platform == "darwin" else ""
    return resolved_repo.parent / f".cowtx-state-{resolved_repo.name}-{sha8}{suffix}"


def _exclude_from_time_machine(state_root: Path) -> None:
    """Best-effort macOS Time Machine sticky exclusion for ``state_root``.

    Writes the ``com.apple.metadata:com_apple_backup_excludeItem`` xattr
    directly via ``xattr`` (or ``tmutil`` with a short timeout) so ``init()``
    never blocks on ``backupd`` IPC.
    """
    if sys.platform != "darwin":
        return
    if shutil.which("xattr") is not None:
        subprocess.run(
            [
                "xattr",
                "-w",
                "com.apple.metadata:com_apple_backup_excludeItem",
                "com.apple.backupd",
                "--",
                str(state_root),
            ],
            capture_output=True,
            text=False,
            timeout=2,
        )
        return
    if shutil.which("tmutil") is not None:
        try:
            subprocess.run(
                ["tmutil", "addexclusion", str(state_root)],
                capture_output=True,
                text=False,
                timeout=2,
            )
        except subprocess.TimeoutExpired:
            pass


def _git_head_sha(repo_root: Path) -> str | None:
    if not (repo_root / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _git_current_branch(repo_root: Path) -> str | None:
    proc = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _check_no_escaping_parents(root: Path, rel: str) -> None:
    """Reject if any intermediate parent directory inside ``root`` is an escaping symlink."""
    norm = validate_rel_path(rel)
    resolved_root = Path(os.path.realpath(root))
    cur = root
    for part in norm.split("/")[:-1]:
        cur = cur / part
        if cur.is_symlink():
            target = Path(os.path.realpath(cur))
            if not (target == resolved_root or target.is_relative_to(resolved_root)):
                raise ValueError(
                    f"Intermediate directory symlink escapes root: {cur} -> {target}"
                )


def _symlink_escapes_root(link_path: Path, root: Path) -> bool:
    """Return True if symlink ``link_path`` resolves outside ``root``."""
    resolved_root = Path(os.path.realpath(root))
    raw_target = os.readlink(link_path)
    candidate = Path(raw_target) if os.path.isabs(raw_target) else (link_path.parent / raw_target)
    resolved_target = Path(os.path.realpath(candidate))
    return not (resolved_target == resolved_root or resolved_target.is_relative_to(resolved_root))


def _copy_entry(src: Path, dst: Path) -> None:
    """Copy a regular file or symlink from ``src`` to ``dst`` atomically."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        target = os.readlink(src)
        fd, tmp_name = tempfile.mkstemp(prefix=".cowtx-", dir=str(dst.parent))
        os.close(fd)
        os.unlink(tmp_name)
        os.symlink(target, tmp_name)
        os.replace(tmp_name, dst)
        return

    fd, tmp_name = tempfile.mkstemp(prefix=".cowtx-", dir=str(dst.parent))
    try:
        with open(src, "rb") as sfp, os.fdopen(fd, "wb") as dfp:
            shutil.copyfileobj(sfp, dfp)
        shutil.copystat(src, tmp_name, follow_symlinks=False)
        os.replace(tmp_name, dst)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _remove_entry(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()


def _run_three_way_merge(
    *,
    base_file: Path,
    host_file: Path,
    fork_file: Path,
    staged_file: Path,
    merge_driver: MergeDriver,
) -> bool:
    """Merge ``host_file`` and ``fork_file`` against ``base_file`` into ``staged_file``.

    Returns ``True`` on clean merge, ``False`` on conflict.
    Invokes ``mergiraf`` only for mutually edited files when available.
    """
    if not base_file.exists():
        return False

    staged_file.parent.mkdir(parents=True, exist_ok=True)
    use_mergiraf = merge_driver in ("auto", "mergiraf") and shutil.which("mergiraf") is not None

    if use_mergiraf:
        proc = subprocess.run(
            [
                "mergiraf",
                "merge",
                "-o",
                str(staged_file),
                "--",
                str(base_file),
                str(host_file),
                str(fork_file),
            ],
            capture_output=True,
            text=False,
        )
        return proc.returncode == 0

    # Absolute paths guarantee filenames starting with '-' cannot be parsed as flags.
    proc = subprocess.run(
        [
            "git",
            "merge-file",
            "-p",
            str(host_file.resolve()),
            str(base_file.resolve()),
            str(fork_file.resolve()),
        ],
        capture_output=True,
        text=False,
    )
    if proc.returncode == 0:
        staged_file.write_bytes(proc.stdout)
        return True
    return False


def _index_safe_git_commit(
    *,
    repo_root: Path,
    staging_path: Path,
    changed_files: list[str],
    tx_id: str,
    agent_id: str,
    verify_label: str,
) -> str | None:
    """Create a Git commit using plumbing + isolated ``GIT_INDEX_FILE`` + CAS ref update.

    Never touches the developer's active staging index in ``repo_root``.
    """
    head_sha = _git_head_sha(repo_root)
    branch = _git_current_branch(repo_root)
    if not head_sha or not branch:
        return None

    with tempfile.NamedTemporaryFile(prefix="cowtx-idx-", delete=False) as idx_fp:
        tmp_index = Path(idx_fp.name)
    try:
        tmp_index.unlink()
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = str(tmp_index)

        # Load current HEAD tree into temporary index.
        subprocess.run(
            ["git", "read-tree", head_sha],
            cwd=str(repo_root),
            check=True,
            capture_output=True,
            env=env,
        )

        # Add/remove only changed files from staging_path.
        for rel in changed_files:
            staged = staging_path / rel
            if staged.exists() or staged.is_symlink():
                hash_proc = subprocess.run(
                    ["git", "hash-object", "-w", str(staged)],
                    cwd=str(repo_root),
                    check=True,
                    capture_output=True,
                    text=True,
                    env=env,
                )
                oid = hash_proc.stdout.strip()
                mode = "120000" if staged.is_symlink() else "100644"
                subprocess.run(
                    ["git", "update-index", "--add", "--cacheinfo", mode, oid, rel],
                    cwd=str(repo_root),
                    check=True,
                    capture_output=True,
                    env=env,
                )
            else:
                subprocess.run(
                    ["git", "update-index", "--remove", "--", rel],
                    cwd=str(repo_root),
                    check=True,
                    capture_output=True,
                    env=env,
                )

        tree_sha = subprocess.run(
            ["git", "write-tree"],
            cwd=str(repo_root),
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()

        msg_base = f"cowtx: commit {tx_id} ({agent_id})"
        msg = subprocess.run(
            [
                "git",
                "interpret-trailers",
                "--trailer",
                f"Cowtx-Tx: {tx_id}",
                "--trailer",
                f"Cowtx-Agent: {agent_id}",
                "--trailer",
                f"Cowtx-Verify: {verify_label}",
            ],
            input=msg_base + "\n",
            cwd=str(repo_root),
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout

        commit_sha = subprocess.run(
            ["git", "commit-tree", tree_sha, "-p", head_sha, "-m", msg],
            cwd=str(repo_root),
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()

        # CAS update ensures HEAD never advances silently if the human committed concurrently.
        upd = subprocess.run(
            ["git", "update-ref", f"refs/heads/{branch}", commit_sha, head_sha],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            env=env,
        )
        if upd.returncode != 0:
            return None

        # Sync ONLY the committed paths into the real index so HEAD vs index
        # doesn't show spurious staged reversions, leaving human-staged files untouched.
        for rel in changed_files:
            staged = staging_path / rel
            if staged.exists() or staged.is_symlink():
                ls_proc = subprocess.run(
                    ["git", "ls-tree", commit_sha, "--", rel],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                )
                line = ls_proc.stdout.strip()
                if line:
                    meta, path_part = line.split("\t", 1)
                    mode, _kind, oid = meta.split()
                    subprocess.run(
                        ["git", "update-index", "--add", "--cacheinfo", mode, oid, path_part],
                        cwd=str(repo_root),
                        capture_output=True,
                    )
            else:
                subprocess.run(
                    ["git", "update-index", "--remove", "--", rel],
                    cwd=str(repo_root),
                    capture_output=True,
                )

        return commit_sha
    finally:
        if tmp_index.exists():
            tmp_index.unlink()


class TransactionManager:
    """Zero-daemon 3-epoch optimistic MVCC workspace transaction manager."""

    def __init__(self, repo_root: Path, state_root: Path | None = None) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.state_root = resolve_state_root(self.repo_root, state_root)
        self.db_path = self.state_root / "ledger.db"
        self.lock_path = self.state_root / "commit.lock"
        self.snapshots_dir = self.state_root / "snapshots"
        self.forks_dir = self.state_root / "forks"
        self.staging_dir = self.state_root / "staging"
        self.backup_dir = self.state_root / "backup"
        self.conflicts_dir = self.state_root / "conflicts"
        self.ledger = Ledger(self.db_path)

    @contextmanager
    def _commit_lock(self) -> Iterator[None]:
        self.state_root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_root, 0o700)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(self.lock_path), flags, 0o600)
        os.chmod(self.lock_path, 0o600)
        with os.fdopen(fd, "a+") as lock_fp:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)

    def _epoch_path(self, epoch: int) -> Path:
        return self.snapshots_dir / f"epoch_{epoch}"

    def _snapshot_and_record(self, epoch: int, dst: Path, conn=None) -> None:
        snap_mtime_ns = time.time_ns()
        dirty_sig = fast_git_dirty_signature(
            self.repo_root, include_allowlist=load_include_patterns(self.repo_root)
        )
        git_head = _git_head_sha(self.repo_root)
        if not dst.exists():
            cow_clone_tree(self.repo_root, dst)
        self.ledger.record_snapshot_meta(
            epoch=epoch,
            snapshot_mtime_ns=snap_mtime_ns,
            dirty_sig=dirty_sig,
            git_head=git_head,
            conn=conn,
        )

    def init(self) -> Path:
        """Initialize state root, Time Machine exclusion, SQLite WAL ledger, and ``epoch_0``."""
        with self._commit_lock():
            for d in (
                self.state_root,
                self.snapshots_dir,
                self.forks_dir,
                self.staging_dir,
                self.backup_dir,
                self.conflicts_dir,
            ):
                d.mkdir(parents=True, exist_ok=True)
                os.chmod(d, 0o700)
            _exclude_from_time_machine(self.state_root)
            self.ledger.init_schema(self.repo_root, self.state_root)
            epoch_0 = self._epoch_path(0)
            if not epoch_0.exists():
                self._snapshot_and_record(0, epoch_0)
        return self.state_root

    def _ensure_initialized(self) -> None:
        if not self.db_path.exists():
            self.init()

    def _host_is_dirty_since_epoch(self, epoch: int, base_snapshot: Path) -> bool:
        """Fast dirty check using ``git status --porcelain=v2`` signature before falling back to ``diff_trees``."""
        meta = self.ledger.get_snapshot_meta(epoch)
        if meta is not None and meta.dirty_sig is not None:
            cur_sig = fast_git_dirty_signature(
                self.repo_root, include_allowlist=load_include_patterns(self.repo_root)
            )
            if cur_sig is not None:
                return cur_sig != meta.dirty_sig
        snap_mtime_ns = meta.snapshot_mtime_ns if meta is not None else None
        return not diff_trees(
            base_snapshot,
            self.repo_root,
            ignore_dirs=TX_IGNORE_DIRS,
            snapshot_mtime_ns=snap_mtime_ns,
        ).is_empty()

    def fork(self, agent_id: str = "agent") -> ForkReceipt:
        """Create an isolated CoW fork from the current workspace state."""
        validate_identifier(agent_id, "agent_id")
        self._ensure_initialized()
        with self._commit_lock():
            current_epoch = self.ledger.get_current_epoch()
            base_snapshot = self._epoch_path(current_epoch)

            if not base_snapshot.exists():
                self._snapshot_and_record(current_epoch, base_snapshot)
            elif self._host_is_dirty_since_epoch(current_epoch, base_snapshot):
                current_epoch += 1
                base_snapshot = self._epoch_path(current_epoch)
                self._snapshot_and_record(current_epoch, base_snapshot)
                self.ledger.set_current_epoch(current_epoch)

            tx_id = f"tx_{uuid.uuid4().hex[:12]}"
            fork_path = self.forks_dir / tx_id
            clone_res = cow_clone_tree(base_snapshot, fork_path)

            self.ledger.record_fork(
                tx_id=tx_id,
                agent_id=agent_id,
                base_epoch=current_epoch,
                base_snapshot=base_snapshot,
                fork_path=fork_path,
                backend=clone_res.backend,
                clone_ms=clone_res.elapsed_ms,
            )

        return ForkReceipt(
            tx_id=tx_id,
            fork_path=fork_path,
            base_epoch=current_epoch,
            backend=clone_res.backend,
            clone_ms=clone_res.elapsed_ms,
        )

    def diff(self, tx_id: str) -> TreeDiff:
        """Return the ``TreeDiff`` between a transaction's base snapshot and its fork."""
        validate_identifier(tx_id, "tx_id")
        tx = self.ledger.get_tx(tx_id)
        if tx is None:
            raise KeyError(f"Unknown transaction id: {tx_id}")
        meta = self.ledger.get_snapshot_meta(tx.base_epoch)
        snap_mtime_ns = meta.snapshot_mtime_ns if meta is not None else None
        return diff_trees(
            Path(tx.base_snapshot),
            Path(tx.fork_path),
            ignore_dirs=TX_IGNORE_DIRS,
            snapshot_mtime_ns=snap_mtime_ns,
        )

    def _promote_staging_to_host(self, tx_id: str, staging_path: Path) -> list[str]:
        """Atomically apply ``staging_path`` delta into ``self.repo_root`` with WAL journal + rollback."""
        delta = diff_trees(self.repo_root, staging_path, ignore_dirs=TX_IGNORE_DIRS)
        changed = delta.all_changed()
        if not changed:
            return []

        tx_backup = self.backup_dir / tx_id
        if tx_backup.exists():
            shutil.rmtree(tx_backup)
        tx_backup.mkdir(parents=True, exist_ok=True)

        backed_up: list[str] = []
        created: list[str] = []

        self.ledger.set_promotion_journal(
            tx_id=tx_id, backup_dir=tx_backup, state="PROMOTING"
        )
        try:
            for rel in delta.modified + delta.deleted:
                host_file = self.repo_root / rel
                if host_file.exists() or host_file.is_symlink():
                    _copy_entry(host_file, tx_backup / rel)
                    backed_up.append(rel)

            for rel in delta.added:
                _check_no_escaping_parents(self.repo_root, rel)
                _copy_entry(staging_path / rel, self.repo_root / rel)
                created.append(rel)

            for rel in delta.modified:
                _check_no_escaping_parents(self.repo_root, rel)
                _copy_entry(staging_path / rel, self.repo_root / rel)

            for rel in delta.deleted:
                _check_no_escaping_parents(self.repo_root, rel)
                _remove_entry(self.repo_root / rel)

            self.ledger.set_promotion_journal(
                tx_id=tx_id, backup_dir=tx_backup, state="PROMOTED"
            )
        except OSError:
            for rel in created:
                _remove_entry(self.repo_root / rel)
            for rel in backed_up:
                _copy_entry(tx_backup / rel, self.repo_root / rel)
            self.ledger.set_promotion_journal(
                tx_id=tx_id, backup_dir=tx_backup, state="ROLLED_BACK"
            )
            raise
        finally:
            shutil.rmtree(tx_backup, ignore_errors=True)

        return changed

    def _reconcile_host_drift(
        self,
        *,
        tx_id: str,
        head_snapshot: Path,
        staging_path: Path,
        fork_changed: set[str],
        snap_mtime_ns: int | None,
        merge_driver: MergeDriver,
    ) -> list[str]:
        """Check if a human edited ``repo_root`` while Epoch 2 ran.

        - Preserves human-only edits in ``staging_path`` so promotion never clobbers them.
        - Runs 3-way merge on files modified by both the human and the transaction.
        - Returns a list of conflicting relative paths (empty if clean).
        """
        host_drift = diff_trees(
            head_snapshot,
            self.repo_root,
            ignore_dirs=TX_IGNORE_DIRS,
            snapshot_mtime_ns=snap_mtime_ns,
        )
        if host_drift.is_empty():
            return []

        drift_all = set(host_drift.all_changed())
        drift_deleted = set(host_drift.deleted)
        conflicts: list[str] = []

        # Preserve human-only edits by copying them into staging_path before promotion.
        for rel in sorted(drift_all - fork_changed):
            if rel in drift_deleted:
                _remove_entry(staging_path / rel)
            else:
                _copy_entry(self.repo_root / rel, staging_path / rel)

        # Reconcile mutual edits between live human host and staged transaction.
        for rel in sorted(drift_all & fork_changed):
            host_file = self.repo_root / rel
            staged_file = staging_path / rel
            base_file = head_snapshot / rel
            if rel in drift_deleted:
                conflicts.append(rel)
                continue
            if not staged_file.exists():
                conflicts.append(rel)
                continue
            if files_equal_fast(host_file, staged_file, snapshot_mtime_ns=snap_mtime_ns):
                continue

            merged_tmp = self.staging_dir / f".drift-merge-{tx_id}-{Path(rel).name}"
            ok = _run_three_way_merge(
                base_file=base_file,
                host_file=host_file,
                fork_file=staged_file,
                staged_file=merged_tmp,
                merge_driver=merge_driver,
            )
            if ok and merged_tmp.exists():
                _copy_entry(merged_tmp, staged_file)
                merged_tmp.unlink()
            else:
                if merged_tmp.exists():
                    merged_tmp.unlink()
                conflicts.append(rel)

        if conflicts:
            cdir = self.conflicts_dir / tx_id
            cdir.mkdir(parents=True, exist_ok=True)
            (cdir / "conflicts.txt").write_text("\n".join(conflicts) + "\n", encoding="utf-8")

        return conflicts

    def commit(
        self,
        tx_id: str,
        *,
        verify_cmd: str | None = None,
        merge_driver: MergeDriver = "auto",
        protect_globs: tuple[str, ...] = (),
        block_test_tampering: bool = True,
        allow_harness_edit: bool = False,
        strict_base_tests: bool = False,
        mutation_gate: bool = False,
        min_mutation_score: float = 0.75,
        atomic_dir_swap: bool = False,
        git_commit: bool = False,
        max_retries: int = 3,
    ) -> CommitResult:
        """3-epoch decoupled optimistic MVCC commit with host-drift guard and anti-tampering gates."""
        validate_identifier(tx_id, "tx_id")
        if atomic_dir_swap:
            rr = self.repo_root.resolve()
            sr = self.state_root.resolve()
            if rr == Path("/") or rr == Path.home().resolve() or sr.is_relative_to(rr):
                raise ValueError(
                    f"Refusing --atomic-dir-swap on unsafe repo_root: {rr}"
                )
        self._ensure_initialized()
        staging_path = self.staging_dir / tx_id

        # ------------------------------------------------------------------
        # Epoch 1 — Short Lock: Read head_epoch & mark tx VERIFYING
        # ------------------------------------------------------------------
        with self._commit_lock():
            with self.ledger.connect(immediate=True) as conn:
                tx = self.ledger.get_tx(tx_id, conn=conn)
                if tx is None:
                    raise KeyError(f"Unknown transaction id: {tx_id}")
                if tx.status != "ACTIVE":
                    raise ValueError(
                        f"Transaction {tx_id} is not ACTIVE (current status: {tx.status})"
                    )
                head_epoch = self.ledger.get_current_epoch(conn=conn)
                self.ledger.transition_tx(
                    tx_id,
                    "VERIFYING",
                    verify_cmd=verify_cmd,
                    conn=conn,
                )

        base_snapshot = Path(tx.base_snapshot)
        fork_path = Path(tx.fork_path)
        base_meta = self.ledger.get_snapshot_meta(tx.base_epoch)
        base_mtime_ns = base_meta.snapshot_mtime_ns if base_meta is not None else None
        fork_diff = diff_trees(
            base_snapshot,
            fork_path,
            ignore_dirs=TX_IGNORE_DIRS,
            snapshot_mtime_ns=base_mtime_ns,
        )
        fork_changed = fork_diff.all_changed()

        # Security Gate 0: Reject escaping symlinks and path traversal in fork changes.
        for rel in fork_diff.added + fork_diff.modified:
            try:
                validate_rel_path(rel)
                _check_no_escaping_parents(fork_path, rel)
                candidate = fork_path / rel
                if candidate.is_symlink() and _symlink_escapes_root(candidate, fork_path):
                    raise ValueError(f"Symlink '{rel}' escapes workspace root")
            except ValueError as exc:
                reason = f"Security policy rejected '{rel}': {exc}"
                self._finish_tx(
                    tx_id,
                    "POLICY_REJECTED",
                    changed_files=fork_changed,
                    verify_cmd=verify_cmd,
                    verify_output=reason,
                )
                return CommitResult(
                    tx_id=tx_id,
                    status="POLICY_REJECTED",
                    policy_reason=reason,
                    verify_output=reason,
                    host_untouched=True,
                )

        # Static Policy Gate 1a: Protected globs.
        if protect_globs:
            for rel in fork_diff.modified + fork_diff.deleted:
                matched = matches_protect_globs(rel, protect_globs)
                if matched is not None:
                    reason = f"Protected file '{rel}' matched glob '{matched}'"
                    self._finish_tx(
                        tx_id,
                        "POLICY_REJECTED",
                        changed_files=fork_changed,
                        verify_cmd=verify_cmd,
                        verify_output=reason,
                    )
                    return CommitResult(
                        tx_id=tx_id,
                        status="POLICY_REJECTED",
                        policy_reason=reason,
                        verify_output=reason,
                        host_untouched=True,
                    )

        # Policy Gate 1b: Tier 2 Harness Config Guard + parametrize-aware AST check.
        if block_test_tampering and not allow_harness_edit:
            harness_err = check_tier2_harness_guard(base_snapshot, fork_path, fork_diff)
            if harness_err is not None:
                self._finish_tx(
                    tx_id,
                    "POLICY_REJECTED",
                    changed_files=fork_changed,
                    verify_cmd=verify_cmd,
                    verify_output=harness_err,
                )
                return CommitResult(
                    tx_id=tx_id,
                    status="POLICY_REJECTED",
                    policy_reason=harness_err,
                    verify_output=harness_err,
                    host_untouched=True,
                )

            for rel in fork_diff.modified:
                if is_test_file(rel):
                    ast_err = check_ast_test_tampering(
                        base_snapshot / rel, fork_path / rel, rel
                    )
                    if ast_err is not None:
                        self._finish_tx(
                            tx_id,
                            "POLICY_REJECTED",
                            changed_files=fork_changed,
                            verify_cmd=verify_cmd,
                            verify_output=ast_err,
                        )
                        return CommitResult(
                            tx_id=tx_id,
                            status="POLICY_REJECTED",
                            policy_reason=ast_err,
                            verify_output=ast_err,
                            host_untouched=True,
                        )

        # Optional Tier 1: Inverted Base-Test Execution (untouched base tests vs agent src).
        if strict_base_tests and verify_cmd and block_test_tampering:
            tier1_dir = self.staging_dir / f".tier1-{tx_id}"
            passed, t1_rc, t1_out = run_tier1_inverted_base_tests(
                base_snapshot=base_snapshot,
                fork_path=fork_path,
                fork_diff=fork_diff,
                tier1_dir=tier1_dir,
                verify_cmd=verify_cmd,
            )
            if not passed:
                reason = f"Tier 1 inverted base-test gate failed (exit {t1_rc})"
                self._finish_tx(
                    tx_id,
                    "VERIFY_FAILED",
                    changed_files=fork_changed,
                    verify_cmd=verify_cmd,
                    verify_exit_code=t1_rc,
                    verify_output=t1_out,
                )
                return CommitResult(
                    tx_id=tx_id,
                    status="VERIFY_FAILED",
                    verify_exit_code=t1_rc,
                    verify_output=t1_out,
                    policy_reason=reason,
                    host_untouched=True,
                )

        # ------------------------------------------------------------------
        # Epoch 2 (LOCK-FREE) <-> Epoch 3 (SHORT LOCK) Optimistic Retry Loop
        # ------------------------------------------------------------------
        retries = 0
        while True:
            head_snapshot = self._epoch_path(head_epoch)
            head_meta = self.ledger.get_snapshot_meta(head_epoch)
            head_mtime_ns = head_meta.snapshot_mtime_ns if head_meta is not None else None
            head_diff = diff_trees(
                base_snapshot,
                head_snapshot,
                ignore_dirs=TX_IGNORE_DIRS,
                snapshot_mtime_ns=base_mtime_ns,
            )

            # Lock-free staging CoW clone from immutable head_snapshot.
            if staging_path.exists():
                shutil.rmtree(staging_path)
            cow_clone_tree(head_snapshot, staging_path)

            fork_added = set(fork_diff.added)
            fork_modified = set(fork_diff.modified)
            fork_deleted = set(fork_diff.deleted)
            head_all = set(head_diff.all_changed())
            head_deleted = set(head_diff.deleted)
            conflicts: list[str] = []

            try:
                for rel in sorted(fork_added | fork_modified):
                    if rel not in head_all:
                        _copy_entry(fork_path / rel, staging_path / rel)
                for rel in sorted(fork_deleted):
                    if rel not in head_all:
                        _remove_entry(staging_path / rel)

                for rel in sorted(set(fork_changed) & head_all):
                    in_fork_del = rel in fork_deleted
                    in_head_del = rel in head_deleted
                    if in_fork_del and in_head_del:
                        continue
                    if in_fork_del or in_head_del:
                        conflicts.append(rel)
                        continue
                    head_file = head_snapshot / rel
                    fork_file = fork_path / rel
                    if files_equal_fast(head_file, fork_file, snapshot_mtime_ns=base_mtime_ns):
                        continue
                    ok = _run_three_way_merge(
                        base_file=base_snapshot / rel,
                        host_file=head_file,
                        fork_file=fork_file,
                        staged_file=staging_path / rel,
                        merge_driver=merge_driver,
                    )
                    if not ok:
                        conflicts.append(rel)

                if conflicts:
                    shutil.rmtree(staging_path, ignore_errors=True)
                    self._finish_tx(
                        tx_id,
                        "CONFLICT",
                        changed_files=fork_changed,
                        conflict_files=conflicts,
                        verify_cmd=verify_cmd,
                    )
                    return CommitResult(
                        tx_id=tx_id,
                        status="CONFLICT",
                        conflict_files=conflicts,
                        host_untouched=True,
                        retries=retries,
                    )

                # Lock-free --verify on combined staged tree!
                verify_exit_code: int | None = None
                verify_output = ""
                if verify_cmd:
                    proc = subprocess.run(
                        verify_cmd,
                        shell=True,
                        cwd=str(staging_path),
                        capture_output=True,
                        text=True,
                    )
                    verify_exit_code = proc.returncode
                    verify_output = (proc.stdout + proc.stderr).strip()
                    if verify_exit_code != 0:
                        shutil.rmtree(staging_path, ignore_errors=True)
                        self._finish_tx(
                            tx_id,
                            "VERIFY_FAILED",
                            changed_files=fork_changed,
                            verify_cmd=verify_cmd,
                            verify_exit_code=verify_exit_code,
                            verify_output=verify_output,
                        )
                        return CommitResult(
                            tx_id=tx_id,
                            status="VERIFY_FAILED",
                            verify_exit_code=verify_exit_code,
                            verify_output=verify_output,
                            host_untouched=True,
                            retries=retries,
                        )

                # Optional Tier 3: Zero-dependency diff-scoped Python AST mutation gate.
                if mutation_gate and verify_cmd:
                    mut_dir = self.staging_dir / f".tier3-{tx_id}"
                    mut_ok, mut_score, mut_killed, mut_total, mut_summary = (
                        run_tier3_mutation_gate(
                            staging_path=staging_path,
                            changed_files=fork_changed,
                            work_dir=mut_dir,
                            verify_cmd=verify_cmd,
                            min_score=min_mutation_score,
                        )
                    )
                    if not mut_ok:
                        shutil.rmtree(staging_path, ignore_errors=True)
                        self._finish_tx(
                            tx_id,
                            "POLICY_REJECTED",
                            changed_files=fork_changed,
                            verify_cmd=verify_cmd,
                            verify_exit_code=verify_exit_code,
                            verify_output=mut_summary,
                        )
                        return CommitResult(
                            tx_id=tx_id,
                            status="POLICY_REJECTED",
                            verify_exit_code=verify_exit_code,
                            verify_output=mut_summary,
                            policy_reason=mut_summary,
                            host_untouched=True,
                            retries=retries,
                        )

                # ----------------------------------------------------------
                # Epoch 3 — Short Lock: Re-check head_epoch, Drift Check, Promote
                # ----------------------------------------------------------
                need_retry = False
                new_head = head_epoch
                with self._commit_lock():
                    with self.ledger.connect(immediate=True) as conn:
                        current_epoch = self.ledger.get_current_epoch(conn=conn)
                        if current_epoch != head_epoch:
                            need_retry = True
                            new_head = current_epoch
                        else:
                            # Pre-promotion human-edit TOCTOU drift check.
                            drift_conflicts = self._reconcile_host_drift(
                                tx_id=tx_id,
                                head_snapshot=head_snapshot,
                                staging_path=staging_path,
                                fork_changed=set(fork_changed),
                                snap_mtime_ns=head_mtime_ns,
                                merge_driver=merge_driver,
                            )
                            if drift_conflicts:
                                shutil.rmtree(staging_path, ignore_errors=True)
                                self.ledger.transition_tx(
                                    tx_id,
                                    "CONFLICT",
                                    changed_files=fork_changed,
                                    conflict_files=drift_conflicts,
                                    verify_cmd=verify_cmd,
                                    verify_exit_code=verify_exit_code,
                                    verify_output=f"Host drift conflict: {', '.join(drift_conflicts)}",
                                    conn=conn,
                                )
                                return CommitResult(
                                    tx_id=tx_id,
                                    status="CONFLICT",
                                    conflict_files=drift_conflicts,
                                    verify_exit_code=verify_exit_code,
                                    verify_output=f"Host drift conflict: {', '.join(drift_conflicts)}",
                                    host_untouched=True,
                                    retries=retries,
                                )

                            self.ledger.transition_tx(
                                tx_id,
                                "PROMOTING",
                                changed_files=fork_changed,
                                conn=conn,
                            )

                    if not need_retry:
                        # Promote outside SQLite write lock (still under commit.lock).
                        git_sha: str | None = None
                        if git_commit:
                            git_sha = _index_safe_git_commit(
                                repo_root=self.repo_root,
                                staging_path=staging_path,
                                changed_files=fork_changed,
                                tx_id=tx_id,
                                agent_id=tx.agent_id,
                                verify_label="pass" if verify_exit_code == 0 else "none",
                            )

                        if atomic_dir_swap:
                            # Headless-only O(1) directory exchange (preserves .git by swapping it back in).
                            swap_stage = self.repo_root.parent / f".cowtx-swap-{tx_id}"
                            cow_clone_tree(staging_path, swap_stage)
                            host_git = self.repo_root / ".git"
                            stage_git = swap_stage / ".git"
                            if host_git.exists() and not stage_git.exists():
                                cow_clone_tree(host_git, stage_git)
                            atomic_swap_dirs(self.repo_root, swap_stage)
                            shutil.rmtree(swap_stage, ignore_errors=True)
                        else:
                            self._promote_staging_to_host(tx_id, staging_path)
                        new_epoch = head_epoch + 1
                        new_snapshot = self._epoch_path(new_epoch)
                        if new_snapshot.exists():
                            shutil.rmtree(new_snapshot)
                        os.replace(staging_path, new_snapshot)

                        snap_mtime_ns = time.time_ns()
                        dirty_sig = fast_git_dirty_signature(
                            self.repo_root, include_allowlist=load_include_patterns(self.repo_root)
                        )
                        git_head = _git_head_sha(self.repo_root)

                        with self.ledger.connect(immediate=True) as conn:
                            self.ledger.set_current_epoch(new_epoch, conn=conn)
                            self.ledger.record_snapshot_meta(
                                epoch=new_epoch,
                                snapshot_mtime_ns=snap_mtime_ns,
                                dirty_sig=dirty_sig,
                                git_head=git_head,
                                conn=conn,
                            )
                            self.ledger.transition_tx(
                                tx_id,
                                "COMMITTED",
                                changed_files=fork_changed,
                                verify_cmd=verify_cmd,
                                verify_exit_code=verify_exit_code,
                                verify_output=verify_output,
                                conn=conn,
                            )

                        return CommitResult(
                            tx_id=tx_id,
                            status="COMMITTED",
                            new_epoch=new_epoch,
                            merged_files=fork_changed,
                            verify_exit_code=verify_exit_code,
                            verify_output=verify_output,
                            host_untouched=False,
                            git_commit_sha=git_sha,
                            retries=retries,
                        )

                # Epoch moved while we verified in Epoch 2: retry lock-free!
                shutil.rmtree(staging_path, ignore_errors=True)
                retries += 1
                if retries > max_retries:
                    self._finish_tx(
                        tx_id,
                        "CONFLICT",
                        changed_files=fork_changed,
                        conflict_files=[],
                        verify_cmd=verify_cmd,
                        verify_output=f"Exceeded max_retries={max_retries} due to concurrent epoch advances",
                    )
                    return CommitResult(
                        tx_id=tx_id,
                        status="CONFLICT",
                        verify_output=f"Exceeded max_retries={max_retries}",
                        host_untouched=True,
                        retries=retries,
                    )
                time.sleep(random.uniform(0.01, 0.05) * retries)
                head_epoch = new_head
            except BaseException:
                shutil.rmtree(staging_path, ignore_errors=True)
                raise

    def _finish_tx(
        self,
        tx_id: str,
        status: TxStatus,
        *,
        changed_files: list[str] | None = None,
        conflict_files: list[str] | None = None,
        verify_cmd: str | None = None,
        verify_exit_code: int | None = None,
        verify_output: str | None = None,
    ) -> None:
        with self._commit_lock():
            self.ledger.transition_tx(
                tx_id,
                status,
                changed_files=changed_files,
                conflict_files=conflict_files,
                verify_cmd=verify_cmd,
                verify_exit_code=verify_exit_code,
                verify_output=verify_output,
            )

    def export_branch(self, tx_id: str, branch_name: str | None = None) -> tuple[str, str]:
        """Export a transaction fork's changes onto a new Git branch via plumbing.

        Never modifies the host checkout or active ``.git/index``, so users can
        safely inspect or PR a failed/conflicted/active transaction.
        Returns ``(branch_name, commit_sha)``.
        """
        validate_identifier(tx_id, "tx_id")
        self._ensure_initialized()
        tx = self.ledger.get_tx(tx_id)
        if tx is None:
            raise KeyError(f"Unknown transaction id: {tx_id}")

        base_snapshot = Path(tx.base_snapshot)
        fork_path = Path(tx.fork_path)
        if not fork_path.exists():
            raise FileNotFoundError(f"Fork directory no longer exists: {fork_path}")

        head_sha = _git_head_sha(self.repo_root)
        if not head_sha:
            raise RuntimeError(f"Repository has no HEAD commit: {self.repo_root}")

        branch = branch_name or f"cowtx/{tx_id}"
        td = diff_trees(base_snapshot, fork_path, ignore_dirs=TX_IGNORE_DIRS)
        changed = td.all_changed()

        with tempfile.NamedTemporaryFile(prefix="cowtx-export-", delete=False) as idx_fp:
            tmp_index = Path(idx_fp.name)
        try:
            tmp_index.unlink()
            env = os.environ.copy()
            env["GIT_INDEX_FILE"] = str(tmp_index)

            subprocess.run(
                ["git", "read-tree", head_sha],
                cwd=str(self.repo_root),
                check=True,
                capture_output=True,
                env=env,
            )

            for rel in changed:
                fork_file = fork_path / rel
                if fork_file.exists() or fork_file.is_symlink():
                    oid = subprocess.run(
                        ["git", "hash-object", "-w", str(fork_file)],
                        cwd=str(self.repo_root),
                        check=True,
                        capture_output=True,
                        text=True,
                        env=env,
                    ).stdout.strip()
                    mode = "120000" if fork_file.is_symlink() else "100644"
                    subprocess.run(
                        ["git", "update-index", "--add", "--cacheinfo", mode, oid, rel],
                        cwd=str(self.repo_root),
                        check=True,
                        capture_output=True,
                        env=env,
                    )
                else:
                    subprocess.run(
                        ["git", "update-index", "--remove", "--", rel],
                        cwd=str(self.repo_root),
                        check=True,
                        capture_output=True,
                        env=env,
                    )

            tree_sha = subprocess.run(
                ["git", "write-tree"],
                cwd=str(self.repo_root),
                check=True,
                capture_output=True,
                text=True,
                env=env,
            ).stdout.strip()

            msg = subprocess.run(
                [
                    "git",
                    "interpret-trailers",
                    "--trailer",
                    f"Cowtx-Tx: {tx_id}",
                    "--trailer",
                    f"Cowtx-Agent: {tx.agent_id}",
                    "--trailer",
                    f"Cowtx-Status: {tx.status}",
                ],
                input=f"cowtx: export {tx_id} ({tx.agent_id})\n",
                cwd=str(self.repo_root),
                check=True,
                capture_output=True,
                text=True,
                env=env,
            ).stdout

            commit_sha = subprocess.run(
                ["git", "commit-tree", tree_sha, "-p", head_sha, "-m", msg],
                cwd=str(self.repo_root),
                check=True,
                capture_output=True,
                text=True,
                env=env,
            ).stdout.strip()

            subprocess.run(
                ["git", "update-ref", f"refs/heads/{branch}", commit_sha],
                cwd=str(self.repo_root),
                check=True,
                capture_output=True,
                text=True,
                env=env,
            )
            return branch, commit_sha
        finally:
            if tmp_index.exists():
                tmp_index.unlink()

    def abort(self, tx_id: str) -> TxRecord:
        """Abort an active transaction and delete its fork directory safely."""
        validate_identifier(tx_id, "tx_id")
        self._ensure_initialized()
        with self._commit_lock():
            tx = self.ledger.get_tx(tx_id)
            if tx is None:
                raise KeyError(f"Unknown transaction id: {tx_id}")
            self.ledger.transition_tx(tx_id, "ABORTED")
            fork_path = Path(tx.fork_path)
            if fork_path.exists() and not fork_path.is_symlink():
                assert_within(fork_path, self.forks_dir)
                shutil.rmtree(fork_path)
            updated = self.ledger.get_tx(tx_id)
            assert updated is not None
            return updated

    def status(self) -> dict[str, object]:
        """Return summary status of the workspace and ledger (strictly read-only)."""
        self._ensure_initialized()
        current_epoch = self.ledger.get_current_epoch()
        all_txs = self.ledger.list_txs()
        active_txs = [tx for tx in all_txs if tx.status in ("ACTIVE", "VERIFYING", "PROMOTING")]
        return {
            "repo_root": str(self.repo_root),
            "state_root": str(self.state_root),
            "current_epoch": current_epoch,
            "active_count": len(active_txs),
            "total_transactions": len(all_txs),
            "active_txs": [
                {
                    "tx_id": tx.tx_id,
                    "agent_id": tx.agent_id,
                    "base_epoch": tx.base_epoch,
                    "status": tx.status,
                    "fork_path": tx.fork_path,
                    "backend": tx.backend,
                    "clone_ms": tx.clone_ms,
                }
                for tx in active_txs
            ],
        }

    def gc(self, keep_last_epochs: int = 3) -> dict[str, int]:
        """Clean up finished fork directories and obsolete snapshots."""
        self._ensure_initialized()
        removed_forks = 0
        removed_snapshots = 0

        with self._commit_lock():
            txs = self.ledger.list_txs()
            active_epochs: set[int] = set()
            for tx in txs:
                if tx.status in ("ACTIVE", "VERIFYING", "PROMOTING"):
                    active_epochs.add(tx.base_epoch)
                else:
                    fp = Path(tx.fork_path)
                    if fp.exists() and not fp.is_symlink():
                        assert_within(fp, self.forks_dir)
                        shutil.rmtree(fp)
                        removed_forks += 1

            current_epoch = self.ledger.get_current_epoch()
            keep_epochs = set(
                range(max(0, current_epoch - keep_last_epochs + 1), current_epoch + 1)
            )
            keep_epochs.update(active_epochs)

            if self.snapshots_dir.exists():
                for child in self.snapshots_dir.iterdir():
                    if not child.name.startswith("epoch_"):
                        continue
                    try:
                        epoch_num = int(child.name.removeprefix("epoch_"))
                    except ValueError:
                        continue
                    if epoch_num not in keep_epochs:
                        shutil.rmtree(child)
                        removed_snapshots += 1

        return {
            "removed_forks": removed_forks,
            "removed_snapshots": removed_snapshots,
        }
