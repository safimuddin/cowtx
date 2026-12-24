"""cowtx: Zero-daemon CoW transactional workspace & semantic merge gate."""

from __future__ import annotations

from cowtx.cow import CloneResult, TreeDiff, atomic_swap_dirs, cow_clone_tree, diff_trees
from cowtx.ledger import Ledger, TxRecord, TxStatus
from cowtx.queue import BatchResult, commit_batch
from cowtx.tx import CommitResult, ForkReceipt, TransactionManager, resolve_state_root

__all__ = [
    "BatchResult",
    "CloneResult",
    "CommitResult",
    "ForkReceipt",
    "Ledger",
    "TransactionManager",
    "TreeDiff",
    "TxRecord",
    "TxStatus",
    "atomic_swap_dirs",
    "commit_batch",
    "cow_clone_tree",
    "diff_trees",
    "resolve_state_root",
]

__version__ = "0.3.0"
