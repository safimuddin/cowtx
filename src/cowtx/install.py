"""One-command idempotent drop-in installer for Claude Code, Codex, and Cursor."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

BEGIN_MARKER = "# BEGIN cowtx-managed"
END_MARKER = "# END cowtx-managed"


def _resolve_cowtx_command(project_root: Path | None = None) -> tuple[str, list[str], str]:
    """Return ``(exe, base_args, shell_prefix)`` for invoking ``cowtx``.

    Refuses relative paths and executables located inside ``project_root``.
    """
    exe = shutil.which("cowtx")
    if exe:
        resolved = Path(exe).resolve()
        in_project = (
            project_root is not None
            and resolved.is_relative_to(project_root.resolve())
        )
        if os.path.isabs(exe) and not in_project:
            return str(resolved), ["mcp"], str(resolved)
    py = str(Path(sys.executable).resolve())
    return py, ["-m", "cowtx", "mcp"], f"{py} -m cowtx"


def _atomic_write_text(path: Path, content: str, *, validator=None) -> None:
    """Validate rendered config and atomically promote via sibling temp file + ``os.replace``."""
    if validator is not None:
        validator(content)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".cowtx-cfg-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(content)
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _load_json(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    return json.loads(raw)


def _write_json(path: Path, data: dict[str, object], dry_run: bool) -> None:
    rendered = json.dumps(data, indent=2) + "\n"
    if dry_run:
        print(f"[dry-run] write {path}\n{rendered}")
        return
    _atomic_write_text(path, rendered, validator=json.loads)


def _hook_entry_matches(entry: object, suffix: str) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    for h in hooks:
        if isinstance(h, dict) and str(h.get("command", "")).endswith(suffix):
            return True
    return False


def _install_claude(
    *,
    project_root: Path,
    global_scope: bool,
    dry_run: bool,
    uninstall: bool,
) -> list[Path]:
    exe, mcp_args, shell_prefix = _resolve_cowtx_command(project_root)
    if global_scope:
        settings_path = Path.home() / ".claude" / "settings.json"
        mcp_path = Path.home() / ".claude.json"
    else:
        settings_path = project_root / ".claude" / "settings.json"
        mcp_path = project_root / ".mcp.json"

    # Update settings.json hooks.
    settings = _load_json(settings_path)
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}

    hook_specs = [
        ("WorktreeCreate", "hook claude-worktree-create"),
        ("WorktreeRemove", "hook claude-worktree-remove"),
    ]
    for event_name, suffix in hook_specs:
        existing = hooks.get(event_name)
        entries = list(existing) if isinstance(existing, list) else []
        filtered = [e for e in entries if not _hook_entry_matches(e, suffix)]
        if uninstall:
            if filtered:
                hooks[event_name] = filtered
            else:
                hooks.pop(event_name, None)
        else:
            filtered.append(
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{shell_prefix} {suffix}",
                        }
                    ]
                }
            )
            hooks[event_name] = filtered

    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)
    _write_json(settings_path, settings, dry_run)

    # Update .mcp.json / ~/.claude.json mcpServers.
    mcp_data = _load_json(mcp_path)
    servers = mcp_data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    if uninstall:
        servers.pop("cowtx", None)
    else:
        servers["cowtx"] = {"command": exe, "args": mcp_args}
    if servers:
        mcp_data["mcpServers"] = servers
    else:
        mcp_data.pop("mcpServers", None)
    _write_json(mcp_path, mcp_data, dry_run)

    return [settings_path, mcp_path]


def _install_codex(
    *,
    project_root: Path,
    global_scope: bool,
    dry_run: bool,
    uninstall: bool,
) -> list[Path]:
    exe, mcp_args, _ = _resolve_cowtx_command()
    toml_path = (
        Path.home() / ".codex" / "config.toml"
        if global_scope
        else project_root / ".codex" / "config.toml"
    )
    existing = toml_path.read_text(encoding="utf-8") if toml_path.is_file() else ""
    pattern = re.compile(
        rf"\n*{re.escape(BEGIN_MARKER)}.*?{re.escape(END_MARKER)}\n*",
        flags=re.DOTALL,
    )
    cleaned = pattern.sub("\n", existing).strip()

    if uninstall:
        new_content = (cleaned + "\n") if cleaned else ""
    else:
        args_toml = ", ".join(json.dumps(a) for a in mcp_args)
        block = (
            f"{BEGIN_MARKER}\n"
            f"[mcp_servers.cowtx]\n"
            f"command = {json.dumps(exe)}\n"
            f"args = [{args_toml}]\n"
            f"startup_timeout_sec = 10\n"
            f"tool_timeout_sec = 300\n"
            f"{END_MARKER}\n"
        )
        new_content = f"{cleaned}\n\n{block}" if cleaned else block

    if dry_run:
        print(f"[dry-run] write {toml_path}\n{new_content}")
    else:
        _atomic_write_text(toml_path, new_content, validator=tomllib.loads)
    return [toml_path]


def _install_cursor(
    *,
    project_root: Path,
    global_scope: bool,
    dry_run: bool,
    uninstall: bool,
) -> list[Path]:
    exe, mcp_args, _ = _resolve_cowtx_command()
    mcp_path = (
        Path.home() / ".cursor" / "mcp.json"
        if global_scope
        else project_root / ".cursor" / "mcp.json"
    )
    mcp_data = _load_json(mcp_path)
    servers = mcp_data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    if uninstall:
        servers.pop("cowtx", None)
    else:
        servers["cowtx"] = {"command": exe, "args": mcp_args}
    if servers:
        mcp_data["mcpServers"] = servers
    else:
        mcp_data.pop("mcpServers", None)
    _write_json(mcp_path, mcp_data, dry_run)
    return [mcp_path]


def run_install(
    *,
    project_root: Path,
    claude: bool = False,
    codex: bool = False,
    cursor: bool = False,
    all_targets: bool = False,
    global_scope: bool = False,
    dry_run: bool = False,
    uninstall: bool = False,
) -> list[Path]:
    """Install or uninstall cowtx hooks/MCP configs for selected agents."""
    if all_targets:
        claude = codex = cursor = True
    if not (claude or codex or cursor):
        raise ValueError("Specify at least one target: --claude, --codex, --cursor, or --all")

    touched: list[Path] = []
    if claude:
        touched.extend(
            _install_claude(
                project_root=project_root,
                global_scope=global_scope,
                dry_run=dry_run,
                uninstall=uninstall,
            )
        )
    if codex:
        touched.extend(
            _install_codex(
                project_root=project_root,
                global_scope=global_scope,
                dry_run=dry_run,
                uninstall=uninstall,
            )
        )
    if cursor:
        touched.extend(
            _install_cursor(
                project_root=project_root,
                global_scope=global_scope,
                dry_run=dry_run,
                uninstall=uninstall,
            )
        )
    return touched
