# cowtx

Run multiple coding agents on the same local Git repo without stepping on each other's files.

`git worktree` isolates tracked files, which is fine until you also need your uncommitted edits, `.env`, and a 25,000-file `node_modules/` folder. `cowtx` clones your working tree using OS Copy-on-Write (`clonefile` on macOS, `cp --reflink=always` on Linux), merges concurrent changes on a staged copy, runs your tests before touching your real workspace, and blocks commits where an agent weakened or bypassed the test suite.

It's pure Python 3.12+ stdlib with no runtime dependencies and no background daemon.

## Install

```bash
uvx cowtx install --claude   # Claude Code WorktreeCreate/WorktreeRemove hooks + MCP
uvx cowtx install --codex    # Codex MCP server (tool_timeout_sec = 300)
uvx cowtx install --cursor   # Cursor MCP server
```

Add `--global` for user-wide config or `--dry-run` to preview changes first. To remove it later, pass `--uninstall`.

Once `--claude` is installed, `claude --worktree` and parallel subagents use `cowtx` automatically. Existing `.worktreeinclude` files are picked up alongside `.env`, `.env.local`, and `.cowtxinclude`.

## Commands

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

If a transaction fails verification or conflicts, your real workspace stays untouched. Run `cowtx export-branch <tx_id>` to pull its changes onto a Git branch so you can inspect or fix them without losing work.

## Benchmarks

All numbers below were measured directly on real tooling (macOS arm64 APFS, Linux 7.2 aarch64 Btrfs VM, and `mergiraf 0.20.0`). Scripts and raw JSON live in `examples/`.

**Spawning 4 parallel workspaces (25,000-file `node_modules/`, 200 `.ts` files, `.env`):**

| Metric | cowtx (APFS `clonefile`) | `git worktree` + copy |
| --- | --- | --- |
| Total time (4 workspaces) | **1.11 s** | 16.35 s |
| Average per workspace | **276 ms** | 4.09 s |
| Real disk used (`df -k` delta) | **~29 MB** | full copy |
| Logical size (`du -sk` sum) | ~394 MB | ~394 MB |
| Speedup | **14.8x** | 1.0x |

On Linux Btrfs (`cp -a --reflink=always`), the same 4 forks took 1.26 s total (265 ms median) with `0.00B` exclusive disk usage per fork via `btrfs filesystem du -s`. On `ext4`, `cowtx` falls back to a standard copy if unprivileged OverlayFS isn't available.

**3-way merge (`mergiraf 0.20.0` vs `git merge-file`, 24 cases across Python, TS, Rust):**

| Metric | `git merge-file` | `mergiraf 0.20.0` | `cowtx` (`mergiraf` + `--verify`) |
| --- | --- | --- | --- |
| False-positive conflicts (of 16) | 12 | 4 | 4 |
| Silent semantic breaks (of 8) | — | 8 / 8 (clean exit 0) | **0 / 8 escaped** |
| Latency (median / p95) | 9.4 ms / 10.2 ms | 22.1 ms / 40.7 ms | — |

`mergiraf` cuts false conflicts by 3x, but it won't catch cross-file signature changes or behavioral breaks. Running `--verify` on the merged staging tree caught all 8/8 before anything hit the host repo.

**Multi-agent commit scaling (250 ms simulated test suite per verify):**

| Agents | Decoupled 3-epoch (ms) | `SQLITE_BUSY` | Retries | `commit-batch` (ms) | Verify runs | Batch speedup |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 310.6 | 0 | 0 | 307.7 | 1 | 1.0x |
| 2 | 639.8 | 0 | 1 | 347.8 | 1 | 1.8x |
| 4 | 1,399.5 | 0 | 6 | 418.5 | 1 | 3.3x |
| 8 | 3,278.5 | 0 | 28 | 555.5 | 1 | **5.9x** |

## How it works

- State lives outside your repo on the same volume (`~/.cache/cowtx.noindex/<hash>/` on macOS to stay out of Spotlight, `~/.cache/cowtx/<hash>/` on Linux, or a sibling `.cowtx-state-*` folder if `~/.cache` is on another volume). On macOS it also sets the Time Machine exclusion xattr directly so `init` doesn't stall on `tmutil`.
- `commit` uses a 3-epoch optimistic protocol over SQLite WAL + `fcntl.flock`. Locks are only held for milliseconds while reading/advancing the epoch; staging, merging, and `--verify` run lock-free so concurrent agents never hit `database is locked`.
- Before promoting files, `cowtx` checks if you edited your real workspace while the agent was running. Your changes to other files are kept, and edits to the same file trigger a safe conflict instead of overwriting your work.
- Test-tampering checks run in layers: Tier 1 runs untouched base tests against the agent's new code (`--strict-base-tests`), Tier 2 blocks edits to `conftest.py`, `pytest.ini`, `[tool.pytest.*]`, `package.json` test scripts, and deleted test files, and the AST check allows valid `@pytest.mark.parametrize` refactors. Tier 3 (`--mutation-gate`) runs diff-scoped Python AST mutation testing.
- `--git-commit` uses Git plumbing with a temporary `GIT_INDEX_FILE` and `git update-ref` CAS so anything you already staged in `.git/index` stays untouched.

## Development

```bash
uv run pytest -v
uv build
uv run python examples/bench_real_projects.py
uv run python examples/bench_mergiraf_afn.py
uv run python examples/stress_messy_monorepo.py
```

MIT License
