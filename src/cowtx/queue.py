"""Local Bors-NG/Zuul-style speculative batching merge queue (O(E log N) bisect)."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from cowtx.cow import cow_clone_tree, diff_trees, files_equal_fast
from cowtx.tx import CommitResult, MergeDriver, TX_IGNORE_DIRS, _copy_entry, _remove_entry, _run_three_way_merge

if TYPE_CHECKING:
    from cowtx.tx import TransactionManager


@dataclass(frozen=True)
class BatchResult:
    """Result summary returned by :func:`commit_batch`."""

    committed: list[CommitResult]
    failed: list[CommitResult]
    verify_runs: int
    bisections: int

    def to_dict(self) -> dict[str, object]:
        return {
            "committed": [r.to_dict() for r in self.committed],
            "failed": [r.to_dict() for r in self.failed],
            "verify_runs": self.verify_runs,
            "bisections": self.bisections,
        }


def _try_merge_tx_into_tree(
    *,
    base_snapshot: Path,
    fork_path: Path,
    target_tree: Path,
    head_snapshot: Path,
    merge_driver: MergeDriver,
) -> tuple[bool, list[str], list[str]]:
    """Merge ``fork_path`` (relative to ``base_snapshot``) into ``target_tree``.

    Returns ``(ok, changed_files, conflicts)``.
    """
    fork_diff = diff_trees(base_snapshot, fork_path, ignore_dirs=TX_IGNORE_DIRS)
    target_diff = diff_trees(base_snapshot, target_tree, ignore_dirs=TX_IGNORE_DIRS)
    fork_changed = fork_diff.all_changed()

    fork_added = set(fork_diff.added)
    fork_modified = set(fork_diff.modified)
    fork_deleted = set(fork_diff.deleted)
    target_all = set(target_diff.all_changed())
    target_deleted = set(target_diff.deleted)

    conflicts: list[str] = []

    for rel in sorted(fork_added | fork_modified):
        if rel not in target_all:
            _copy_entry(fork_path / rel, target_tree / rel)
    for rel in sorted(fork_deleted):
        if rel not in target_all:
            _remove_entry(target_tree / rel)

    for rel in sorted(set(fork_changed) & target_all):
        in_fork_del = rel in fork_deleted
        in_target_del = rel in target_deleted
        if in_fork_del and in_target_del:
            continue
        if in_fork_del or in_target_del:
            conflicts.append(rel)
            continue
        cur_file = target_tree / rel
        fork_file = fork_path / rel
        if files_equal_fast(cur_file, fork_file):
            continue
        ok = _run_three_way_merge(
            base_file=base_snapshot / rel,
            host_file=cur_file,
            fork_file=fork_file,
            staged_file=target_tree / rel,
            merge_driver=merge_driver,
        )
        if not ok:
            conflicts.append(rel)

    return len(conflicts) == 0, fork_changed, conflicts


def commit_batch(
    tm: TransactionManager,
    tx_ids: list[str],
    *,
    verify_cmd: str | None = None,
    merge_driver: MergeDriver = "auto",
    protect_globs: tuple[str, ...] = (),
    block_test_tampering: bool = True,
    git_commit: bool = False,
) -> BatchResult:
    """Speculatively verify and commit a batch of active transactions using Bors bisect.

    - If the combined batch passes ``verify_cmd``, all transactions commit after a
      **single** test run.
    - If the batch conflicts or fails ``verify_cmd``, splits the batch in half
      recursively (O(E log N)) to isolate failing transactions while committing
      all clean ones.
    """
    committed: list[CommitResult] = []
    failed: list[CommitResult] = []
    counters = {"verify_runs": 0, "bisections": 0}

    def _run(batch: list[str]) -> None:
        if not batch:
            return
        if len(batch) == 1:
            counters["verify_runs"] += 1 if verify_cmd else 0
            res = tm.commit(
                batch[0],
                verify_cmd=verify_cmd,
                merge_driver=merge_driver,
                protect_globs=protect_globs,
                block_test_tampering=block_test_tampering,
                git_commit=git_commit,
            )
            if res.status == "COMMITTED":
                committed.append(res)
            else:
                failed.append(res)
            return

        # Speculative batch verification in an isolated CoW staging tree.
        current_epoch = tm.ledger.get_current_epoch()
        head_snapshot = tm._epoch_path(current_epoch)
        batch_dir = tm.staging_dir / f".batch-{batch[0]}-{len(batch)}"
        if batch_dir.exists():
            shutil.rmtree(batch_dir)
        cow_clone_tree(head_snapshot, batch_dir)

        batch_ok = True
        try:
            for tid in batch:
                tx = tm.ledger.get_tx(tid)
                if tx is None or tx.status != "ACTIVE":
                    batch_ok = False
                    break
                ok, _changed, _conflicts = _try_merge_tx_into_tree(
                    base_snapshot=Path(tx.base_snapshot),
                    fork_path=Path(tx.fork_path),
                    target_tree=batch_dir,
                    head_snapshot=head_snapshot,
                    merge_driver=merge_driver,
                )
                if not ok:
                    batch_ok = False
                    break

            if batch_ok and verify_cmd:
                counters["verify_runs"] += 1
                proc = subprocess.run(
                    verify_cmd,
                    shell=True,
                    cwd=str(batch_dir),
                    capture_output=True,
                    text=True,
                )
                if proc.returncode != 0:
                    batch_ok = False
        finally:
            shutil.rmtree(batch_dir, ignore_errors=True)

        if batch_ok:
            # Combined batch passed! Commit each tx without re-running the full verify suite.
            for tid in batch:
                res = tm.commit(
                    tid,
                    verify_cmd=None,
                    merge_driver=merge_driver,
                    protect_globs=protect_globs,
                    block_test_tampering=block_test_tampering,
                    git_commit=git_commit,
                )
                if res.status == "COMMITTED":
                    committed.append(res)
                else:
                    failed.append(res)
            return

        # Bisect!
        counters["bisections"] += 1
        mid = len(batch) // 2
        _run(batch[:mid])
        _run(batch[mid:])

    _run(list(tx_ids))
    return BatchResult(
        committed=committed,
        failed=failed,
        verify_runs=counters["verify_runs"],
        bisections=counters["bisections"],
    )
