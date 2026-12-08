"""Tests for the hermes-tools-as-MCP server module surface.

We don't run a live MCP session in unit tests — that requires the codex
subprocess + client + an event loop. These tests pin the static
contract: the module imports, the EXPOSED_TOOLS list is sane, and the
build helper assembles a server when the SDK is present.
"""

from __future__ import annotations

import inspect
import pytest

from agent.transports.hermes_tools_mcp_server import (
    _signature_from_schema,
)


class TestSignatureFromSchema:
    """Test the JSON Schema -> Python signature conversion."""

    def test_simple_required_string_param(self):
        """A required string param becomes str with no default."""
        schema = {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        }
        sig, annots = _signature_from_schema(schema)

        assert len(sig.parameters) == 1
        param = sig.parameters["query"]
        assert param.name == "query"
        assert param.kind == inspect.Parameter.KEYWORD_ONLY
        assert annots["query"] == str
        assert param.default is inspect.Parameter.empty


    def test_skip_private_params(self):
        """Params starting with '_' are excluded from the signature."""
        schema = {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "_internal": {"type": "string"},
            },
            "required": ["query", "_internal"],
        }
        sig, annots = _signature_from_schema(schema)

        assert "_internal" not in sig.parameters
        assert "_internal" not in annots
        assert "query" in sig.parameters

    def test_all_json_types(self):
        """All JSON schema types map to correct Python types."""
        schema = {
            "type": "object",
            "properties": {
                "s": {"type": "string"},
                "i": {"type": "integer"},
                "n": {"type": "number"},
                "b": {"type": "boolean"},
                "a": {"type": "array"},
                "o": {"type": "object"},
            },
            "required": ["s", "i", "n", "b", "a", "o"],
        }
        _sig, annots = _signature_from_schema(schema)

        assert annots["s"] == str
        assert annots["i"] == int
        assert annots["n"] == float
        assert annots["b"] == bool
        assert annots["a"] == list
        assert annots["o"] == dict


class TestModuleSurface:

    def test_exposed_tools_are_safe_subset(self):
        """We MUST NOT expose tools codex already has, because codex'
        own builtins are better-integrated with its sandbox + approvals.
        Specifically: no terminal/shell, no read_file/write_file, no
        patch — those are codex's built-in tools."""
        from agent.transports.hermes_tools_mcp_server import EXPOSED_TOOLS
        forbidden = {
            "terminal", "shell", "read_file", "write_file", "patch",
            "search_files", "process",
        }
        leaked = forbidden & set(EXPOSED_TOOLS)
        assert not leaked, (
            f"these tools must NOT be exposed via the codex callback "
            f"because codex has built-in equivalents: {leaked}"
        )


class TestMain:
    def test_main_returns_2_when_mcp_unavailable(self, monkeypatch):
        """When the mcp package isn't installed, main() should exit
        cleanly with code 2 and an install hint, not crash."""
        import agent.transports.hermes_tools_mcp_server as m

        def boom_build(*a, **kw):
            raise ImportError("mcp not installed")

        monkeypatch.setattr(m, "_build_server", boom_build)
        rc = m.main(["--verbose"])
        assert rc == 2

    def test_main_handles_keyboard_interrupt(self, monkeypatch):
        import agent.transports.hermes_tools_mcp_server as m

        class FakeServer:
            def run(self):
                raise KeyboardInterrupt()

        monkeypatch.setattr(m, "_build_server", lambda: FakeServer())
        rc = m.main([])
        assert rc == 0

    def test_main_returns_1_on_runtime_error(self, monkeypatch):
        import agent.transports.hermes_tools_mcp_server as m

        class CrashingServer:
            def run(self):
                raise RuntimeError("boom")

        monkeypatch.setattr(m, "_build_server", lambda: CrashingServer())
        rc = m.main([])
        assert rc == 1


def test_real_stdio_inventory_keeps_worker_lifecycle_scoped(tmp_path, monkeypatch):
    import asyncio
    import os
    from pathlib import Path
    import sys

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, KANBAN_ENV_KEYS

    root = Path(__file__).resolve().parents[3]
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR', 'LANG') if k in os.environ}
    env.update(HERMES_HOME=str(tmp_path), PYTHONPATH=str(root), HERMES_QUIET='1',
               PYTHONDONTWRITEBYTECODE='1', HERMES_ENABLE_PROJECT_PLUGINS='0')
    for key in (*KANBAN_ENV_KEYS, DELEGATED_CHILD_ENV_MARKER):
        monkeypatch.delenv(key, raising=False)

    async def inventory(worker_env):
        params = StdioServerParameters(command=sys.executable,
            args=['-m', 'agent.transports.hermes_tools_mcp_server'], env=worker_env, cwd=str(root))
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            found = {tool.name: tool for tool in (await session.list_tools()).tools}
            if 'kanban_publication_intent' in found:
                import json
                result = await session.call_tool('kanban_publication_intent', {
                    'repo':'acme/repo', 'base':'main', 'branch':'topic', 'head':'0'*40})
                assert not result.is_error
                assert 'error' in json.loads(result.content[0].text)
            return found

    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch
    monkeypatch.setattr(dispatch, 'BOARD_EXECUTION_ENABLED', True)
    board = tmp_path / 'kanban.db'
    kb.init_db(db_path=board)
    with kbc.connect_closing(db_path=board) as conn:
        task_id = kb.create_task(conn, title='disposable', assignee='default')
        task = kb.claim_task(conn, task_id, claimer='inventory')
        assert task
    owned = env | {'HERMES_KANBAN_TASK': task_id, 'HERMES_KANBAN_RUN_ID': str(task.current_run_id),
                   'HERMES_KANBAN_CLAIM_LOCK': task.claim_lock,
                   'HERMES_KANBAN_DB': str(board)}
    tools = asyncio.run(inventory(owned))
    assert {'kanban_show', 'kanban_heartbeat', 'kanban_comment', 'kanban_request_review',
            'kanban_request_changes', 'kanban_complete', 'kanban_block',
            'kanban_publication_intent'} <= tools.keys()
    assert {'kanban_block', 'kanban_complete', 'kanban_comment', 'kanban_heartbeat'} <= tools.keys()
    assert 'kanban_publication_intent' in tools
    assert all(name.startswith('kanban_') for name in tools)
    assert 'reason' in tools['kanban_block'].input_schema['properties']
    assert not {'kanban_list', 'kanban_unblock'} & tools.keys()
    for unowned in (env, owned | {DELEGATED_CHILD_ENV_MARKER: str(tmp_path)}):
        assert not {name for name in asyncio.run(inventory(unowned)) if name.startswith('kanban_')}
    # Even an explicitly opted-in interactive profile gets no worker lifecycle interface.
    (tmp_path / 'config.yaml').write_text('toolsets: [kanban]\n')
    interactive = asyncio.run(inventory(env))
    assert 'kanban_show' in interactive
    assert not {'kanban_heartbeat', 'kanban_request_review', 'kanban_publication_intent'} & interactive.keys()


@pytest.mark.parametrize('text_expiry', [False, True])
def test_worker_block_refuses_claim_expiring_after_mcp_precheck(tmp_path, monkeypatch, text_expiry):
    import asyncio
    import json
    import time
    import model_tools
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch
    from agent.transports.hermes_tools_mcp_server import _build_server

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_DB', str(tmp_path/'board.db'))
    monkeypatch.setenv('HERMES_KANBAN_BOARD', 'default')
    monkeypatch.setattr(dispatch, 'BOARD_EXECUTION_ENABLED', True)
    kb.init_db()
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title='disposable', assignee='default')
        task = kb.claim_task(conn, tid, claimer='expiry-race')
        assert task
        before_events = conn.execute('SELECT count(*) FROM task_events WHERE task_id=?', (tid,)).fetchone()[0]
    monkeypatch.setenv('HERMES_KANBAN_TASK', tid)
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(task.current_run_id))
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', task.claim_lock)
    original = model_tools.handle_function_call

    def expire_before_handler(name, args):
        from datetime import UTC, datetime
        expired = int(time.time()) - 60
        value = datetime.fromtimestamp(expired, UTC).isoformat() if text_expiry else expired
        with kbc.connect_closing() as conn:
            conn.execute('UPDATE tasks SET claim_expires=? WHERE id=?', (value, tid))
            conn.commit()
        return original(name, args)

    monkeypatch.setattr(model_tools, 'handle_function_call', expire_before_handler)
    server = _build_server()
    result = asyncio.run(server.call_tool('kanban_block', {'reason':'expiry race'}))
    assert 'error' in json.loads(result.content[0].text)
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == 'running'
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=?', (tid,)).fetchone()[0] == before_events
