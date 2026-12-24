"""Pure-stdlib hardened stdio JSON-RPC 2.0 MCP server for cowtx."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, TextIO

from cowtx.cow import validate_identifier
from cowtx.tx import TransactionManager

PROTOCOL_VERSION = "2024-11-05"
MAX_LINE_BYTES = 10 * 1024 * 1024  # 10 MB per JSON-RPC request line

TOOLS: list[dict[str, Any]] = [
    {
        "name": "cowtx_fork",
        "description": "Fork an isolated OS Copy-on-Write workspace transaction.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": "Identifier for the coding agent.",
                    "default": "agent",
                }
            },
        },
    },
    {
        "name": "cowtx_diff",
        "description": "List files added, modified, or deleted in a transaction fork.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tx_id": {"type": "string", "description": "Transaction ID."}
            },
            "required": ["tx_id"],
        },
    },
    {
        "name": "cowtx_commit",
        "description": "Validate, 3-way merge, verify, and atomically commit a transaction.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tx_id": {"type": "string", "description": "Transaction ID."},
                "verify_cmd": {
                    "type": "string",
                    "description": (
                        "Verification command (disabled by default over MCP; configure "
                        "COWTX_VERIFY_CMD or .cowtx.json on the host instead)."
                    ),
                },
                "protect_globs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Glob patterns protected from modification or deletion.",
                },
                "strict_base_tests": {
                    "type": "boolean",
                    "description": "Run Tier 1 inverted base-test gate (untouched base tests vs agent src).",
                    "default": False,
                },
                "git_commit": {
                    "type": "boolean",
                    "description": "Create an index-safe Git commit with Cowtx-* trailers.",
                    "default": False,
                },
            },
            "required": ["tx_id"],
        },
    },
    {
        "name": "cowtx_abort",
        "description": "Abort an active transaction and remove its fork directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tx_id": {"type": "string", "description": "Transaction ID."}
            },
            "required": ["tx_id"],
        },
    },
    {
        "name": "cowtx_status",
        "description": "Return current MVCC epoch and active transaction metadata.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _load_trusted_verify_cmd(repo_root: Path) -> str | None:
    """Resolve trusted verification command from host env or repo-root ``.cowtx.json``."""
    env_cmd = os.environ.get("COWTX_VERIFY_CMD")
    if env_cmd:
        return env_cmd
    cfg = repo_root / ".cowtx.json"
    if cfg.is_file() and not cfg.is_symlink():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("verify_cmd"), str):
                return data["verify_cmd"]
        except (OSError, json.JSONDecodeError):
            return None
    return None


def _handle_tool_call(
    tm: TransactionManager,
    name: str,
    arguments: dict[str, Any],
    *,
    allow_caller_verify_cmd: bool = False,
) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise ValueError("Invalid params: arguments must be an object")

    if name == "cowtx_fork":
        agent_id = arguments.get("agent_id", "agent")
        if not isinstance(agent_id, str):
            raise ValueError("Invalid params: agent_id must be a string")
        validate_identifier(agent_id, "agent_id")
        receipt = tm.fork(agent_id=agent_id)
        return receipt.to_dict()

    if name == "cowtx_diff":
        tx_id = arguments.get("tx_id")
        if not isinstance(tx_id, str):
            raise ValueError("Invalid params: tx_id must be a string")
        validate_identifier(tx_id, "tx_id")
        td = tm.diff(tx_id)
        return {
            "added": td.added,
            "modified": td.modified,
            "deleted": td.deleted,
        }

    if name == "cowtx_commit":
        tx_id = arguments.get("tx_id")
        if not isinstance(tx_id, str):
            raise ValueError("Invalid params: tx_id must be a string")
        validate_identifier(tx_id, "tx_id")

        globs_raw = arguments.get("protect_globs", [])
        if not isinstance(globs_raw, list) or not all(isinstance(g, str) for g in globs_raw):
            raise ValueError("Invalid params: protect_globs must be an array of strings")
        strict_base = arguments.get("strict_base_tests", False)
        if not isinstance(strict_base, bool):
            raise ValueError("Invalid params: strict_base_tests must be a boolean")
        git_commit = arguments.get("git_commit", False)
        if not isinstance(git_commit, bool):
            raise ValueError("Invalid params: git_commit must be a boolean")

        caller_verify = arguments.get("verify_cmd")
        if caller_verify is not None:
            if not isinstance(caller_verify, str):
                raise ValueError("Invalid params: verify_cmd must be a string")
            if not allow_caller_verify_cmd:
                raise PermissionError(
                    "Caller-supplied verify_cmd is disabled over MCP for security. "
                    "Set COWTX_VERIFY_CMD, configure .cowtx.json, or start with "
                    "`cowtx mcp --allow-caller-verify-cmd`."
                )
            verify_cmd: str | None = caller_verify or None
        else:
            verify_cmd = _load_trusted_verify_cmd(tm.repo_root)

        res = tm.commit(
            tx_id,
            verify_cmd=verify_cmd,
            protect_globs=tuple(globs_raw),
            strict_base_tests=strict_base,
            git_commit=git_commit,
        )
        return res.to_dict()

    if name == "cowtx_abort":
        tx_id = arguments.get("tx_id")
        if not isinstance(tx_id, str):
            raise ValueError("Invalid params: tx_id must be a string")
        validate_identifier(tx_id, "tx_id")
        rec = tm.abort(tx_id)
        return {"tx_id": rec.tx_id, "status": rec.status}

    if name == "cowtx_status":
        return tm.status()

    raise ValueError(f"Unknown tool: {name}")


def handle_request(
    tm: TransactionManager,
    msg: dict[str, Any],
    *,
    allow_caller_verify_cmd: bool = False,
) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 request and return the response dict (or None)."""
    if not isinstance(msg, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request"},
        }

    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params")

    # Notifications have no id and require no response.
    if msg_id is None:
        return None

    if not isinstance(method, str):
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32600, "message": "Invalid Request: missing method"},
        }

    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32602, "message": "Invalid params: expected object"},
        }

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "cowtx", "version": "0.3.0"},
            },
        }

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": TOOLS},
        }

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Invalid params"},
            }
        try:
            payload = _handle_tool_call(
                tm,
                tool_name,
                arguments,
                allow_caller_verify_cmd=allow_caller_verify_cmd,
            )
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload)}],
                    "isError": False,
                },
            }
        except (ValueError, PermissionError, KeyError) as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            }
        except Exception:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": "Internal cowtx MCP error"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_stdio_server(
    repo_root: Path,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    *,
    allow_caller_verify_cmd: bool = False,
) -> None:
    """Serve MCP requests line-by-line over stdio with bounded line size."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    tm = TransactionManager(repo_root)

    for line in in_stream:
        if len(line.encode("utf-8", errors="replace")) > MAX_LINE_BYTES:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Request line exceeds 10 MB limit"},
            }
            out_stream.write(json.dumps(err_resp) + "\n")
            out_stream.flush()
            continue

        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
            out_stream.write(json.dumps(err_resp) + "\n")
            out_stream.flush()
            continue

        resp = handle_request(
            tm,
            msg,
            allow_caller_verify_cmd=allow_caller_verify_cmd,
        )
        if resp is not None:
            out_stream.write(json.dumps(resp) + "\n")
            out_stream.flush()
