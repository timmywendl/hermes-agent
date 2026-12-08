"""Validate an exact local Kanban submitter before minting a scoped Owner ticket."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import socket
import sqlite3
import struct
import sys


def socket_peer_pid(sock) -> int:
    """Return the kernel-reported PID for a connected local socket, or fail closed."""
    if sys.platform.startswith("linux") and hasattr(socket, "SO_PEERCRED"):
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid = struct.unpack("3i", raw)[0]
    elif sys.platform == "darwin":
        # macOS sys/un.h: SOL_LOCAL=0, LOCAL_PEERPID=2; Python does not expose them.
        pid = struct.unpack("i", sock.getsockopt(0, 2, struct.calcsize("i")))[0]
    else:
        raise PermissionError("local peer PID unavailable")
    if pid <= 0:
        raise PermissionError("invalid local peer PID")
    return pid


def validate_submitter(params: dict, *, peer_pid: int, profile_home: str) -> None:
    """Check a live consumed grant and its dispatcher-booked submitter without writes."""
    from gateway.session_kanban import _execution_receipt_matches_claim, _valid_kanban_params
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch, kanban_execution_grant as grants
    from hermes_cli.profiles import resolve_profile_env

    if (not isinstance(params, dict) or not _valid_kanban_params(params)
            or set(params) != {"board", "task_id", "run_id", "claim_lock", "db", "execution_grant"}
            or not isinstance(params["board"], str) or not params["board"]
            or not isinstance(params["task_id"], str) or not params["task_id"]
            or not isinstance(params["claim_lock"], str) or not params["claim_lock"]
            or type(params["run_id"]) is not int or params["run_id"] <= 0
            or not isinstance(params["db"], str) or not Path(params["db"]).is_absolute()
            or not isinstance(peer_pid, int) or isinstance(peer_pid, bool) or peer_pid <= 0
            or dispatch.BOARD_EXECUTION_ENABLED is not False
            or not _execution_receipt_matches_claim(params["execution_grant"], params)):
        raise PermissionError("invalid Kanban attachment")
    try:
        path = Path(params["db"])
        slug = kb._require_slug(params["board"])
        if slug != params["board"] or path.resolve(strict=True) != path or kb.kanban_db_path(board=slug).resolve() != path:
            raise ValueError("Board identity mismatch")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            _grant, phase = grants.validate_run_receipt(conn, params["execution_grant"])
            row = conn.execute(
                "SELECT worker_pid, worker_started_at FROM task_runs WHERE id=? AND task_id=?",
                (params["run_id"], params["task_id"]),
            ).fetchone()
            if (row is None or row["worker_pid"] != peer_pid or not row["worker_started_at"]
                    or row["worker_started_at"] == dispatch.UNVERIFIED_WORKER_FINGERPRINT
                    or not dispatch._worker_alive(peer_pid, row["worker_started_at"])
                    or Path(resolve_profile_env(phase["assignee"])).resolve() != Path(profile_home).resolve()):
                raise ValueError("submitter identity mismatch")
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, grants.TaskExecutionGrantError) as exc:
        raise PermissionError("invalid Kanban attachment") from exc
