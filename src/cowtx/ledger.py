"""SQLite WAL MVCC ledger for cowtx v0.2 (3-epoch optimistic protocol)."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Literal

TxStatus = Literal[
    "ACTIVE",
    "VERIFYING",
    "PROMOTING",
    "COMMITTED",
    "CONFLICT",
    "VERIFY_FAILED",
    "POLICY_REJECTED",
    "ABORTED",
]

VALID_TRANSITIONS: dict[str, frozenset[str]] = {
    "ACTIVE": frozenset(
        {"VERIFYING", "COMMITTED", "CONFLICT", "VERIFY_FAILED", "POLICY_REJECTED", "ABORTED"}
    ),
    "VERIFYING": frozenset(
        {"PROMOTING", "COMMITTED", "CONFLICT", "VERIFY_FAILED", "POLICY_REJECTED", "ABORTED"}
    ),
    "PROMOTING": frozenset({"COMMITTED", "CONFLICT", "ABORTED"}),
    "COMMITTED": frozenset(),
    "CONFLICT": frozenset(),
    "VERIFY_FAILED": frozenset(),
    "POLICY_REJECTED": frozenset(),
    "ABORTED": frozenset(),
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    epoch INTEGER PRIMARY KEY,
    snapshot_mtime_ns INTEGER NOT NULL,
    dirty_sig TEXT,
    git_head TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS transactions (
    tx_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    base_epoch INTEGER NOT NULL,
    base_snapshot TEXT NOT NULL,
    fork_path TEXT NOT NULL,
    status TEXT NOT NULL,
    backend TEXT NOT NULL,
    clone_ms REAL NOT NULL,
    created_at REAL NOT NULL,
    finished_at REAL,
    changed_files_json TEXT NOT NULL DEFAULT '[]',
    conflict_files_json TEXT NOT NULL DEFAULT '[]',
    verify_cmd TEXT,
    verify_exit_code INTEGER,
    verify_output TEXT
);

CREATE TABLE IF NOT EXISTS promotion_journal (
    tx_id TEXT PRIMARY KEY,
    backup_dir TEXT NOT NULL,
    state TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class TxRecord:
    """Strongly-typed row from the ``transactions`` table."""

    tx_id: str
    agent_id: str
    base_epoch: int
    base_snapshot: str
    fork_path: str
    status: TxStatus
    backend: str
    clone_ms: float
    created_at: float
    finished_at: float | None
    changed_files: list[str]
    conflict_files: list[str]
    verify_cmd: str | None
    verify_exit_code: int | None
    verify_output: str | None


@dataclass(frozen=True)
class SnapshotMeta:
    """Metadata recorded for an immutable epoch snapshot."""

    epoch: int
    snapshot_mtime_ns: int
    dirty_sig: str | None
    git_head: str | None
    created_at: float


def _row_to_record(row: sqlite3.Row) -> TxRecord:
    return TxRecord(
        tx_id=row["tx_id"],
        agent_id=row["agent_id"],
        base_epoch=int(row["base_epoch"]),
        base_snapshot=row["base_snapshot"],
        fork_path=row["fork_path"],
        status=row["status"],
        backend=row["backend"],
        clone_ms=float(row["clone_ms"]),
        created_at=float(row["created_at"]),
        finished_at=float(row["finished_at"]) if row["finished_at"] is not None else None,
        changed_files=json.loads(row["changed_files_json"] or "[]"),
        conflict_files=json.loads(row["conflict_files_json"] or "[]"),
        verify_cmd=row["verify_cmd"],
        verify_exit_code=(
            int(row["verify_exit_code"]) if row["verify_exit_code"] is not None else None
        ),
        verify_output=row["verify_output"],
    )


class Ledger:
    """SQLite WAL-backed transaction ledger."""

    def __init__(self, db_path: Path, timeout: float = 10.0) -> None:
        self.db_path = Path(db_path)
        self.timeout = timeout

    @contextmanager
    def connect(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        """Open a configured SQLite WAL connection and guarantee cleanup."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        isolation = None if immediate else ""
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.timeout,
            isolation_level=isolation,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if immediate and conn.in_transaction:
                conn.execute("COMMIT")
        except BaseException:
            if immediate and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def init_schema(self, repo_root: Path, state_root: Path) -> None:
        """Create schema tables, seed initial metadata if absent, and tighten DB perms to 0o600."""
        import os

        with self.connect() as conn:
            with conn:
                conn.executescript(_SCHEMA_SQL)
                conn.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                    ("repo_root", str(repo_root)),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                    ("state_root", str(state_root)),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                    ("current_epoch", "0"),
                )
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{self.db_path}{suffix}")
            if p.exists() and not p.is_symlink():
                os.chmod(p, 0o600)

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?",
                (key,),
            ).fetchone()
            return row["value"] if row is not None else default

    def get_current_epoch(self, conn: sqlite3.Connection | None = None) -> int:
        if conn is not None:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?",
                ("current_epoch",),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"Ledger not initialized: {self.db_path}")
            return int(row["value"])
        val = self.get_meta("current_epoch")
        if val is None:
            raise RuntimeError(f"Ledger not initialized: {self.db_path}")
        return int(val)

    def set_current_epoch(self, epoch: int, conn: sqlite3.Connection | None = None) -> None:
        if conn is not None:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                ("current_epoch", str(epoch)),
            )
            return
        with self.connect() as own_conn:
            with own_conn:
                own_conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    ("current_epoch", str(epoch)),
                )

    def record_snapshot_meta(
        self,
        *,
        epoch: int,
        snapshot_mtime_ns: int,
        dirty_sig: str | None = None,
        git_head: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        now = time.time()
        sql = """
            INSERT OR REPLACE INTO snapshots (
                epoch, snapshot_mtime_ns, dirty_sig, git_head, created_at
            ) VALUES (?, ?, ?, ?, ?)
        """
        params = (epoch, snapshot_mtime_ns, dirty_sig, git_head, now)
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.connect() as own_conn:
            with own_conn:
                own_conn.execute(sql, params)

    def get_snapshot_meta(
        self,
        epoch: int,
        conn: sqlite3.Connection | None = None,
    ) -> SnapshotMeta | None:
        def _fetch(c: sqlite3.Connection) -> SnapshotMeta | None:
            row = c.execute(
                "SELECT * FROM snapshots WHERE epoch = ?",
                (epoch,),
            ).fetchone()
            if row is None:
                return None
            return SnapshotMeta(
                epoch=int(row["epoch"]),
                snapshot_mtime_ns=int(row["snapshot_mtime_ns"]),
                dirty_sig=row["dirty_sig"],
                git_head=row["git_head"],
                created_at=float(row["created_at"]),
            )

        if conn is not None:
            return _fetch(conn)
        with self.connect() as own_conn:
            return _fetch(own_conn)

    def set_promotion_journal(
        self,
        *,
        tx_id: str,
        backup_dir: Path,
        state: Literal["PROMOTING", "PROMOTED", "ROLLED_BACK"],
        conn: sqlite3.Connection | None = None,
    ) -> None:
        now = time.time()
        sql = """
            INSERT OR REPLACE INTO promotion_journal (
                tx_id, backup_dir, state, updated_at
            ) VALUES (?, ?, ?, ?)
        """
        params = (tx_id, str(backup_dir), state, now)
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.connect() as own_conn:
            with own_conn:
                own_conn.execute(sql, params)

    def record_fork(
        self,
        *,
        tx_id: str,
        agent_id: str,
        base_epoch: int,
        base_snapshot: Path,
        fork_path: Path,
        backend: str,
        clone_ms: float,
    ) -> None:
        now = time.time()
        with self.connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO transactions (
                        tx_id, agent_id, base_epoch, base_snapshot, fork_path,
                        status, backend, clone_ms, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tx_id,
                        agent_id,
                        base_epoch,
                        str(base_snapshot),
                        str(fork_path),
                        "ACTIVE",
                        backend,
                        clone_ms,
                        now,
                    ),
                )

    def get_tx(self, tx_id: str, conn: sqlite3.Connection | None = None) -> TxRecord | None:
        if conn is not None:
            row = conn.execute(
                "SELECT * FROM transactions WHERE tx_id = ?",
                (tx_id,),
            ).fetchone()
            return _row_to_record(row) if row is not None else None

        with self.connect() as own_conn:
            row = own_conn.execute(
                "SELECT * FROM transactions WHERE tx_id = ?",
                (tx_id,),
            ).fetchone()
            return _row_to_record(row) if row is not None else None

    def get_tx_by_workspace_path(self, workspace_path: str) -> TxRecord | None:
        """Look up the most recent transaction matching ``fork_path``."""
        norm = str(Path(workspace_path).resolve())
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM transactions WHERE fork_path = ? OR fork_path = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (workspace_path, norm),
            ).fetchone()
            return _row_to_record(row) if row is not None else None

    def list_txs(self, status: TxStatus | None = None) -> list[TxRecord]:
        with self.connect() as conn:
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM transactions WHERE status = ? ORDER BY created_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM transactions ORDER BY created_at DESC"
                ).fetchall()
            return [_row_to_record(row) for row in rows]

    def transition_tx(
        self,
        tx_id: str,
        new_status: TxStatus,
        *,
        changed_files: list[str] | None = None,
        conflict_files: list[str] | None = None,
        verify_cmd: str | None = None,
        verify_exit_code: int | None = None,
        verify_output: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        terminal = new_status in (
            "COMMITTED",
            "CONFLICT",
            "VERIFY_FAILED",
            "POLICY_REJECTED",
            "ABORTED",
        )

        def _apply(c: sqlite3.Connection) -> None:
            row = c.execute(
                "SELECT status FROM transactions WHERE tx_id = ?",
                (tx_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown transaction id: {tx_id}")
            current = row["status"]
            if new_status not in VALID_TRANSITIONS.get(current, frozenset()):
                raise ValueError(
                    f"Invalid transaction state transition for {tx_id}: "
                    f"{current} -> {new_status}"
                )
            c.execute(
                """
                UPDATE transactions
                SET status = ?,
                    finished_at = ?,
                    changed_files_json = COALESCE(?, changed_files_json),
                    conflict_files_json = COALESCE(?, conflict_files_json),
                    verify_cmd = COALESCE(?, verify_cmd),
                    verify_exit_code = COALESCE(?, verify_exit_code),
                    verify_output = COALESCE(?, verify_output)
                WHERE tx_id = ?
                """,
                (
                    new_status,
                    time.time() if terminal else None,
                    json.dumps(changed_files) if changed_files is not None else None,
                    json.dumps(conflict_files) if conflict_files is not None else None,
                    verify_cmd,
                    verify_exit_code,
                    verify_output,
                    tx_id,
                ),
            )

        if conn is not None:
            _apply(conn)
            return

        with self.connect() as own_conn:
            with own_conn:
                _apply(own_conn)
