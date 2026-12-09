"""Ordinary disposable Task admission binding, without issuing or consuming Grants."""
import json

import pytest

from gateway.session_kanban import _bind_owner_admission
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch
from hermes_state_runtime import RuntimeStoreError


@pytest.fixture
def claimed(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.setattr(dispatch, 'BOARD_EXECUTION_ENABLED', True)
    kb.create_board('owned')
    with kbc.connect_closing(board='owned') as conn:
        task_id = kb.create_task(conn, title='ordinary disposable', assignee='default')
        task = kb.claim_task(conn, task_id, claimer='fixture')
        request = 'kanban:' + json.dumps(['owned', task_id, task.current_run_id], separators=(',', ':'))
        kb._append_event(conn, task_id, 'owner_admitted', {'session_id': 's', 'request_id': request},
                         run_id=task.current_run_id)
    return task, request


def test_ordinary_completion_before_binding_is_idempotent(claimed):
    task, request = claimed
    params = {'task_id': task.id, 'run_id': task.current_run_id, 'claim_lock': task.claim_lock}
    with kbc.connect_closing(board='owned') as conn:
        assert kb.complete_task(conn, task.id, summary='done', expected_run_id=task.current_run_id,
                                expected_claim_lock=task.claim_lock)
        with pytest.raises(RuntimeStoreError, match='unknown_execution'):
            _bind_owner_admission(conn, params, 's', request, 'a')
        _bind_owner_admission(conn, params, 's', request, 'a', allow_completed_ordinary=True)
        _bind_owner_admission(conn, params, 's', request, 'a', allow_completed_ordinary=True)
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='owner_admission_bound'",
                            (task.id,)).fetchone()[0] == 1


def test_ordinary_terminal_binding_refuses_wrong_claim_or_superseded_run(claimed):
    task, request = claimed
    params = {'task_id': task.id, 'run_id': task.current_run_id, 'claim_lock': task.claim_lock}
    with kbc.connect_closing(board='owned') as conn:
        assert kb.complete_task(conn, task.id, summary='done', expected_run_id=task.current_run_id,
                                expected_claim_lock=task.claim_lock)
        with pytest.raises(RuntimeStoreError, match='unknown_execution'):
            _bind_owner_admission(conn, {**params, 'claim_lock': 'wrong'}, 's', request, 'a',
                                  allow_completed_ordinary=True)
        conn.execute("INSERT INTO task_runs (task_id, started_at, status, outcome) VALUES (?, 1, 'done', 'completed')", (task.id,))
        conn.commit()
        with pytest.raises(RuntimeStoreError, match='unknown_execution'):
            _bind_owner_admission(conn, params, 's', request, 'a', allow_completed_ordinary=True)


@pytest.mark.parametrize(('task_status', 'run_status', 'outcome'), [
    ('todo', 'blocked', 'blocked'), ('triage', 'blocked', 'blocked'),
    ('todo', 'todo', 'changes_requested'), ('archived', 'done', 'completed'),
    ('ready', 'blocked', 'blocked'),
])
def test_ordinary_binding_accepts_settled_run_after_task_moves(claimed, task_status, run_status, outcome):
    task, request = claimed
    params = {'task_id': task.id, 'run_id': task.current_run_id, 'claim_lock': task.claim_lock}
    with kbc.connect_closing(board='owned') as conn:
        assert kb.complete_task(conn, task.id, summary='done', expected_run_id=task.current_run_id,
                                expected_claim_lock=task.claim_lock)
        conn.execute('UPDATE tasks SET status=? WHERE id=?', (task_status, task.id))
        conn.execute('UPDATE task_runs SET status=?,outcome=? WHERE id=?', (run_status, outcome, task.current_run_id))
        conn.commit()
        _bind_owner_admission(conn, params, 's', request, 'a', allow_completed_ordinary=True)
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='owner_admission_bound'",
                            (task.id,)).fetchone()[0] == 1
