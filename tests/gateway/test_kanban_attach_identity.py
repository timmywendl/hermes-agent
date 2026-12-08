"""The worker attachment must use the kernel peer identity, not a caller's claim."""
from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

import pytest

from gateway.kanban_attach_identity import socket_peer_pid, validate_submitter
from tests.hermes_cli.test_kanban_execution_grant import _issue

pytest_plugins = ["tests.hermes_cli.test_kanban_execution_grant"]


@pytest.mark.platforms("linux", "macos")
def test_socket_peer_pid_is_the_connected_process():
    # macOS limits AF_UNIX paths to 104 bytes, shorter than pytest's temp paths.
    directory = tempfile.TemporaryDirectory(prefix="hkp-", dir="/tmp")  # no-tmp: ok — AF_UNIX path limit
    path = Path(directory.name) / "s"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    script = (
        "import socket,sys; s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM); "
        "s.connect(sys.argv[1]); s.sendall(b'x'); s.recv(1)"
    )
    child = subprocess.Popen([sys.executable, "-c", script, str(path)])
    try:
        server.settimeout(5)
        peer, _ = server.accept()
        with peer:
            assert peer.recv(1) == b"x"
            assert socket_peer_pid(peer) == child.pid
            peer.sendall(b"y")
        assert child.wait(timeout=5) == 0
    finally:
        server.close()
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
        directory.cleanup()


def test_attachment_rejects_missing_grant_without_creating_board(tmp_path):
    path = tmp_path / "missing.db"
    params = {"board": "default", "task_id": "t", "run_id": 1,
              "claim_lock": "claim", "db": str(path)}
    with pytest.raises(PermissionError):
        validate_submitter(params, peer_pid=os.getpid(), profile_home=str(tmp_path))
    assert not path.exists()


def test_attachment_binds_live_grant_board_claim_phase_profile_and_pid(grant_board, monkeypatch):
    from hermes_cli import kanban_db_connect as kbc, kanban_db_dispatch as dispatch
    from hermes_cli import kanban_execution_grant as grants, profiles

    home = Path(os.environ["HERMES_HOME"]).resolve()
    monkeypatch.setattr(profiles, "resolve_profile_env", lambda name: str(home / name))
    with kbc.connect_closing(db_path=grant_board["db"]) as conn:
        _, ref = _issue(conn, grant_board)
        task, receipt = grants.consume_task_execution_grant(conn, ref, task_id=grant_board["task_id"])
        dispatch._set_worker_pid(conn, task.id, os.getpid(), run_id=task.current_run_id, claim_lock=task.claim_lock)
        before = list(conn.iterdump())
    params = {"board": "default", "task_id": task.id, "run_id": task.current_run_id,
              "claim_lock": task.claim_lock, "db": str(grant_board["db"]), "execution_grant": receipt}
    validate_submitter(params, peer_pid=os.getpid(), profile_home=str(home / "developer-fixture"))
    for changed, peer, profile in (
        ({"board": "wrong"}, os.getpid(), home / "developer-fixture"),
        ({"task_id": "foreign"}, os.getpid(), home / "developer-fixture"),
        ({"run_id": task.current_run_id + 1}, os.getpid(), home / "developer-fixture"),
        ({"claim_lock": "foreign"}, os.getpid(), home / "developer-fixture"),
        ({"execution_grant": {**receipt, "phase_index": 1}}, os.getpid(), home / "developer-fixture"),
        ({}, os.getpid() + 1, home / "developer-fixture"),
        ({}, os.getpid(), home / "reviewer-fixture"),
    ):
        with pytest.raises(PermissionError):
            validate_submitter({**params, **changed}, peer_pid=peer, profile_home=str(profile))
    with kbc.connect_closing(db_path=grant_board["db"]) as conn:
        assert list(conn.iterdump()) == before


def test_owner_issues_only_exact_claim_bound_ticket(grant_board, monkeypatch):
    import json
    from gateway.control_socket import GatewayControlServer
    from gateway.runtime_bootstrap import TicketStore
    from hermes_cli import kanban_db_connect as kbc, kanban_db_dispatch as dispatch
    from hermes_cli import kanban_execution_grant as grants, profiles

    home = Path(os.environ["HERMES_HOME"]).resolve()
    profile = str(home / "developer-fixture")
    monkeypatch.setattr(profiles, "resolve_profile_env", lambda name: str(home / name))
    with kbc.connect_closing(db_path=grant_board["db"]) as conn:
        _, ref = _issue(conn, grant_board)
        task, receipt = grants.consume_task_execution_grant(conn, ref, task_id=grant_board["task_id"])
        dispatch._set_worker_pid(conn, task.id, os.getpid(), run_id=task.current_run_id, claim_lock=task.claim_lock)
        before = list(conn.iterdump())
    claim = {"board": "default", "task_id": task.id, "run_id": task.current_run_id,
             "claim_lock": task.claim_lock, "db": str(grant_board["db"]), "execution_grant": receipt}
    server = GatewayControlServer(home)
    server.no_cron_required = True
    server.ticket_store = TicketStore("instance", frozenset({profile}))
    server.runtime_descriptor = {"state": "ready", "capabilities": ["no-cron-v1", "session-authority-v1"],
                                 "launch_id": "a" * 32, "authority_epoch": 1, "code_sha": "b" * 40}
    params = {"profile_id": profile, "instance_id": "instance", "purpose": "kanban-worker",
              "launch_id": "a" * 32, "authority_epoch": 1, "code_sha": "b" * 40, "kanban_claim": claim}

    def ask(value, pid=os.getpid()):
        request = {"protocol": 1, "id": 1, "verb": "session-ticket", "params": value}
        return json.loads(server.handle_request_line(json.dumps(request).encode(), f"uid:{os.getuid()}", pid))

    invalid = [
        {**params, "instance_id": "foreign"}, {**params, "launch_id": "c" * 32},
        {**params, "authority_epoch": True},
        {**params, "code_sha": "d" * 40}, {**params, "profile_id": str(home / "foreign")},
        {**params, "kanban_claim": {**claim, "board": "foreign"}},
        {**params, "kanban_claim": {**claim, "task_id": "foreign"}},
        {**params, "kanban_claim": {**claim, "run_id": task.current_run_id + 1}},
        {**params, "kanban_claim": {**claim, "execution_grant": {**receipt, "phase_index": 1}}},
        {key: value for key, value in params.items() if key != "kanban_claim"},
    ]
    assert all(not ask(candidate)["ok"] for candidate in invalid)
    assert not ask(params, pid=os.getpid() + 1)["ok"]
    valid = ask(params)
    assert valid["ok"]
    ticket = valid["result"]["ticket"]
    admitted = server.ticket_store.redeem(ticket, profile_id=profile, purpose="kanban-worker")
    assert admitted["kanban_claim"] == claim
    with pytest.raises(PermissionError):
        server.ticket_store.redeem(ticket, profile_id=profile, purpose="kanban-worker")
    with kbc.connect_closing(db_path=grant_board["db"]) as conn:
        assert list(conn.iterdump()) == before


@pytest.mark.asyncio
async def test_remote_gateway_override_is_refused_before_board_access(tmp_path, monkeypatch):
    from hermes_cli.gateway_client import GatewayClientError
    from hermes_cli.kanban_gateway_client import connect_kanban_owner

    monkeypatch.setenv("HERMES_TUI_GATEWAY_URL", "ws://127.0.0.1:9999")
    board = tmp_path / "missing.db"
    with pytest.raises(GatewayClientError, match="local No-Cron"):
        async with connect_kanban_owner({}, board):
            pytest.fail("remote attachment was accepted")
    assert not board.exists()


@pytest.mark.asyncio
async def test_grant_worker_does_not_start_an_owner_when_none_exists(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from hermes_cli import gateway_client, gateway_runtime, kanban_worker_client

    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    monkeypatch.setattr(gateway_runtime, "discover_gateway_endpoint", lambda *_: SimpleNamespace(state="absent", endpoint=None))
    monkeypatch.setattr(gateway_client, "connect_gateway", lambda **_: pytest.fail("must not start an Owner"))
    with pytest.raises(gateway_client.GatewayClientError, match="existing local Owner"):
        await kanban_worker_client.run({"execution_grant": {}}, str(tmp_path / "board.db"))


@pytest.mark.asyncio
async def test_scoped_connection_refuses_unrelated_rpc_and_receipts():
    from gateway.session_controls import AuthorityConnection

    connection = object.__new__(AuthorityConnection)
    connection._identity = {"kanban_claim": {"task_id": "t", "run_id": 1}}
    for method, params in (
        ("session.create", {}),
        ("kanban.run", {"task_id": "other", "run_id": 1}),
        ("prompt.receipt", {"session_id": "foreign", "admission_id": "foreign"}),
    ):
        result = await connection.dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        assert result["error"]["message"] == "permission_denied"


def test_no_cron_idle_retains_running_but_not_queued_board_work(tmp_path, monkeypatch):
    import sqlite3
    from gateway.run_idle_exit import _kanban_busy
    from hermes_cli import kanban_db

    board = tmp_path / "board.db"
    with sqlite3.connect(board) as conn:
        conn.execute("create table tasks (status text)")
        conn.execute("insert into tasks values ('review')")
    monkeypatch.setattr(kanban_db, "list_boards", lambda **_: [{"slug": "fixture"}])
    monkeypatch.setattr(kanban_db, "kanban_db_path", lambda **_: board)
    assert _kanban_busy(no_cron=True) is None
    assert _kanban_busy() is not None
    with sqlite3.connect(board) as conn:
        conn.execute("update tasks set status='running'")
    assert _kanban_busy(no_cron=True) is not None
