"""Hermes-tools-as-MCP server for the codex_app_server runtime.

Codex owns the loop and tool list there, so a curated subset of Hermes tools is
exposed over stdio MCP; codex registers it via ``~/.codex/config.toml
[mcp_servers.hermes-tools]``. Run: ``python -m agent.transports.hermes_tools_mcp_server``.
"""

from __future__ import annotations

# First, like every entry point: stdio, import-path and environ-lifetime fixes (hermes_bootstrap).
# Only as ``python -m``: codex_runtime & co. import this module for a constant, and the
# bootstrap's scratch/TMPDIR exports must not fire in those library importers.
if __name__ == "__main__":
    try:
        import hermes_bootstrap
    except ModuleNotFoundError:
        pass  # a partial ``hermes update`` can leave the bootstrap unregistered

import inspect
import json
import logging
import os
import sys
from typing import Any, Optional

logger = logging.getLogger(__name__)

# The ``[mcp_servers.<name>]`` key under which the runtime migration registers this server. Every
# codex-side reference to it (worker ``-c mcp_servers.<name>.env.*`` overrides, elicitation
# auto-accept, display-name stripping) must use this constant: a drifted name materialises a
# second env-only entry that codex rejects at bootstrap ("invalid transport").
HERMES_TOOLS_MCP_SERVER_NAME = "hermes-tools"

# JSON Schema type -> Python type mapping for signature generation
_JSON_TO_PY = {"string": str, "integer": int, "number": float, "boolean": bool, "array": list, "object": dict}


def _signature_from_schema(schema: dict | None) -> tuple[inspect.Signature, dict[str, type]]:
    """KEYWORD_ONLY signature + annotations from a JSON schema (optional params default to None)."""
    props = (schema or {}).get("properties") or {}
    required = set((schema or {}).get("required") or [])
    params, annots = [], {}
    for pname, pspec in props.items():
        if pname.startswith("_"):
            continue
        py = _JSON_TO_PY.get((pspec or {}).get("type"), Any)
        ann, default = (py, inspect.Parameter.empty) if pname in required else (Optional[py], None)
        annots[pname] = ann
        params.append(inspect.Parameter(pname, inspect.Parameter.KEYWORD_ONLY, annotation=ann, default=default))
    return inspect.Signature(params, return_annotation=str), annots


# Each name MUST match a registered Hermes tool ``model_tools.handle_function_call()`` can dispatch.
# NOT exposed: terminal/file/search/process/clarify (codex built-ins + its own approval UI);
# delegate_task/memory/session_search/todo (need the running AIAgent context).
EXPOSED_TOOLS: tuple[str, ...] = (
    "web_search", "web_extract",
    "browser_navigate", "browser_click", "browser_type", "browser_press", "browser_snapshot", "browser_scroll",
    "browser_back", "browser_get_images", "browser_console", "browser_vision",
    "vision_analyze", "image_generate", "skill_view", "skills_list", "text_to_speech",
    # Kanban handoff tools: stateless (read HERMES_KANBAN_TASK, write kanban.db).
    # Without them a codex-runtime worker can't report completion and hangs.
    "kanban_complete", "kanban_block", "kanban_schedule", "kanban_request_review",
    "kanban_request_changes", "kanban_comment",
    "kanban_heartbeat", "kanban_show", "kanban_list",
    # Orchestrator-only (the kanban tool gates them on HERMES_KANBAN_TASK unset).
    "kanban_create", "kanban_unblock", "kanban_link",
)

WORKER_REQUIRED_TOOLS = frozenset({
    "kanban_show", "kanban_heartbeat", "kanban_comment", "kanban_request_review",
    "kanban_request_changes", "kanban_complete", "kanban_block", "kanban_publication_intent", "kanban_commit",
})
_WORKER_KANBAN_TOOLS = frozenset({
    "kanban_show", "kanban_heartbeat", "kanban_comment", "kanban_request_review",
    "kanban_complete", "kanban_block", "kanban_schedule", "kanban_request_changes",
})
_ORCHESTRATOR_KANBAN_TOOLS = frozenset({
    "kanban_show", "kanban_list", "kanban_comment", "kanban_create", "kanban_unblock", "kanban_link",
})


def _worker_call_guard(args: dict[str, Any], *, conn=None, allow_comment_target=False) -> str:
    """Check current native claim before each MCP operation, including reads."""
    import sqlite3
    import time
    from contextlib import closing
    from pathlib import Path
    from hermes_cli.kanban_db import _to_epoch

    task_id = os.environ.get("HERMES_KANBAN_TASK", "")
    lock = os.environ.get("HERMES_KANBAN_CLAIM_LOCK", "")
    try:
        run_id = int(os.environ.get("HERMES_KANBAN_RUN_ID", ""))
    except ValueError:
        run_id = 0
    if (not task_id or not lock or run_id < 1
            or (not allow_comment_target and args.get("task_id", task_id) != task_id)):
        raise ValueError("worker MCP operation requires its exact Task, Run and Claim")
    if args.get("board") not in (None, os.environ.get("HERMES_KANBAN_BOARD")):
        raise ValueError("worker MCP operation cannot select another Board")
    def verify(conn):
        row = conn.execute(
            "SELECT t.status,t.current_run_id,t.claim_lock,r.status,r.claim_lock,t.claim_expires "
            "FROM tasks t JOIN task_runs r ON r.id=t.current_run_id AND r.task_id=t.id WHERE t.id=?",
            (task_id,),
        ).fetchone()
        try:
            expires = _to_epoch(row[5]) if row else None
        except (TypeError, ValueError, OverflowError):
            expires = None
        if (not row or tuple(row[:5]) != ("running", run_id, lock, "running", lock)
                or expires is None or expires <= int(time.time())):
            raise ValueError("worker MCP claim is no longer current")
    if conn is not None:
        verify(conn)
    else:
        board = Path(os.environ["HERMES_KANBAN_DB"]).resolve(strict=True)
        with closing(sqlite3.connect(board.as_uri() + "?mode=ro", uri=True)) as current:
            verify(current)
    return task_id


def _worker_comment(args: dict[str, Any]) -> str:
    """Bind the comment's native write to the still-current claim atomically."""
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    from tools.kanban_tools import _persisted_identity, _redact, _require_text

    body = _redact(_require_text(args, "body"))
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        own_task = _worker_call_guard(args, conn=conn, allow_comment_target=True)
        task_id = args.get("task_id") or own_task
        comment_id = kb.add_comment(conn, task_id, author=_persisted_identity(), body=body)
    return json.dumps({"task_id": task_id, "comment_id": comment_id})


def _build_server() -> Any:
    """Create the MCP server with Hermes tools attached (lazy imports: importable without ``mcp``)."""
    try:
        # mcp 2.0 renamed `mcp.server.fastmcp` to `mcp.server.MCPServer` (same surface).
        from mcp.server import MCPServer
    except ImportError as exc:  # pragma: no cover - install hint
        raise ImportError(f"hermes-tools MCP server requires the 'mcp' package: {exc}") from exc

    from model_tools import get_tool_definitions, handle_function_call

    mcp = MCPServer(
        HERMES_TOOLS_MCP_SERVER_NAME,
        instructions=(
            "Hermes Agent's tool surface, exposed for use inside a Codex "
            "session. Use these for capabilities Codex's built-in toolset "
            "doesn't cover: web search/extract, browser automation, "
            "subagent delegation, vision, image generation, persistent "
            "memory, skills, and cross-session search."
        ),
    )

    # Authoritative Hermes schemas so MCP clients see the same parameter docs the model does.
    all_defs = {
        td["function"]["name"]: td["function"]
        for td in (get_tool_definitions(quiet_mode=True, skip_tool_search_assembly=True) or [])
        if isinstance(td, dict) and td.get("type") == "function"
    }

    def _make_handler(tool_name: str, schema: dict | None, description: str):
        # The SDK derives the input schema from the callable's signature, so synthesize it from the JSON Schema.
        sig, annots = _signature_from_schema(schema)

        def _dispatch(**kwargs: Any) -> str:
            try:
                # Drop None so unset optionals aren't forwarded to the handler.
                args = {k: v for k, v in kwargs.items() if v is not None}
                if owned and tool_name.startswith("kanban_"):
                    if tool_name == "kanban_comment":
                        return _worker_comment(args)
                    _worker_call_guard(args)
                return handle_function_call(tool_name, args)
            except Exception as exc:
                logger.exception("tool %s raised", tool_name)
                return json.dumps({"error": str(exc), "tool": tool_name})

        _dispatch.__name__ = tool_name
        _dispatch.__doc__ = description
        _dispatch.__signature__ = sig
        _dispatch.__annotations__ = {**annots, "return": str}
        return _dispatch

    from agent.delegation_context import is_dispatcher_owned_worker_context

    owned = os.environ.get("HERMES_KANBAN_TASK", "") != "" and is_dispatcher_owned_worker_context()
    if owned:
        # Local identity/commit probes must never lazily fetch missing objects.
        os.environ["GIT_NO_LAZY_FETCH"] = "1"
    if owned and any(not os.environ.get(key) for key in (
        "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK", "HERMES_KANBAN_DB",
    )):
        raise RuntimeError("worker MCP requires the exact Task, Run, Claim and Board")
    if owned:
        _worker_call_guard({})
    exposed_count = 0
    exposed = set()
    for name in EXPOSED_TOOLS:
        if owned and name not in _WORKER_KANBAN_TOOLS:
            continue
        if name.startswith("kanban_") and name not in (
            _WORKER_KANBAN_TOOLS if owned else _ORCHESTRATOR_KANBAN_TOOLS
        ):
            continue
        spec = all_defs.get(name)
        if spec is None:
            logger.debug("skipping %s — not registered in this Hermes process", name)
            continue
        description = spec.get("description") or f"Hermes {name} tool"
        params_schema = spec.get("parameters") or {"type": "object", "properties": {}}
        try:
            mcp.add_tool(_make_handler(name, params_schema, description), name=name, description=description)
        except TypeError:
            # Older mcp SDK: decorator-style registration; __signature__ still drives schema.
            mcp.tool(name=name, description=description)(_make_handler(name, params_schema, description))
        exposed_count += 1
        exposed.add(name)

    if owned:
        from agent.transports.kanban_publication_mcp import publication_intent
        from agent.transports.kanban_worker_commit import commit_worktree

        for tool, name in ((publication_intent, "kanban_publication_intent"),
                           (commit_worktree, "kanban_commit")):
            try:
                mcp.add_tool(tool, name=name)
            except (AttributeError, TypeError):
                mcp.tool(name=name)(tool)
            exposed.add(name)
        missing = WORKER_REQUIRED_TOOLS - exposed
        if missing:
            raise RuntimeError(f"worker MCP missing required coordination tools: {sorted(missing)}")

    logger.info("hermes-tools MCP server registered %d/%d tools", exposed_count, len(EXPOSED_TOOLS))
    return mcp


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point for `python -m agent.transports.hermes_tools_mcp_server`."""
    argv = argv or sys.argv[1:]
    verbose = "--verbose" in argv or "-v" in argv
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        stream=sys.stderr,  # MCP uses stdio for protocol — logs MUST go to stderr
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    # Keep Hermes' own banners off stdout (the MCP wire).
    os.environ.setdefault("HERMES_QUIET", "1")
    os.environ.setdefault("HERMES_REDACT_SECRETS", "true")

    try:
        server = _build_server()
    except ImportError as exc:
        sys.stderr.write(f"hermes-tools MCP server cannot start: {exc}\n")
        return 2
    try:
        server.run()  # defaults to stdio transport, which codex spawns us on
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logger.exception("hermes-tools MCP server crashed")
        sys.stderr.write(f"hermes-tools MCP server error: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
