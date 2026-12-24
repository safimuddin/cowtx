"""Command-line interface for cowtx."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from cowtx.hooks import handle_claude_worktree_create, handle_claude_worktree_remove
from cowtx.install import run_install
from cowtx.mcp_server import run_stdio_server
from cowtx.queue import commit_batch
from cowtx.tx import TransactionManager


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cowtx",
        description="Zero-daemon CoW transactional workspace & semantic merge gate.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize cowtx state for a repository.")
    p_init.add_argument("--repo", default=".", help="Path to target repository.")

    p_fork = sub.add_parser("fork", help="Fork an isolated CoW workspace.")
    p_fork.add_argument("--repo", default=".", help="Path to target repository.")
    p_fork.add_argument("--agent", default="agent", help="Agent identifier.")
    p_fork.add_argument("--json", action="store_true", help="Output JSON.")

    p_diff = sub.add_parser("diff", help="Show changed files inside a fork.")
    p_diff.add_argument("tx_id", help="Transaction ID.")
    p_diff.add_argument("--repo", default=".", help="Path to target repository.")
    p_diff.add_argument("--json", action="store_true", help="Output JSON.")

    p_commit = sub.add_parser("commit", help="Merge, verify, and atomically commit a fork.")
    p_commit.add_argument("tx_id", help="Transaction ID.")
    p_commit.add_argument("--repo", default=".", help="Path to target repository.")
    p_commit.add_argument("--verify", default=None, help="Verification command to run on merged tree.")
    p_commit.add_argument(
        "--protect-globs",
        default="",
        help="Comma-separated glob patterns protected from edits/deletions.",
    )
    p_commit.add_argument(
        "--merge-driver",
        choices=("auto", "mergiraf", "diff3"),
        default="auto",
        help="3-way merge driver.",
    )
    p_commit.add_argument(
        "--allow-test-tampering",
        action="store_true",
        help="Disable anti-test-tampering checks.",
    )
    p_commit.add_argument(
        "--allow-harness-edit",
        action="store_true",
        help="Allow edits to test harness configs and test file deletions/renames.",
    )
    p_commit.add_argument(
        "--strict-base-tests",
        action="store_true",
        help="Run Tier 1 inverted base-test gate (untouched base tests vs agent src) before merged verification.",
    )
    p_commit.add_argument(
        "--git-commit",
        action="store_true",
        help="Create an index-safe Git commit via plumbing with Cowtx-* trailers.",
    )
    p_commit.add_argument(
        "--mutation-gate",
        action="store_true",
        help="Run Tier 3 diff-scoped Python AST mutation testing gate.",
    )
    p_commit.add_argument(
        "--min-mutation-score",
        type=float,
        default=0.75,
        help="Minimum mutation kill rate required when --mutation-gate is enabled.",
    )
    p_commit.add_argument(
        "--atomic-dir-swap",
        action="store_true",
        help="Headless-only atomic directory swap (renamex_np/renameat2).",
    )
    p_commit.add_argument("--json", action="store_true", help="Output JSON.")

    p_batch = sub.add_parser(
        "commit-batch",
        help="Speculatively verify & commit a batch of transactions (Bors bisect).",
    )
    p_batch.add_argument("tx_ids", nargs="+", help="Transaction IDs to commit as a batch.")
    p_batch.add_argument("--repo", default=".", help="Path to target repository.")
    p_batch.add_argument("--verify", default=None, help="Verification command to run on batch tree.")
    p_batch.add_argument(
        "--merge-driver",
        choices=("auto", "mergiraf", "diff3"),
        default="auto",
        help="3-way merge driver.",
    )
    p_batch.add_argument(
        "--git-commit",
        action="store_true",
        help="Create index-safe Git commits with Cowtx-* trailers for each committed tx.",
    )
    p_batch.add_argument("--json", action="store_true", help="Output JSON.")

    p_export = sub.add_parser(
        "export-branch",
        help="Export a transaction fork onto a new Git branch without touching the host.",
    )
    p_export.add_argument("tx_id", help="Transaction ID.")
    p_export.add_argument("--branch", default=None, help="Target branch name (default: cowtx/<tx_id>).")
    p_export.add_argument("--repo", default=".", help="Path to target repository.")
    p_export.add_argument("--json", action="store_true", help="Output JSON.")

    p_abort = sub.add_parser("abort", help="Abort an active transaction.")
    p_abort.add_argument("tx_id", help="Transaction ID.")
    p_abort.add_argument("--repo", default=".", help="Path to target repository.")

    p_status = sub.add_parser("status", help="Show current epoch and active transactions.")
    p_status.add_argument("--repo", default=".", help="Path to target repository.")
    p_status.add_argument("--json", action="store_true", help="Output JSON.")

    p_log = sub.add_parser("log", help="List transaction history.")
    p_log.add_argument("--repo", default=".", help="Path to target repository.")
    p_log.add_argument("--json", action="store_true", help="Output JSON.")

    p_gc = sub.add_parser("gc", help="Garbage-collect finished forks and old snapshots.")
    p_gc.add_argument("--repo", default=".", help="Path to target repository.")
    p_gc.add_argument("--keep-last-epochs", type=int, default=3, help="Number of recent epochs to keep.")

    p_mcp = sub.add_parser("mcp", help="Run stdio JSON-RPC 2.0 MCP server.")
    p_mcp.add_argument("--repo", default=".", help="Path to target repository.")
    p_mcp.add_argument(
        "--allow-caller-verify-cmd",
        action="store_true",
        help="Allow MCP clients to pass arbitrary verify_cmd strings (disabled by default).",
    )

    p_hook = sub.add_parser("hook", help="Agent lifecycle hook adapters.")
    hook_sub = p_hook.add_subparsers(dest="hook_command", required=True)
    hook_sub.add_parser("claude-worktree-create", help="Claude Code WorktreeCreate hook.")
    hook_sub.add_parser("claude-worktree-remove", help="Claude Code WorktreeRemove hook.")

    p_inst = sub.add_parser("install", help="Install cowtx hooks and MCP configs for coding agents.")
    p_inst.add_argument("--claude", action="store_true", help="Configure Claude Code hooks + MCP.")
    p_inst.add_argument("--codex", action="store_true", help="Configure Codex MCP server.")
    p_inst.add_argument("--cursor", action="store_true", help="Configure Cursor MCP server.")
    p_inst.add_argument("--all", dest="all_targets", action="store_true", help="Configure all supported agents.")
    p_inst.add_argument("--global", dest="global_scope", action="store_true", help="Write user-global configs.")
    p_inst.add_argument("--dry-run", action="store_true", help="Print planned writes without modifying files.")
    p_inst.add_argument("--uninstall", action="store_true", help="Remove cowtx-managed entries cleanly.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "hook":
        if args.hook_command == "claude-worktree-create":
            return handle_claude_worktree_create()
        if args.hook_command == "claude-worktree-remove":
            return handle_claude_worktree_remove()
        print(f"Unknown hook command: {args.hook_command}", file=sys.stderr)
        return 2

    if args.command == "install":
        try:
            touched = run_install(
                project_root=Path.cwd(),
                claude=args.claude,
                codex=args.codex,
                cursor=args.cursor,
                all_targets=args.all_targets,
                global_scope=args.global_scope,
                dry_run=args.dry_run,
                uninstall=args.uninstall,
            )
        except ValueError as exc:
            print(f"cowtx install error: {exc}", file=sys.stderr)
            return 2
        action = "Uninstalled" if args.uninstall else "Installed"
        if not args.dry_run:
            for p in touched:
                print(f"{action}: {p}")
        return 0

    repo_root = Path(args.repo).resolve()
    tm = TransactionManager(repo_root)

    if args.command == "init":
        state_root = tm.init()
        print(f"Initialized cowtx state at {state_root}")
        return 0

    if args.command == "fork":
        receipt = tm.fork(agent_id=args.agent)
        if args.json:
            print(json.dumps(receipt.to_dict(), indent=2))
        else:
            print(
                f"{receipt.tx_id}  epoch={receipt.base_epoch}  "
                f"backend={receipt.backend}  clone_ms={receipt.clone_ms:.2f}  "
                f"path={receipt.fork_path}"
            )
        return 0

    if args.command == "diff":
        td = tm.diff(args.tx_id)
        if args.json:
            print(
                json.dumps(
                    {
                        "added": td.added,
                        "modified": td.modified,
                        "deleted": td.deleted,
                    },
                    indent=2,
                )
            )
        else:
            for p in td.added:
                print(f"A {p}")
            for p in td.modified:
                print(f"M {p}")
            for p in td.deleted:
                print(f"D {p}")
            if td.is_empty():
                print("(no changes)")
        return 0

    if args.command == "commit":
        globs = tuple(g.strip() for g in args.protect_globs.split(",") if g.strip())
        res = tm.commit(
            args.tx_id,
            verify_cmd=args.verify,
            merge_driver=args.merge_driver,
            protect_globs=globs,
            block_test_tampering=not args.allow_test_tampering,
            allow_harness_edit=args.allow_harness_edit,
            strict_base_tests=args.strict_base_tests,
            mutation_gate=args.mutation_gate,
            min_mutation_score=args.min_mutation_score,
            atomic_dir_swap=args.atomic_dir_swap,
            git_commit=args.git_commit,
        )
        if args.json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(f"{res.tx_id}: {res.status}")
            if res.new_epoch is not None:
                print(f"  new_epoch: {res.new_epoch}")
            if res.merged_files:
                print(f"  merged_files: {', '.join(res.merged_files)}")
            if res.conflict_files:
                print(f"  conflict_files: {', '.join(res.conflict_files)}")
            if res.policy_reason:
                print(f"  policy_reason: {res.policy_reason}")
            if res.verify_exit_code is not None:
                print(f"  verify_exit_code: {res.verify_exit_code}")
            if res.verify_output and res.status != "COMMITTED":
                print(res.verify_output)
        return 0 if res.status == "COMMITTED" else 1

    if args.command == "commit-batch":
        bres = commit_batch(
            tm,
            args.tx_ids,
            verify_cmd=args.verify,
            merge_driver=args.merge_driver,
            git_commit=args.git_commit,
        )
        if args.json:
            print(json.dumps(bres.to_dict(), indent=2))
        else:
            print(
                f"committed={len(bres.committed)}  failed={len(bres.failed)}  "
                f"verify_runs={bres.verify_runs}  bisections={bres.bisections}"
            )
        return 0 if not bres.failed else 1

    if args.command == "export-branch":
        branch, sha = tm.export_branch(args.tx_id, branch_name=args.branch)
        if args.json:
            print(json.dumps({"tx_id": args.tx_id, "branch": branch, "commit_sha": sha}, indent=2))
        else:
            print(f"Exported {args.tx_id} -> {branch} ({sha[:12]})")
        return 0

    if args.command == "abort":
        rec = tm.abort(args.tx_id)
        print(f"{rec.tx_id}: {rec.status}")
        return 0

    if args.command == "status":
        st = tm.status()
        if args.json:
            print(json.dumps(st, indent=2))
        else:
            print(f"repo_root: {st['repo_root']}")
            print(f"state_root: {st['state_root']}")
            print(f"current_epoch: {st['current_epoch']}")
            print(f"active_txs: {st['active_count']} / {st['total_transactions']}")
        return 0

    if args.command == "log":
        txs = tm.ledger.list_txs()
        if args.json:
            print(
                json.dumps(
                    [
                        {
                            "tx_id": tx.tx_id,
                            "agent_id": tx.agent_id,
                            "base_epoch": tx.base_epoch,
                            "status": tx.status,
                            "backend": tx.backend,
                            "clone_ms": tx.clone_ms,
                            "changed_files": tx.changed_files,
                            "conflict_files": tx.conflict_files,
                        }
                        for tx in txs
                    ],
                    indent=2,
                )
            )
        else:
            for tx in txs:
                print(
                    f"{tx.tx_id}  [{tx.status}]  agent={tx.agent_id}  "
                    f"epoch={tx.base_epoch}  clone_ms={tx.clone_ms:.2f}"
                )
        return 0

    if args.command == "gc":
        stats = tm.gc(keep_last_epochs=args.keep_last_epochs)
        print(
            f"Removed {stats['removed_forks']} fork(s) and "
            f"{stats['removed_snapshots']} snapshot(s)."
        )
        return 0

    if args.command == "mcp":
        run_stdio_server(
            repo_root,
            allow_caller_verify_cmd=args.allow_caller_verify_cmd,
        )
        return 0

    print(f"Unknown command: {args.command}", file=sys.stderr)
    return 2
