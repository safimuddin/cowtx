# `cowtx` v0.3

**Zero-daemon Copy-on-Write transactional workspace & semantic merge gate for parallel coding agents.**

Run multiple coding agents (Claude Code, Codex, Cursor, custom loops) on the same live Git repo—cloning dirty edits, `.env`, `.worktreeinclude` files, and `node_modules/` / `.venv/` / `target/` in milliseconds via OS Copy-on-Write, merging concurrent forks with 3-way merge + combined-tree verification, and blocking test tampering before touching your real workspace.

- **Zero external runtime dependencies** (Python 3.12+ standard library only).
- **Native OS CoW:** macOS APFS `clonefile(2)` (`CLONE_NOFOLLOW`, `.noindex`, Time Machine exclusion), Linux `cp -a --reflink=always` / `FICLONE` / opt-in rootless OverlayFS.
- **3-epoch decoupled optimistic MVCC:** Zero `SQLITE_BUSY` errors while long test suites run; pre-promotion human-edit TOCTOU drift check preserves unsaved editor edits.
- **Anti-test-tampering gates:** Tier 1 inverted base-test execution (`--strict-base-tests`), Tier 2 harness config guard, `@pytest.mark.parametrize`-aware AST check, and Tier 3 diff-scoped Python AST mutation testing (`--mutation-gate`).
- **Local Bors batching merge queue:** `cowtx commit-batch` with $O(E \log N)$ batch-then-bisect.

## Quickstart (One-Command Drop-In Install)

```bash
# Install hooks & MCP server automatically (project scope; add --global for user scope)
uvx cowtx install --claude
uvx cowtx install --codex
uvx cowtx install --cursor
uvx cowtx install --all --dry-run
```

For Claude Code, `--claude` wires `WorktreeCreate` / `WorktreeRemove` hooks so `claude --worktree` and parallel subagents transparently use `cowtx` CoW workspaces. Existing `.worktreeinclude` files are honored automatically alongside `.env`, `.env.local`, and `.cowtxinclude`.

## CLI Overview

```bash
cowtx init [--repo .]
cowtx fork [--agent NAME] [--json]
cowtx diff <tx_id> [--json]
cowtx commit <tx_id> [--verify "pytest -q"] [--strict-base-tests] [--mutation-gate] [--git-commit] [--json]
cowtx commit-batch <tx_1> <tx_2> ... [--verify "pytest -q"] [--git-commit] [--json]
cowtx export-branch <tx_id> [--branch NAME] [--json]
cowtx abort <tx_id>
cowtx status | log | gc
cowtx mcp [--repo .]
```

## Verified Benchmarks (macOS arm64, APFS `clonefile(2)`)

**25,000-file `node_modules/` monorepo + 200 tracked `.ts` files (4 parallel agents):**

| Metric | `cowtx` (`apfs_clonefile`) | `git worktree` + copy |
| --- | --- | --- |
| 4 parallel workspaces (total) | **1,105.84 ms** | 16,348.76 ms |
| Avg per workspace | **276.46 ms** | 4,087.19 ms |
| Physical `df -k` delta | **~28.9 MB** (`29,624 KB`) | full copy |
| Logical `du -sk` sum | `403,888 KB` (~394 MB) | `403,248 KB` (~394 MB) |
| **Speedup** | **14.78× faster** | 1.00× |

**Multi-agent commit scaling (250 ms simulated test suite per `--verify`):**

| Agents ($N$) | Decoupled 3-Epoch (ms) | `SQLITE_BUSY` | Retries | Bors Batch (ms) | Verify Runs | **Batch Speedup** |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 310.6 | **0** | 0 | 307.7 | 1 | **1.01×** |
| 2 | 639.8 | **0** | 1 | 347.8 | 1 | **1.84×** |
| 4 | 1,399.5 | **0** | 6 | 418.5 | 1 | **3.34×** |
| 8 | 3,278.5 | **0** | 28 | 555.5 | 1 | **5.90×** |

**Real `mergiraf 0.20.0` vs. `git merge-file` + `--verify` (24 pairs across Python, TypeScript, Rust):**

| Metric | `git merge-file` | `mergiraf 0.20.0` | `cowtx` (`mergiraf` + `--verify`) |
| --- | --- | --- | --- |
| Structural false-positive conflicts (of 16) | 12 | **4** (**3× fewer**) | 4 |
| Silent semantic aFNs (of 8) | — | 8 / 8 (exit 0, broken code) | **0 / 8 (0.0% escaped)** |
| Merge latency (median / p95) | 9.37 ms / 10.20 ms | 22.14 ms / 40.66 ms | — |

**Linux Btrfs (`cp -a --reflink=always`, 25,000-file `node_modules/`, Linux 7.2 VM):** `1,256.12 ms` total for 4 parallel forks (`265.13 ms` median), **`Exclusive: 0.00B`** per fork via `btrfs filesystem du -s`.

## Architecture & Engineering Notes

- **Same-volume state root:** Stored outside the repo tree (`~/.cache/cowtx.noindex/<sha16>/` on macOS, `~/.cache/cowtx/<sha16>/` on Linux, or sibling `.cowtx-state-*` on cross-volume repos).
- **Zero-daemon SQLite WAL + `flock`:** Epoch 1 & Epoch 3 hold locks only for milliseconds; staging, 3-way merge, and `--verify` execute completely lock-free in Epoch 2.
- **Racy-git safe stat diff:** `git status --porcelain=v2 -z` fast path avoids walking `node_modules/`; same-size files with `mtime_ns >= snapshot_mtime_ns` always verify via SHA-256.
- **Index-safe `--git-commit`:** Uses Git plumbing (`GIT_INDEX_FILE`, `git commit-tree`, `git interpret-trailers`, `git update-ref` CAS) so human-staged files in `.git/index` stay untouched.

## Development

```bash
uv run pytest -v
uv build
uv run python examples/bench_real_projects.py
uv run python examples/bench_mergiraf_afn.py   # requires: brew install mergiraf
```

License: MIT
