"""Pure-stdlib stdio JSON-RPC 2.0 MCP server for cowtx."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from cowtx.tx import TransactionManager

PROTOCOL_VERSION = "2024-11-05"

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
                    "description": "Optional verification command executed in the merged staging tree.",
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


def _handle_tool_call(
    tm: TransactionManager,
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    if name == "cowtx_fork":
        receipt = tm.fork(agent_id=str(arguments.get("agent_id", "agent")))
        return receipt.to_dict()

    if name == "cowtx_diff":
        td = tm.diff(str(arguments["tx_id"]))
        return {
            "added": td.added,
            "modified": td.modified,
            "deleted": td.deleted,
        }

    if name == "cowtx_commit":
        globs_raw = arguments.get("protect_globs") or []
        globs = tuple(str(g) for g in globs_raw)
        verify_cmd = arguments.get("verify_cmd")
        res = tm.commit(
            str(arguments["tx_id"]),
            verify_cmd=str(verify_cmd) if verify_cmd else None,
            protect_globs=globs,
            strict_base_tests=bool(arguments.get("strict_base_tests", False)),
            git_commit=bool(arguments.get("git_commit", False)),
        )
        return res.to_dict()

    if name == "cowtx_abort":
        rec = tm.abort(str(arguments["tx_id"]))
        return {"tx_id": rec.tx_id, "status": rec.status}

    if name == "cowtx_status":
        return tm.status()

    raise ValueError(f"Unknown tool: {name}")


def handle_request(tm: TransactionManager, msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 request and return the response dict (or None for notifications)."""
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no id and require no response.
    if msg_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "cowtx", "version": "0.1.0"},
            },
        }

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": TOOLS},
        }

    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        try:
            payload = _handle_tool_call(tm, tool_name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(payload),
                        }
                    ],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {
            "code": -32601,
            "message": f"Method not found: {method}",
        },
    }


def run_stdio_server(
    repo_root: Path,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> None:
    """Serve MCP requests line-by-line over stdio."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    tm = TransactionManager(repo_root)

    for line in in_stream:
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            out_stream.write(json.dumps(err_resp) + "\n")
            out_stream.flush()
            continue

        resp = handle_request(tm, msg)
        if resp is not None:
            out_stream.write(json.dumps(resp) + "\n")
            out_stream.flush()
