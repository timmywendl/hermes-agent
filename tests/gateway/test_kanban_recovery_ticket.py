"""A recovery ticket can read one Owner-bound receipt, not operate a session."""
import json
import os
from pathlib import Path
import sqlite3

import psutil
import pytest

from tests.hermes_cli.test_kanban_execution_grant import _issue

pytest_plugins = ['tests.hermes_cli.test_kanban_execution_grant']


@pytest.fixture
def recovery_case(grant_board, monkeypatch):
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    from hermes_cli import kanban_execution_grant as grants, profiles

    home = Path(os.environ['HERMES_HOME']).resolve() / 'developer-fixture'
    home.mkdir()
    monkeypatch.setattr(profiles, 'resolve_profile_env', lambda name: str(home.parent / name))
    subject = f'uid:{os.getuid()}'
    with kbc.connect_closing(db_path=grant_board['db']) as conn:
        _, ref = _issue(conn, grant_board)
        task, receipt = grants.consume_task_execution_grant(conn, ref, task_id=grant_board['task_id'])
        request = 'kanban:' + json.dumps(['default', task.id, task.current_run_id,
            receipt['grant_id'], receipt['digest'], receipt['phase_index']], separators=(',', ':'))
        marker = {'db': str(home / 'state.db'), 'session_id': 'session', 'request_id': request,
                  'pid': os.getpid(), 'birth': psutil.Process().create_time(),
                  'instance_id': 'instance', 'authority_epoch': 7}
        binding = {'session_id': 'session', 'request_id': request, 'admission_id': 'admission'}
        with kb.write_txn(conn):
            kb._append_event(conn, task.id, 'owner_admitted', marker, run_id=task.current_run_id)
            kb._append_event(conn, task.id, 'owner_admission_bound', binding, run_id=task.current_run_id)
        before = list(conn.iterdump())
    with sqlite3.connect(home / 'state.db') as owner:
        owner.execute('create table session_admissions (admission_id text, target_session_id text, request_id text, principal_id text)')
        owner.execute('insert into session_admissions values (?,?,?,?)', ('admission', 'session', request, subject))
    claim = {'board': 'default', 'task_id': task.id, 'run_id': task.current_run_id,
             'db': str(grant_board['db']), 'execution_grant': receipt,
             'session_id': 'session', 'admission_id': 'admission'}
    return home, subject, claim, marker, before


def test_recovery_control_ticket_binds_exact_owner_and_durable_admission(recovery_case):
    from gateway.control_socket import GatewayControlServer
    from gateway.runtime_bootstrap import TicketStore
    from hermes_cli import kanban_db_connect as kbc

    home, subject, claim, _, before = recovery_case
    server = GatewayControlServer(home)
    server.no_cron_required = True
    server.ticket_store = TicketStore('instance', frozenset({str(home)}))
    server.runtime_descriptor = {'state': 'ready', 'capabilities': ['no-cron-v1', 'session-authority-v1'],
                                 'launch_id': 'a' * 32, 'authority_epoch': 7, 'code_sha': 'b' * 40}
    params = {'profile_id': str(home), 'instance_id': 'instance', 'purpose': 'kanban-recovery',
              'launch_id': 'a' * 32, 'authority_epoch': 7, 'code_sha': 'b' * 40, 'kanban_claim': claim}

    def ask(p):
        wire = json.dumps({'protocol': 1, 'id': 1, 'verb': 'session-ticket', 'params': p}).encode()
        return json.loads(server.handle_request_line(wire, subject, os.getpid()))

    for edit in ({'board': 'other'}, {'task_id': 'other'}, {'run_id': claim['run_id'] + 1},
                 {'db': str(home / 'other.db')}, {'session_id': 'other'}, {'admission_id': 'other'},
                 {'execution_grant': {**claim['execution_grant'], 'digest': 'x' * 64}},
                 {'execution_grant': {**claim['execution_grant'], 'phase_index': False}}):
        assert not ask({**params, 'kanban_claim': {**claim, **edit}})['ok']
    for edit in ({'profile_id': str(home.parent)}, {'instance_id': 'other'}, {'authority_epoch': 8},
                 {'launch_id': 'c' * 32}, {'code_sha': 'd' * 40}, {'scope': 'host'}):
        assert not ask({**params, **edit})['ok']
    answer = ask(params)
    assert answer['ok'], answer
    ticket = answer['result']['ticket']
    grant = server.ticket_store.redeem(ticket, profile_id=str(home), purpose='kanban-recovery')
    assert grant['kanban_claim'] == claim and grant['capabilities'] == {'session:submit'}
    with pytest.raises(PermissionError):
        server.ticket_store.redeem(ticket, profile_id=str(home), purpose='kanban-recovery')
    with kbc.connect_closing(db_path=Path(claim['db'])) as conn:
        assert list(conn.iterdump()) == before


def test_recovery_refuses_changed_owner_pid_or_birth(recovery_case, monkeypatch):
    from gateway.kanban_attach_identity import validate_recovery
    home, subject, claim, _, _ = recovery_case
    args = dict(profile_home=str(home), subject=subject, instance_id='instance', authority_epoch=7)
    validate_recovery(claim, **args)
    with pytest.raises(PermissionError):
        validate_recovery(claim, **{**args, 'subject': 'uid:other'})
    with monkeypatch.context() as patch:
        patch.setattr('gateway.kanban_attach_identity.os.getpid', lambda: 2147483647)
        with pytest.raises(PermissionError):
            validate_recovery(claim, **args)
    with monkeypatch.context() as patch:
        patch.setattr('psutil.Process.create_time', lambda self: 1.0)
        with pytest.raises(PermissionError):
            validate_recovery(claim, **args)


@pytest.mark.asyncio
async def test_recovery_connection_denies_other_rpcs_and_replay():
    from gateway.session_controls import AuthorityConnection
    connection = object.__new__(AuthorityConnection)
    connection._identity = {'kanban_recovery': {'session_id': 's', 'admission_id': 'a'}}
    connection._resolve_response = lambda _: pytest.fail('recovery resolved a response frame')
    assert await connection.dispatch({'jsonrpc': '2.0', 'id': 'srq-1', 'result': {'value': 'yes'}}) is None
    for method, params in [('kanban.run', {}), ('session.list', {}), ('prompt.submit', {}),
                           ('prompt.receipt', {'session_id': 's', 'admission_id': 'wrong', 'include_worker_finish': True}),
                           ('prompt.receipt', {'session_id': 's', 'admission_id': 'a', 'include_worker_finish': 1}),
                           ('prompt.receipt', {'session_id': 's', 'admission_id': 'a'})]:
        reply = await connection.dispatch({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
        assert reply['error']['message'] == 'permission_denied'
    connection._kanban_recovery_used = True
    reply = await connection.dispatch({'jsonrpc': '2.0', 'id': 2, 'method': 'prompt.receipt',
        'params': {'session_id': 's', 'admission_id': 'a', 'include_worker_finish': True}})
    assert reply['error']['message'] == 'permission_denied'


@pytest.mark.asyncio
async def test_recovery_rechecks_ambiguous_marker_after_ticket_issuance(recovery_case):
    from types import SimpleNamespace
    from gateway.session_controls import AuthorityConnection
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc

    home, subject, claim, marker, _ = recovery_case
    connection = object.__new__(AuthorityConnection)
    connection._identity = {'kanban_recovery': claim}
    connection.authority = SimpleNamespace(profile_id=str(home), instance_id='instance', epoch=7)
    connection.actor = SimpleNamespace(subject=subject)
    with kbc.connect_closing(db_path=Path(claim['db'])) as conn, kb.write_txn(conn):
        kb._append_event(conn, claim['task_id'], 'owner_admitted', marker, run_id=claim['run_id'])
    params = {'session_id': 'session', 'admission_id': 'admission', 'include_worker_finish': True}
    reply = await connection.dispatch({'jsonrpc': '2.0', 'id': 1, 'method': 'prompt.receipt', 'params': params})
    assert reply['error']['message'] == 'permission_denied'


def test_recovery_ticket_expires(monkeypatch):
    from gateway.runtime_bootstrap import TicketStore
    import gateway.runtime_bootstrap as bootstrap
    store = TicketStore('instance', frozenset({'profile'}))
    monkeypatch.setattr(bootstrap.time, 'monotonic', lambda: 100.0)
    ticket = store.mint(profile_id='profile', subject='uid:1', purpose='kanban-recovery', kanban_claim={})
    monkeypatch.setattr(bootstrap.time, 'monotonic', lambda: 131.0)
    with pytest.raises(PermissionError):
        store.redeem(ticket, profile_id='profile', purpose='kanban-recovery')


@pytest.mark.asyncio
async def test_recovery_refuses_remote_origin_before_ticket(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from hermes_cli.gateway_client import GatewayClientError
    from hermes_cli.kanban_gateway_client import connect_kanban_recovery

    monkeypatch.delenv('HERMES_TUI_GATEWAY_URL', raising=False)
    monkeypatch.setattr('hermes_cli.version_info.get_code_identity', lambda: {'sha': 'b' * 40})
    endpoint = SimpleNamespace(api_origin='http://192.0.2.1:9999', profile_id=str(tmp_path),
        control_home=None, code_sha='b' * 40, instance_id='i', launch_id='a' * 32,
        authority_epoch=7, capabilities=['no-cron-v1', 'session-authority-v1'])
    with pytest.raises(GatewayClientError, match='identity mismatch'):
        async with connect_kanban_recovery(tmp_path, endpoint, {}):
            pytest.fail('remote endpoint accepted')
