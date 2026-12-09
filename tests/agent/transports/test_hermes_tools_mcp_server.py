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
            'kanban_publication_intent', 'kanban_commit'} <= tools.keys()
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
    assert not {'kanban_heartbeat', 'kanban_request_review', 'kanban_publication_intent', 'kanban_commit'} & interactive.keys()


def test_worker_comment_allows_sibling_only_with_current_claim(tmp_path, monkeypatch):
    import json
    from agent.transports.hermes_tools_mcp_server import _worker_comment
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_DB', str(tmp_path/'board.db'))
    monkeypatch.setenv('HERMES_KANBAN_BOARD', 'default')
    monkeypatch.setattr(dispatch, 'BOARD_EXECUTION_ENABLED', True)
    kb.init_db()
    with kbc.connect_closing() as conn:
        own = kb.create_task(conn, title='worker', assignee='default')
        sibling = kb.create_task(conn, title='recipient')
        task = kb.claim_task(conn, own, claimer='worker:fixture')
    monkeypatch.setenv('HERMES_KANBAN_TASK', own)
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(task.current_run_id))
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', task.claim_lock)
    assert json.loads(_worker_comment({'task_id': sibling, 'body': 'handoff'}))['task_id'] == sibling
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', 'stale')
    with pytest.raises(ValueError, match='claim'):
        _worker_comment({'task_id': sibling, 'body': 'stale handoff'})
    with kbc.connect_closing() as conn:
        assert [item.body for item in kb.list_comments(conn, sibling)] == ['handoff']


@pytest.mark.parametrize(('drift', 'text_expiry'), [
    ('expired', False), ('expired', True), ('lock', False), ('run', False),
])
@pytest.mark.parametrize(('tool', 'args'), [
    ('kanban_block', {'reason':'expiry race'}),
    ('kanban_schedule', {'reason':'expiry race'}),
    ('kanban_heartbeat', {'note':'expiry race'}),
    ('kanban_complete', {'summary':'expiry race'}),
    ('kanban_request_review', {'summary':'expiry race'}),
    ('kanban_request_changes', {'reason':'expiry race'}),
])
def test_worker_mutation_refuses_claim_drift_after_mcp_precheck(tmp_path, monkeypatch, drift, text_expiry, tool, args):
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
        if tool == 'kanban_request_changes':
            assert kb.request_review(conn, tid, summary='ready', reviewer='reviewer',
                                     expected_run_id=task.current_run_id, expected_claim_lock=task.claim_lock)
            task = kb.claim_review_task(conn, tid, claimer='review-expiry-race')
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
            if drift == 'expired':
                conn.execute('UPDATE tasks SET claim_expires=? WHERE id=?', (value, tid))
            elif drift == 'lock':
                conn.execute('UPDATE tasks SET claim_lock=? WHERE id=?', ('replacement', tid))
            else:
                conn.execute('UPDATE tasks SET current_run_id=NULL WHERE id=?', (tid,))
            conn.commit()
        return original(name, args)

    monkeypatch.setattr(model_tools, 'handle_function_call', expire_before_handler)
    server = _build_server()
    result = asyncio.run(server.call_tool(tool, args))
    assert 'error' in json.loads(result.content[0].text)
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == 'running'
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=?', (tid,)).fetchone()[0] == before_events


@pytest.mark.parametrize(('tool', 'args', 'status'), [
    ('kanban_block', {'reason':'valid claim'}, 'blocked'),
    ('kanban_schedule', {'reason':'valid claim'}, 'scheduled'),
    ('kanban_heartbeat', {'note':'valid claim'}, 'running'),
    ('kanban_complete', {'summary':'valid claim'}, 'done'),
    ('kanban_request_review', {'summary':'valid claim'}, 'review'),
    ('kanban_request_changes', {'reason':'valid claim'}, 'ready'),
])
@pytest.mark.parametrize('text_expiry', [False, True])
def test_worker_mutation_accepts_current_claim(tmp_path, monkeypatch, tool, args, status, text_expiry):
    import asyncio
    import json
    import time
    from datetime import UTC, datetime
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
        task = kb.claim_task(conn, tid, claimer='current-claim')
        assert task
        if tool == 'kanban_request_changes':
            assert kb.request_review(conn, tid, summary='ready', reviewer='reviewer',
                                     expected_run_id=task.current_run_id, expected_claim_lock=task.claim_lock)
            task = kb.claim_review_task(conn, tid, claimer='current-review-claim')
            assert task
        if text_expiry:
            expiry = datetime.fromtimestamp(int(time.time())+600, UTC).isoformat()
            conn.execute('UPDATE tasks SET claim_expires=? WHERE id=?', (expiry, tid))
            conn.commit()
    monkeypatch.setenv('HERMES_KANBAN_TASK', tid)
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(task.current_run_id))
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', task.claim_lock)
    result = asyncio.run(_build_server().call_tool(tool, args))
    assert json.loads(result.content[0].text).get('ok') is True
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == status


@pytest.mark.parametrize('gate', ['phantom', 'empty'])
def test_completion_audit_event_refuses_claim_expired_during_gate(tmp_path, monkeypatch, gate):
    import time
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_DB', str(tmp_path/'board.db'))
    monkeypatch.setattr(dispatch, 'BOARD_EXECUTION_ENABLED', True)
    kb.init_db()
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title='disposable', assignee='default')
        task = kb.claim_task(conn, tid, claimer='audit-expiry-race')
        assert task
        before_events = conn.execute('SELECT count(*) FROM task_events WHERE task_id=?', (tid,)).fetchone()[0]
        name = '_verify_created_cards' if gate == 'phantom' else '_substantive_text'
        original = getattr(kb, name)
        expired = False

        def expire_during_gate(*args, **kwargs):
            nonlocal expired
            result = original(*args, **kwargs)
            if not expired:
                with kbc.connect_closing() as other:
                    other.execute('UPDATE tasks SET claim_expires=? WHERE id=?', (int(time.time())-1, tid))
                    other.commit()
                expired = True
            return result

        monkeypatch.setattr(kb, name, expire_during_gate)
        kwargs = {'created_cards':['t_deadbeef'], 'summary':'nonempty'} if gate == 'phantom' else {}
        with pytest.raises(ValueError, match='claim is no longer current'):
            kb.complete_task(conn, tid, expected_run_id=task.current_run_id,
                             expected_claim_lock=task.claim_lock, **kwargs)
        assert kb.get_task(conn, tid).status == 'running'
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=?', (tid,)).fetchone()[0] == before_events


def test_completion_pr_binding_refuses_claim_expired_before_write(tmp_path, monkeypatch):
    import time
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch
    from hermes_cli import kanban_pr_acceptance_store as store

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_DB', str(tmp_path/'board.db'))
    monkeypatch.setattr(dispatch, 'BOARD_EXECUTION_ENABLED', True)
    kb.init_db()
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title='disposable', assignee='default', completion_contract='acme/repo')
        task = kb.claim_task(conn, tid, claimer='binding-expiry-race')
        assert task
        before_events = conn.execute('SELECT count(*) FROM task_events WHERE task_id=?', (tid,)).fetchone()[0]
        original = store._snapshot
        first = True

        def expire_after_snapshot(connection, task_id):
            nonlocal first
            snapshot = original(connection, task_id)
            if first:
                first = False
                with kbc.connect_closing() as other:
                    other.execute('UPDATE tasks SET claim_expires=? WHERE id=?', (int(time.time())-1, tid))
                    other.commit()
            return snapshot

        monkeypatch.setattr(store, '_snapshot', expire_after_snapshot)
        monkeypatch.setattr(store, 'collect_acceptance', lambda *a, **kw: {'ok':False})
        ok = kb.complete_task(conn, tid, summary='done', metadata={'published_pr':'https://github.com/acme/repo/pull/1'},
                              expected_run_id=task.current_run_id, expected_claim_lock=task.claim_lock)
        assert ok is False
        assert kb.get_task(conn, tid).completion_contract == 'acme/repo'
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=?', (tid,)).fetchone()[0] == before_events
