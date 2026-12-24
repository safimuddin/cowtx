# Security Policy & Known Boundaries

`cowtx` is a local, zero-daemon Copy-on-Write workspace manager and merge gate for parallel coding agents.

## Built-In Security Controls

- **Strict identifier & path containment:** `tx_id` and `agent_id` must match `^[a-zA-Z0-9_-]{1,64}$`. Relative paths reject `..`, leading `/`, and NUL bytes. Symlinks resolving outside the workspace root are rejected at commit time (`POLICY_REJECTED`). `abort()` and `gc()` verify non-symlink containment inside `forks/` before `shutil.rmtree()`.
- **Local secret protection:** State root and subdirectories are created with mode `0o700`. `ledger.db` (`-wal`, `-shm`) and `commit.lock` use mode `0o600`. `commit.lock` is opened with `O_NOFOLLOW`. `state_root` is never allowed inside `repo_root`.
- **MCP command safety:** `cowtx mcp` refuses caller-supplied `verify_cmd` strings by default to prevent prompt-injected RCE. Configure trusted verification commands via `COWTX_VERIFY_CMD` or repo-root `.cowtx.json`, or explicitly opt in with `cowtx mcp --allow-caller-verify-cmd`.
- **Hardened subprocess & FFI calls:** Internal subprocess calls use `shell=False` and `--` separators where supported. `ctypes` bindings (`clonefile`, `renamex_np`, `renameat2`) declare explicit `argtypes`, `restype`, and `use_errno=True`. OverlayFS rejects paths containing `,` or `:`.
- **Anti-tampering gates:** Tier 2 blocks modifications/additions to `**/conftest.py`, `sitecustomize.py`, `usercustomize.py`, `*.pth`, `pytest.ini`, `setup.cfg`, `tox.ini`, `jest.config.*`, `vitest.config.*`, `pyproject.toml` `[tool.pytest.*]`, `package.json` `scripts.test`, `Cargo.toml` test/dev-dependency sections, and `.github/workflows/*`. Tier 1 strips `PYTEST_ADDOPTS` and `PYTHONSTARTUP`.
- **Atomic installer writes:** `cowtx install` validates rendered JSON/TOML before atomic `os.replace()` and never emits relative or repo-local executables.

## Out-of-Scope Caveats

- **`cowtx` is not an OS process/network sandbox.** A malicious command executed by `--verify` or an agent running directly in a fork still runs with your user account's OS permissions and network access. Pair `cowtx` with a container, VM, or OS sandbox when running untrusted code.
- **`cowtx mcp --allow-caller-verify-cmd`** intentionally trusts the MCP caller with shell execution and should only be enabled in isolated environments.
- **`--atomic-dir-swap`** is intended only for headless CI/evaluation sandboxes; interactive shells and `inotify` watchers retain the pre-swap directory inode.
