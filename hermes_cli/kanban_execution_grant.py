"""One-shot, Board-native authorization for one exact Task and ordered Runs.

``TaskExecutionGrantV1`` is a durable receipt in the existing ``task_events``
ledger.  It does not replace the Board, dispatcher, Owner, or runtime.  The
trusted issuer writes one exact Grant; the target dispatcher atomically
consumes one phase while opening its Run; every later boundary revalidates the
same immutable receipt.

There is deliberately no CLI or HTTP issuance surface here.  Source-only
qualification uses disposable Boards and synthetic Grants.  A real Grant
still requires a separate Human authorization and a trusted caller.
Sequential issuance preserves the Board ledger and requires every earlier
Grant to be terminal with positively established Run retirement.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sqlite3
import subprocess
import time
from typing import Any, Iterable, Optional


GRANT_VERSION = "TaskExecutionGrantV1"
RECEIPT_VERSION = "TaskExecutionGrantReceiptV1"
ISSUED_EVENT = "task_execution_grant_issued"
CONSUMED_EVENT = "task_execution_grant_consumed"
TERMINAL_EVENT = "task_execution_grant_terminal"

_GRANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
_GRANT_KEYS = {
    "version",
    "grant_id",
    "issued_at",
    "expires_at",
    "board",
    "task",
    "phases",
    "allowed_source_paths",
    "max_runs",
}
_BOARD_KEYS = {"path", "device", "inode"}
_TASK_KEYS = {
    "id",
    "identity_digest",
    "created_event_id",
    "dependency_digest",
    "root_id",
    "work_key",
    "task_spec_digest",
    "workspace_admission_digest",
}
_PHASE_KEYS = {
    "index",
    "name",
    "lane",
    "assignee",
    "provider",
    "model",
    "reasoning_effort",
    "max_runtime_seconds",
}
_REF_KEYS = {"grant_id", "digest"}
_RUN_RECEIPT_KEYS = {
    "grant_id",
    "digest",
    "task_id",
    "phase_index",
    "phase_name",
    "run_id",
    "claim_lock",
    "consumed_at",
}
_SOURCE_BOUNDARY_PROOF_KEYS = {
    "grant_id",
    "digest",
    "task_id",
    "operation",
    "run_id",
    "changed_paths",
}
_TASK_IDENTITY_COLUMNS = (
    "id",
    "title",
    "body",
    "created_by",
    "created_at",
    "workspace_kind",
    "workspace_path",
    "branch_name",
    "project_id",
    "tenant",
    "idempotency_key",
    "max_retries",
    "skills",
    "goal_mode",
    "goal_max_turns",
)


class TaskExecutionGrantError(RuntimeError):
    """The Grant or its live Board binding cannot be proven."""


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def grant_digest(grant: dict[str, Any]) -> str:
    """Canonical SHA256 of a validated Grant."""
    _validate_grant(grant)
    return _digest(grant)


def dispatch_granted_target(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    execution_grant: dict[str, Any],
    spawn_fn,
    ttl_seconds: Optional[int],
    board: Optional[str],
    failure_limit: int,
    stale_timeout_seconds: int,
    reconcile_orphans: bool,
    max_spawn: Optional[int],
    max_in_progress: Optional[int],
    max_in_progress_per_profile: Optional[int],
):
    """Launch one exact Grant phase under the dispatcher lock.

    The global dispatcher is deliberately paused while a Grant is active, so
    this exact-target path never runs the board-wide reclaim/promote sweep.
    Exact-run lifecycle hooks terminalize failures; a crash-window with
    uncertain custody stays fail-closed until expiry rather than mutating a
    sibling.  The Human-bound reviewer phase deliberately supersedes the
    ordinary board-wide ``review_dispatch`` knob.
    """
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_db_dispatch_spawn as kbds

    if getattr(kbd, "BOARD_EXECUTION_ENABLED", None) is not False:
        raise TaskExecutionGrantError("Grant dispatch requires the global D gate to remain closed")
    result = kbd.DispatchResult()
    grant, stored_ref = _issued_record(conn, execution_grant)
    if stored_ref != _validate_reference(execution_grant) or task_id != grant["task"]["id"]:
        raise TaskExecutionGrantError("target dispatch differs from the Grant Task")
    if grant["board"] != _main_db_identity(conn):
        raise TaskExecutionGrantError("Grant Board identity drifted")
    if _terminal_exists(conn, execution_grant):
        return result
    if settle_expired_task_execution_grant(conn, execution_grant, task_id=task_id):
        return result
    if int(time.time()) >= grant["expires_at"]:
        return result  # the exact in-flight Run remains owned until lifecycle settlement
    grant, phase = peek_next_phase(conn, execution_grant)
    profile_exists = kbd._profile_exists_fn()
    if profile_exists is not None and not profile_exists(phase["assignee"]):
        result.skipped_nonspawnable.append(task_id)
        return result
    may_spawn, _ = kbd._tick_spawn_budget(
        conn,
        result,
        max_spawn=max_spawn,
        max_in_progress=max_in_progress,
        board=board,
        read_only=True,
    )
    if not may_spawn:
        return result
    cap = (
        max_in_progress_per_profile
        if isinstance(max_in_progress_per_profile, int) and max_in_progress_per_profile > 0
        else None
    )
    if cap is not None:
        running = conn.execute(
            "SELECT count(*) FROM tasks WHERE status = 'running' AND assignee = ?",
            (phase["assignee"],),
        ).fetchone()[0]
        if running >= cap:
            result.skipped_per_profile_capped.append((task_id, phase["assignee"], running))
            return result
    claimed, receipt = consume_task_execution_grant(
        conn,
        execution_grant,
        task_id=task_id,
        ttl_seconds=ttl_seconds,
    )
    consumed_phase = grant["phases"][receipt["phase_index"]]
    kbds.spawn_claimed_task(
        conn,
        claimed,
        result,
        lane=consumed_phase["lane"],
        board=board,
        failure_limit=failure_limit,
        spawn_fn=spawn_fn,
        strict_dispatch=True,
        execution_grant=receipt,
    )
    return result


def _json_object(raw: Any, *, label: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise TaskExecutionGrantError(f"{label} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise TaskExecutionGrantError(f"{label} must be a JSON object")
    return value


def _main_db_identity(conn: sqlite3.Connection) -> dict[str, Any]:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        raw = next(row[2] for row in rows if row[1] == "main")
        if not raw:
            raise ValueError("main database has no persistent path")
        path = Path(raw).resolve(strict=True)
        stat = path.stat()
    except (OSError, StopIteration, TypeError, ValueError, sqlite3.Error) as exc:
        raise TaskExecutionGrantError("Grant requires a persistent, verifiable Board database") from exc
    return {"path": str(path), "device": int(stat.st_dev), "inode": int(stat.st_ino)}


def _task_identity(conn: sqlite3.Connection, task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    row = conn.execute(
        "SELECT " + ", ".join(_TASK_IDENTITY_COLUMNS) + " FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        raise TaskExecutionGrantError(f"unknown Grant task {task_id}")
    created_rows = conn.execute(
        "SELECT id, payload FROM task_events WHERE task_id = ? AND kind = 'created' ORDER BY id",
        (task_id,),
    ).fetchall()
    if len(created_rows) != 1:
        raise TaskExecutionGrantError("Grant task must have exactly one created event")
    created = _json_object(created_rows[0]["payload"], label="created event")
    body = _json_object(row["body"], label="Task body")
    contract = {}
    for key in ("root_id", "work_key", "task_spec_digest"):
        value = body.get(key)
        if not isinstance(value, str) or not value.strip():
            raise TaskExecutionGrantError(f"Task body lacks exact {key}")
        contract[key] = value
    if not _SHA.fullmatch(contract["task_spec_digest"]):
        raise TaskExecutionGrantError("Task task_spec_digest is not an exact SHA256")
    try:
        from hermes_cli.kanban_db_workspace import _created_workspace_admission

        admission = _created_workspace_admission(conn, task_id)
    except (TypeError, ValueError, sqlite3.Error) as exc:
        raise TaskExecutionGrantError("Task workspace admission is malformed or ambiguous") from exc
    if not isinstance(admission, dict):
        raise TaskExecutionGrantError("Task lacks an immutable workspace admission")
    board = _main_db_identity(conn)
    if admission.get("task_id") != task_id or admission.get("board_db") != board["path"]:
        raise TaskExecutionGrantError("workspace admission belongs to another Task or Board")
    dependencies = []
    for link in conn.execute(
        "SELECT parent_id, child_id FROM task_links "
        "WHERE parent_id = ? OR child_id = ? ORDER BY parent_id, child_id",
        (task_id, task_id),
    ).fetchall():
        peer_id = link["child_id"] if link["parent_id"] == task_id else link["parent_id"]
        peer = conn.execute(
            "SELECT id, status, assignee, current_run_id, claim_lock FROM tasks WHERE id = ?",
            (peer_id,),
        ).fetchone()
        if peer is None:
            raise TaskExecutionGrantError("Grant dependency peer is missing")
        dependencies.append(
            {
                "parent_id": link["parent_id"],
                "child_id": link["child_id"],
                "peer": dict(peer),
            }
        )
    identity = {
        "task": {key: row[key] for key in _TASK_IDENTITY_COLUMNS},
        "created_event": {"id": int(created_rows[0]["id"]), "payload": created},
        "workspace_admission": admission,
        "dependencies": dependencies,
    }
    task_binding = {
        "id": task_id,
        "identity_digest": _digest(identity),
        "created_event_id": int(created_rows[0]["id"]),
        "dependency_digest": _digest(dependencies),
        **contract,
        "workspace_admission_digest": _digest(admission),
    }
    return task_binding, identity


def _canonical_phase_assignee(value: Any) -> str:
    from hermes_cli.profiles import normalize_profile_name, validate_profile_name

    try:
        canonical = normalize_profile_name(value)
        validate_profile_name(canonical)
        return canonical
    except ValueError as exc:
        raise TaskExecutionGrantError("Grant phase assignee must be a valid profile") from exc


def _validate_phase(phase: Any, expected_index: int) -> None:
    if not isinstance(phase, dict) or set(phase) != _PHASE_KEYS:
        raise TaskExecutionGrantError("Grant phase fields are invalid")
    if type(phase["index"]) is not int or phase["index"] != expected_index:
        raise TaskExecutionGrantError("Grant phase indexes must be contiguous and ordered")
    expected = (("developer", "blocked"), ("reviewer", "review"))[expected_index]
    if (phase["name"], phase["lane"]) != expected:
        raise TaskExecutionGrantError("Grant phases must be developer/blocked then reviewer/review")
    if phase["assignee"] != _canonical_phase_assignee(phase["assignee"]):
        raise TaskExecutionGrantError("Grant phase assignee must be canonical")
    for key in ("provider", "model"):
        if not isinstance(phase[key], str) or not phase[key].strip():
            raise TaskExecutionGrantError(f"Grant phase {key} must be a nonempty string")
    effort = phase["reasoning_effort"]
    from hermes_cli.kanban_db import normalize_reasoning_effort

    try:
        normalized_effort = normalize_reasoning_effort(effort)
    except ValueError as exc:
        raise TaskExecutionGrantError("Grant phase reasoning_effort is invalid") from exc
    if effort != normalized_effort:
        raise TaskExecutionGrantError("Grant phase reasoning_effort must be canonical")
    if type(phase["max_runtime_seconds"]) is not int or phase["max_runtime_seconds"] < 1:
        raise TaskExecutionGrantError("Grant phase runtime must be a positive integer")


def _validate_allowed_paths(paths: Any) -> None:
    if not isinstance(paths, list) or not paths:
        raise TaskExecutionGrantError("Grant needs at least one allowed source path")
    if paths != sorted(set(paths)):
        raise TaskExecutionGrantError("Grant allowed source paths must be sorted and unique")
    for raw in paths:
        if not isinstance(raw, str) or not raw or raw.startswith(("/", "\\", "~")):
            raise TaskExecutionGrantError("Grant source paths must be nonempty repository-relative paths")
        posix = PurePosixPath(raw)
        windows = PureWindowsPath(raw)
        if posix.is_absolute() or windows.is_absolute() or windows.drive or windows.root:
            raise TaskExecutionGrantError("Grant source paths must be repository-relative")
        parts = (*posix.parts, *windows.parts)
        if not parts or any(part in ("", ".", "..") for part in parts):
            raise TaskExecutionGrantError("Grant source paths cannot traverse the workspace")


def _validate_grant(grant: Any) -> None:
    if not isinstance(grant, dict) or set(grant) != _GRANT_KEYS:
        raise TaskExecutionGrantError("invalid TaskExecutionGrantV1 fields")
    if grant["version"] != GRANT_VERSION:
        raise TaskExecutionGrantError("unsupported TaskExecutionGrant version")
    grant_id = grant["grant_id"]
    if not isinstance(grant_id, str) or not _GRANT_ID.fullmatch(grant_id):
        raise TaskExecutionGrantError("invalid Grant id")
    if type(grant["issued_at"]) is not int or type(grant["expires_at"]) is not int:
        raise TaskExecutionGrantError("Grant timestamps must be integer epochs")
    if grant["expires_at"] <= grant["issued_at"]:
        raise TaskExecutionGrantError("Grant expiry must be after issuance")
    board = grant["board"]
    if not isinstance(board, dict) or set(board) != _BOARD_KEYS:
        raise TaskExecutionGrantError("invalid Grant Board identity")
    if (
        not isinstance(board["path"], str)
        or not Path(board["path"]).is_absolute()
        or type(board["device"]) is not int
        or type(board["inode"]) is not int
    ):
        raise TaskExecutionGrantError("Grant Board identity is incomplete")
    task = grant["task"]
    if not isinstance(task, dict) or set(task) != _TASK_KEYS:
        raise TaskExecutionGrantError("invalid Grant Task identity")
    for key in ("id", "root_id", "work_key"):
        if not isinstance(task[key], str) or not task[key].strip():
            raise TaskExecutionGrantError(f"Grant Task {key} must be nonempty")
    for key in (
        "identity_digest",
        "dependency_digest",
        "task_spec_digest",
        "workspace_admission_digest",
    ):
        if not isinstance(task[key], str) or not _SHA.fullmatch(task[key]):
            raise TaskExecutionGrantError(f"Grant Task {key} must be a SHA256")
    if type(task["created_event_id"]) is not int or task["created_event_id"] < 1:
        raise TaskExecutionGrantError("Grant created_event_id must be positive")
    phases = grant["phases"]
    if not isinstance(phases, list) or len(phases) != 2:
        raise TaskExecutionGrantError("Grant must contain exactly two ordered phases")
    for index, phase in enumerate(phases):
        _validate_phase(phase, index)
    if phases[0]["assignee"] == phases[1]["assignee"]:
        raise TaskExecutionGrantError("Developer and Reviewer must be independent profiles")
    if type(grant["max_runs"]) is not int or grant["max_runs"] != len(phases):
        raise TaskExecutionGrantError("Grant max_runs must equal the ordered phase count")
    _validate_allowed_paths(grant["allowed_source_paths"])


def build_task_execution_grant(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    grant_id: str,
    expires_at: int,
    phases: Iterable[dict[str, Any]],
    allowed_source_paths: Iterable[str],
    issued_at: Optional[int] = None,
) -> dict[str, Any]:
    """Build, but do not issue, a Grant from the Board's current exact identity."""
    if not isinstance(allowed_source_paths, list):
        raise TaskExecutionGrantError("Grant allowed source paths must be a list")
    task, _identity = _task_identity(conn, task_id)
    phase_rows = [dict(phase) for phase in phases]
    for phase in phase_rows:
        if "assignee" in phase:
            phase["assignee"] = _canonical_phase_assignee(phase["assignee"])
    grant = {
        "version": GRANT_VERSION,
        "grant_id": grant_id,
        "issued_at": int(time.time()) if issued_at is None else int(issued_at),
        "expires_at": int(expires_at),
        "board": _main_db_identity(conn),
        "task": task,
        "phases": phase_rows,
        "allowed_source_paths": sorted(set(allowed_source_paths)),
        "max_runs": 2,
    }
    _validate_grant(grant)
    return grant


def grant_reference(grant: dict[str, Any]) -> dict[str, str]:
    return {"grant_id": grant["grant_id"], "digest": grant_digest(grant)}


def _validate_reference(ref: Any) -> dict[str, str]:
    if not isinstance(ref, dict) or set(ref) != _REF_KEYS:
        raise TaskExecutionGrantError("invalid Grant reference")
    if not isinstance(ref["grant_id"], str) or not _GRANT_ID.fullmatch(ref["grant_id"]):
        raise TaskExecutionGrantError("invalid Grant reference id")
    if not isinstance(ref["digest"], str) or not _SHA.fullmatch(ref["digest"]):
        raise TaskExecutionGrantError("invalid Grant reference digest")
    return {"grant_id": ref["grant_id"], "digest": ref["digest"]}


def _receipt_payload(grant: dict[str, Any]) -> dict[str, Any]:
    return {"version": RECEIPT_VERSION, "digest": grant_digest(grant), "grant": grant}


def _parse_issued_payload(raw: Any) -> tuple[dict[str, Any], dict[str, str]]:
    payload = _json_object(raw, label="Grant issuance")
    if set(payload) != {"version", "digest", "grant"} or payload["version"] != RECEIPT_VERSION:
        raise TaskExecutionGrantError("malformed Grant issuance receipt")
    grant = payload["grant"]
    _validate_grant(grant)
    digest = grant_digest(grant)
    if payload["digest"] != digest:
        raise TaskExecutionGrantError("Grant issuance digest mismatch")
    return grant, {"grant_id": grant["grant_id"], "digest": digest}


def _issued_record(
    conn: sqlite3.Connection, ref: dict[str, str],
) -> tuple[dict[str, Any], dict[str, str]]:
    ref = _validate_reference(ref)
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE kind = ? ORDER BY id",
        (ISSUED_EVENT,),
    ).fetchall()
    matches = []
    for row in rows:
        grant, stored_ref = _parse_issued_payload(row["payload"])
        if stored_ref == ref:
            matches.append((grant, stored_ref))
    if len(matches) != 1:
        raise TaskExecutionGrantError("Grant issuance is missing or ambiguous")
    return matches[0]


def _terminal_exists(conn: sqlite3.Connection, ref: dict[str, str]) -> bool:
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE kind = ? ORDER BY id",
        (TERMINAL_EVENT,),
    ).fetchall()
    for row in rows:
        payload = _json_object(row["payload"], label="Grant terminal receipt")
        if payload.get("grant_id") == ref["grant_id"] and payload.get("digest") == ref["digest"]:
            return True
    return False


def _consumption_rows(
    conn: sqlite3.Connection, task_id: str, ref: dict[str, str],
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT run_id, payload FROM task_events "
        "WHERE task_id = ? AND kind = ? ORDER BY id",
        (task_id, CONSUMED_EVENT),
    ).fetchall()
    receipts = []
    for row in rows:
        payload = _json_object(row["payload"], label="Grant consumption")
        if payload.get("grant_id") != ref["grant_id"] or payload.get("digest") != ref["digest"]:
            continue
        if set(payload) != _RUN_RECEIPT_KEYS or row["run_id"] != payload["run_id"]:
            raise TaskExecutionGrantError("malformed Grant consumption receipt")
        receipts.append(payload)
    for index, receipt in enumerate(receipts):
        if receipt["phase_index"] != index:
            raise TaskExecutionGrantError("Grant phases were not consumed in order")
    return receipts


def _validate_prior_grant_run(conn, grant, receipt):
    """Require durable identity, a closed Run and positive retirement evidence."""
    _validate_durable_run_receipt(conn, receipt)
    run = conn.execute(
        "SELECT status, outcome, ended_at, worker_pid, worker_started_at FROM task_runs WHERE id = ?",
        (receipt["run_id"],),
    ).fetchone()
    terminal_states = {"completed", "review_requested", "changes_requested", "blocked", "scheduled",
                       "crashed", "gave_up", "rate_limited", "reclaimed", "stale", "timed_out",
                       "spawn_failed", "workspace_failed"}
    terminal_statuses = terminal_states | {"done", "review", "ready", "todo"}
    if (run is None or run["status"] not in terminal_statuses or run["outcome"] not in terminal_states
            or run["ended_at"] is None or run["worker_pid"] is not None
            or run["worker_started_at"] is not None):
        raise TaskExecutionGrantError("Prior Grant Run is not demonstrably retired")
    proofs = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? "
        "AND kind = 'terminal_worker_reaped' ORDER BY id",
        (grant["task"]["id"], receipt["run_id"]),
    ).fetchall()
    if len(proofs) != 1:
        raise TaskExecutionGrantError("Prior Grant Worker retirement is unknown")
    proof = _json_object(proofs[0]["payload"], label="Grant Worker retirement")
    if (type(proof.get("pid")) is not int or proof["pid"] < 1
            or not proof.get("worker_started_at") or proof["worker_started_at"] == "unverified"
            or not (proof.get("terminated") is True or proof.get("already_gone") is True)):
        raise TaskExecutionGrantError("Prior Grant Worker retirement is unknown")


def _validate_prior_grants(conn, new_ref):
    """Audit the immutable Board ledger before allowing a subsequent issuance."""
    events = conn.execute(
        "SELECT id, task_id, run_id, kind, payload FROM task_events "
        "WHERE kind IN (?, ?, ?) ORDER BY id", (ISSUED_EVENT, CONSUMED_EVENT, TERMINAL_EVENT),
    ).fetchall()
    grants = {}
    for event in events:
        if event["kind"] != ISSUED_EVENT:
            continue
        grant, ref = _parse_issued_payload(event["payload"])
        if (grant["grant_id"] in grants or grant["grant_id"] == new_ref["grant_id"]
                or event["task_id"] != grant["task"]["id"] or event["run_id"] is not None
                or grant["board"] != _main_db_identity(conn)):
            raise TaskExecutionGrantError("Prior Grant issuance identity conflicts")
        grants[grant["grant_id"]] = {"grant": grant, "ref": ref, "id": event["id"],
                                      "receipts": [], "terminals": []}
    for event in events:
        if event["kind"] == ISSUED_EVENT:
            continue
        payload = _json_object(event["payload"], label="Prior Grant ledger event")
        grant_id = payload.get("grant_id")
        prior = grants.get(grant_id) if isinstance(grant_id, str) else None
        if (prior is None or payload.get("digest") != prior["ref"]["digest"]
                or event["task_id"] != prior["grant"]["task"]["id"]
                or event["id"] <= prior["id"]):
            raise TaskExecutionGrantError("Prior Grant ledger identity conflicts")
        if event["kind"] == CONSUMED_EVENT:
            receipt = _validate_run_receipt_shape(payload)
            if event["run_id"] != receipt["run_id"] or receipt["task_id"] != event["task_id"]:
                raise TaskExecutionGrantError("Prior Grant consumption conflicts")
            prior["receipts"].append((event["id"], receipt))
        else:
            prior["terminals"].append((event, payload))
    task_runs = {}
    history = list(grants.values())
    for index, prior in enumerate(history):
        _validate_prior_grant_terminal(conn, prior, task_runs)
        if index + 1 < len(history) and prior["terminals"][0][0]["id"] >= history[index + 1]["id"]:
            raise TaskExecutionGrantError("Prior Grants overlap in the Board ledger")
    for task_id, run_ids in task_runs.items():
        actual = {r[0] for r in conn.execute("SELECT id FROM task_runs WHERE task_id = ?", (task_id,))}
        if actual != run_ids:
            raise TaskExecutionGrantError("Prior Grant Task has unaccounted Run history")


def _validate_prior_grant_terminal(conn, prior, task_runs):
    grant, receipts, terminals = prior["grant"], prior["receipts"], prior["terminals"]
    if len(terminals) != 1:
        raise TaskExecutionGrantError("Prior Grant is active or terminal evidence is ambiguous")
    event, terminal = terminals[0]
    keys = {"grant_id", "digest", "phase_index", "run_id", "outcome", "detail"}
    outcome = terminal.get("outcome")
    if (set(terminal) != keys or not isinstance(outcome, str) or not outcome.strip()
            or "unknown" in outcome.lower() or type(terminal.get("phase_index")) is not int
            or event["run_id"] != terminal.get("run_id")
            or (terminal.get("detail") is not None and not isinstance(terminal["detail"], str))):
        raise TaskExecutionGrantError("Prior Grant terminal integrity is unknown")
    if len(receipts) > grant["max_runs"]:
        raise TaskExecutionGrantError("Prior Grant has excessive consumption")
    task = conn.execute(
        "SELECT status, current_run_id, claim_lock, claim_expires, worker_pid, worker_started_at "
        "FROM tasks WHERE id = ?",
        (grant["task"]["id"],),
    ).fetchone()
    if (task is None or task["status"] == "running" or task["current_run_id"] is not None
            or task["claim_lock"] is not None or task["claim_expires"] is not None
            or task["worker_pid"] is not None or task["worker_started_at"] is not None):
        raise TaskExecutionGrantError("Prior Grant Task custody is not quiescent")
    if conn.execute(
        "SELECT 1 FROM task_events WHERE task_id = ? "
        "AND kind IN ('owner_admitted', 'owner_admission_bound') LIMIT 1",
        (grant["task"]["id"],),
    ).fetchone():
        # Reaping a submitter PID does not prove the Owner's managed Worker tree retired.
        raise TaskExecutionGrantError("Prior Grant Owner custody retirement is unknown")
    run_ids = task_runs.setdefault(grant["task"]["id"], set())
    for index, (event_id, receipt) in enumerate(receipts):
        if (event_id >= event["id"] or receipt["phase_index"] != index
                or receipt["phase_name"] != grant["phases"][index]["name"]
                or receipt["run_id"] in run_ids):
            raise TaskExecutionGrantError("Prior Grant consumption order conflicts")
        _validate_prior_grant_run(conn, grant, receipt)
        run_ids.add(receipt["run_id"])
    expected_phase = len(receipts) - 1
    expected_run = receipts[-1][1]["run_id"] if receipts else None
    if terminal["phase_index"] != expected_phase or terminal["run_id"] != expected_run:
        raise TaskExecutionGrantError("Prior Grant terminal does not bind its final Run")


def issue_task_execution_grant(
    conn: sqlite3.Connection, grant: dict[str, Any], *, now: Optional[int] = None,
) -> dict[str, str]:
    """Persist one exact Grant.  No production surface calls this function."""
    _validate_grant(grant)
    now = int(time.time()) if now is None else int(now)
    ref = grant_reference(grant)
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd

    with kb.write_txn(conn):
        if getattr(kbd, "BOARD_EXECUTION_ENABLED", None) is not False:
            raise TaskExecutionGrantError("Grant issuance requires the global D gate to remain closed")
        if grant["board"] != _main_db_identity(conn):
            raise TaskExecutionGrantError("Grant Board identity changed before issuance")
        task_binding, _identity = _task_identity(conn, grant["task"]["id"])
        if task_binding != grant["task"]:
            raise TaskExecutionGrantError("Grant Task identity changed before issuance")
        if not (grant["issued_at"] <= now < grant["expires_at"]):
            raise TaskExecutionGrantError("Grant is not live at issuance")
        _validate_prior_grants(conn, ref)
        task = conn.execute(
            "SELECT status, assignee, claim_lock, current_run_id, worker_pid "
            "FROM tasks WHERE id = ?",
            (grant["task"]["id"],),
        ).fetchone()
        if (
            task is None
            or task["status"] != "blocked"
            or task["assignee"] is not None
            or task["claim_lock"] is not None
            or task["current_run_id"] is not None
            or task["worker_pid"] is not None
        ):
            raise TaskExecutionGrantError("Grant Task is not the exact inert blocked Task")
        if conn.execute(
            "SELECT 1 FROM task_runs WHERE task_id = ? LIMIT 1",
            (grant["task"]["id"],),
        ).fetchone():
            raise TaskExecutionGrantError("Grant Task already has execution history")
        if not kb._parents_satisfied(conn, grant["task"]["id"]):
            raise TaskExecutionGrantError("Grant Task dependencies are not terminal")
        if conn.execute(
            "SELECT 1 FROM tasks WHERE status = 'running' LIMIT 1"
        ).fetchone():
            raise TaskExecutionGrantError("Board has another running Task")
        kb._append_event(
            conn,
            grant["task"]["id"],
            ISSUED_EVENT,
            _receipt_payload(grant),
        )
    return ref


def active_task_execution_grant(
    conn: sqlite3.Connection, *, now: Optional[int] = None,
) -> Optional[tuple[dict[str, Any], dict[str, str]]]:
    """Return the Board's one live/in-flight Grant, failing closed on ambiguity."""
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE kind = ? ORDER BY id",
        (ISSUED_EVENT,),
    ).fetchall()
    active = []
    for row in rows:
        grant, ref = _parse_issued_payload(row["payload"])
        if _terminal_exists(conn, ref):
            continue
        # Nonterminal history remains authoritative even after its deadline.
        # The exact dispatcher observation below records expiry durably; until
        # then sibling mutation stays fail closed instead of silently reopening.
        _consumption_rows(conn, grant["task"]["id"], ref)
        active.append((grant, ref))
    if len(active) > 1:
        raise TaskExecutionGrantError("multiple active TaskExecutionGrants on one Board")
    return active[0] if active else None


def settle_expired_task_execution_grant(
    conn: sqlite3.Connection,
    ref: dict[str, str],
    *,
    task_id: str,
    now: Optional[int] = None,
) -> bool:
    """Durably terminalize an expired, non-running Grant when dispatch observes it."""
    now = int(time.time()) if now is None else int(now)
    ref = _validate_reference(ref)
    from hermes_cli import kanban_db as kb

    with kb.write_txn(conn):
        grant, stored_ref = _issued_record(conn, ref)
        if stored_ref != ref or grant["task"]["id"] != task_id:
            raise TaskExecutionGrantError("expiry settlement targets another Task")
        if grant["board"] != _main_db_identity(conn):
            raise TaskExecutionGrantError("Grant Board identity drifted during expiry settlement")
        if _terminal_exists(conn, ref) or now < grant["expires_at"]:
            return False
        receipts = _consumption_rows(conn, grant["task"]["id"], ref)
        if receipts:
            last = receipts[-1]
            task = conn.execute(
                "SELECT status, current_run_id, claim_lock FROM tasks WHERE id = ?",
                (grant["task"]["id"],),
            ).fetchone()
            if (task is not None and task["status"] == "running"
                    and task["current_run_id"] == last["run_id"]
                    and task["claim_lock"] == last["claim_lock"]):
                return False
            return mark_terminal(
                conn,
                last,
                outcome="expired",
                detail="Grant expired before the next exact Run was consumed",
            )
        kb._append_event(
            conn,
            grant["task"]["id"],
            TERMINAL_EVENT,
            {
                "grant_id": ref["grant_id"],
                "digest": ref["digest"],
                "phase_index": -1,
                "run_id": None,
                "outcome": "expired",
                "detail": "Grant expired before its first Run was consumed",
            },
        )
        return True


def assert_no_grant_sibling_mutation(
    conn: sqlite3.Connection, task_id: Optional[str], operation: str,
) -> None:
    """Freeze direct target and sibling execution mutations while a Grant is active."""
    active = active_task_execution_grant(conn)
    if active is None:
        return
    grant, _ref = active
    scope = "target" if task_id == grant["task"]["id"] else "sibling"
    raise PermissionError(
        f"{operation} refused for {scope} mutation while "
        f"TaskExecutionGrantV1 owns {grant['task']['id']}"
    )


def peek_next_phase(
    conn: sqlite3.Connection, ref: dict[str, str], *, now: Optional[int] = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read-only preview; :func:`consume_task_execution_grant` rechecks under IMMEDIATE."""
    now = int(time.time()) if now is None else int(now)
    grant, ref = _issued_record(conn, ref)
    if _terminal_exists(conn, ref) or now >= grant["expires_at"]:
        raise TaskExecutionGrantError("Grant is expired or terminal")
    receipts = _consumption_rows(conn, grant["task"]["id"], ref)
    if len(receipts) >= grant["max_runs"]:
        raise TaskExecutionGrantError("Grant has no remaining Run")
    return grant, grant["phases"][len(receipts)]


def _phase_is_clear(
    conn: sqlite3.Connection,
    task_id: str,
    phase_index: int,
    receipts: list[dict[str, Any]],
) -> bool:
    """Require the exact prior phase to be closed and its process proven gone."""
    from hermes_cli import kanban_db as kb

    if phase_index == 0:
        return kb._strict_dispatch_clear(conn, task_id)
    rows = conn.execute(
        "SELECT id, outcome, ended_at, worker_pid, worker_started_at "
        "FROM task_runs WHERE task_id = ? ORDER BY id",
        (task_id,),
    ).fetchall()
    if len(rows) != phase_index:
        return False
    previous = rows[-1]
    receipt = receipts[-1]
    if (
        previous["id"] != receipt["run_id"]
        or previous["outcome"] != "review_requested"
        or previous["ended_at"] is None
    ):
        return False
    pid = previous["worker_pid"]
    if pid is None:
        proof = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? "
            "AND kind = 'terminal_worker_reaped' ORDER BY id DESC LIMIT 1",
            (task_id, previous["id"]),
        ).fetchone()
        if proof is None:
            return False
        try:
            payload = _json_object(proof["payload"], label="terminal worker retirement")
        except TaskExecutionGrantError:
            return False
        return bool(payload.get("terminated") or payload.get("already_gone"))
    fingerprint = previous["worker_started_at"]
    if fingerprint is None:
        return False
    from hermes_cli.kanban_db_dispatch import _worker_alive

    if _worker_alive(int(pid), fingerprint):
        return False
    cleared = conn.execute(
        "UPDATE task_runs SET worker_pid = NULL, worker_started_at = NULL "
        "WHERE id = ? AND worker_pid = ? AND worker_started_at = ?",
        (previous["id"], int(pid), fingerprint),
    )
    return cleared.rowcount == 1


def consume_task_execution_grant(
    conn: sqlite3.Connection,
    ref: dict[str, str],
    *,
    task_id: str,
    ttl_seconds: Optional[int] = None,
    now: Optional[int] = None,
) -> tuple[Any, dict[str, Any]]:
    """Atomically bind the next exact phase, open its Run, and consume it once."""
    now = int(time.time()) if now is None else int(now)
    ref = _validate_reference(ref)
    from hermes_cli import kanban_db as kb

    with kb.write_txn(conn):
        grant, stored_ref = _issued_record(conn, ref)
        if stored_ref != ref or task_id != grant["task"]["id"]:
            raise TaskExecutionGrantError("Grant targets another Task")
        if grant["board"] != _main_db_identity(conn):
            raise TaskExecutionGrantError("Grant Board identity drifted")
        task_binding, _identity = _task_identity(conn, task_id)
        if task_binding != grant["task"]:
            raise TaskExecutionGrantError("Grant Task identity drifted")
        if _terminal_exists(conn, ref) or not (grant["issued_at"] <= now < grant["expires_at"]):
            raise TaskExecutionGrantError("Grant is expired or terminal")
        receipts = _consumption_rows(conn, task_id, ref)
        if len(receipts) >= grant["max_runs"]:
            raise TaskExecutionGrantError("Grant is already fully consumed")
        phase_index = len(receipts)
        phase = grant["phases"][phase_index]
        task = kb.get_task(conn, task_id)
        if task is None or task.status != phase["lane"] or task.claim_lock is not None:
            raise TaskExecutionGrantError("Task lane or claim changed before Grant consumption")
        if not kb._parents_satisfied(conn, task_id) or not _phase_is_clear(
            conn,
            task_id,
            phase_index,
            receipts,
        ):
            raise TaskExecutionGrantError("Task is not clear for the exact Grant Run")
        if phase_index == 0:
            if task.assignee is not None:
                raise TaskExecutionGrantError("inert Developer Task was assigned outside the Grant")
        else:
            previous = receipts[-1]
            run = conn.execute(
                "SELECT outcome, ended_at FROM task_runs WHERE id = ? AND task_id = ?",
                (previous["run_id"], task_id),
            ).fetchone()
            if (
                run is None
                or run["outcome"] != "review_requested"
                or run["ended_at"] is None
                or task.assignee != phase["assignee"]
            ):
                raise TaskExecutionGrantError("Reviewer phase lacks the exact Developer handoff")
        conn.execute(
            "UPDATE tasks SET assignee = ?, model_override = ?, provider_override = ?, "
            "reasoning_effort = ?, max_runtime_seconds = ? WHERE id = ?",
            (
                phase["assignee"],
                phase["model"],
                phase["provider"],
                phase["reasoning_effort"],
                phase["max_runtime_seconds"],
                task_id,
            ),
        )
        lock = (
            f"{kb._claimer_id()}:grant:"
            f"{ref['grant_id']}:{phase_index}:{os.getpid()}"
        )
        ttl = kb._resolve_claim_ttl_seconds(ttl_seconds)
        expires = now + min(ttl, phase["max_runtime_seconds"])
        run_id = kb._claim_and_open_run(
            conn,
            task_id,
            phase["lane"],
            lock,
            expires,
            now,
            event_extra={
                "source_status": phase["lane"],
                "task_execution_grant": ref,
                "grant_phase": phase["name"],
            },
        )
        if run_id is None:
            raise TaskExecutionGrantError("Grant claim compare-and-swap lost")
        receipt = {
            "grant_id": ref["grant_id"],
            "digest": ref["digest"],
            "task_id": task_id,
            "phase_index": phase_index,
            "phase_name": phase["name"],
            "run_id": int(run_id),
            "claim_lock": lock,
            "consumed_at": now,
        }
        kb._append_event(
            conn,
            task_id,
            CONSUMED_EVENT,
            receipt,
            run_id=run_id,
        )
        claimed = kb.get_task(conn, task_id)
        if claimed is None:
            raise TaskExecutionGrantError("Grant claim disappeared before commit")
    return claimed, receipt


def _validate_run_receipt_shape(receipt: Any) -> dict[str, Any]:
    if not isinstance(receipt, dict) or set(receipt) != _RUN_RECEIPT_KEYS:
        raise TaskExecutionGrantError("invalid Grant Run receipt")
    for key in ("grant_id", "digest", "task_id", "phase_name", "claim_lock"):
        if not isinstance(receipt[key], str) or not receipt[key]:
            raise TaskExecutionGrantError("Grant Run receipt has an invalid string field")
    for key in ("phase_index", "run_id", "consumed_at"):
        if type(receipt[key]) is not int or receipt[key] < 0:
            raise TaskExecutionGrantError("Grant Run receipt has an invalid integer field")
    if receipt["run_id"] < 1 or receipt["consumed_at"] < 1:
        raise TaskExecutionGrantError("Grant Run receipt has an invalid durable identity")
    return dict(receipt)


def run_receipt_for_task(
    conn: sqlite3.Connection, task_id: str, run_id: int,
) -> Optional[dict[str, Any]]:
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind = ? ORDER BY id",
        (task_id, int(run_id), CONSUMED_EVENT),
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise TaskExecutionGrantError("Grant Run receipt is ambiguous")
    return _validate_run_receipt_shape(_json_object(rows[0]["payload"], label="Grant Run receipt"))


def validate_run_receipt(
    conn: sqlite3.Connection,
    receipt: dict[str, Any],
    *,
    require_current: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify the durable receipt and, by default, its current live claim."""
    receipt, ref, grant, phase = _validate_durable_run_receipt(conn, receipt)
    if not require_current:
        return grant, phase
    task_binding, _identity = _task_identity(conn, receipt["task_id"])
    if task_binding != grant["task"]:
        raise TaskExecutionGrantError("Grant Task identity drifted after consumption")
    if _terminal_exists(conn, ref):
        raise TaskExecutionGrantError("Grant Run is already terminal")
    task = conn.execute(
        "SELECT status, assignee, current_run_id, claim_lock, model_override, "
        "provider_override, reasoning_effort, max_runtime_seconds "
        "FROM tasks WHERE id = ?",
        (receipt["task_id"],),
    ).fetchone()
    run = conn.execute(
        "SELECT status FROM task_runs WHERE id = ?",
        (receipt["run_id"],),
    ).fetchone()
    if (
        task is None
        or task["status"] != "running"
        or task["assignee"] != phase["assignee"]
        or task["model_override"] != phase["model"]
        or task["provider_override"] != phase["provider"]
        or task["reasoning_effort"] != phase["reasoning_effort"]
        or task["max_runtime_seconds"] != phase["max_runtime_seconds"]
        or task["current_run_id"] != receipt["run_id"]
        or task["claim_lock"] != receipt["claim_lock"]
        or run["status"] != "running"
    ):
        raise TaskExecutionGrantError("Grant Run is no longer the current exact claim")
    return grant, phase


def _validate_durable_run_receipt(
    conn: sqlite3.Connection,
    receipt: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str], dict[str, Any], dict[str, Any]]:
    """Verify immutable Grant/Board/consumption/Run identity.

    Unlike :func:`validate_run_receipt`, this deliberately does not re-hash
    the mutable live Task row.  Failure settlement uses this narrower proof so
    Task drift cannot roll back the very run closure that records the drift as
    a non-success terminal outcome.
    """
    receipt = _validate_run_receipt_shape(receipt)
    ref = {"grant_id": receipt["grant_id"], "digest": receipt["digest"]}
    grant, _stored = _issued_record(conn, ref)
    if grant["board"] != _main_db_identity(conn) or grant["task"]["id"] != receipt["task_id"]:
        raise TaskExecutionGrantError("Grant Run belongs to another Board or Task")
    receipts = _consumption_rows(conn, receipt["task_id"], ref)
    if receipt not in receipts:
        raise TaskExecutionGrantError("Grant Run receipt is not in the durable ledger")
    index = receipt["phase_index"]
    if index >= len(grant["phases"]) or grant["phases"][index]["name"] != receipt["phase_name"]:
        raise TaskExecutionGrantError("Grant Run phase identity mismatch")
    if not (grant["issued_at"] <= receipt["consumed_at"] < grant["expires_at"]):
        raise TaskExecutionGrantError("Grant was not live when the Run was consumed")
    phase = grant["phases"][index]
    run = conn.execute(
        "SELECT task_id, profile, claim_lock FROM task_runs WHERE id = ?",
        (receipt["run_id"],),
    ).fetchone()
    if (
        run is None
        or run["task_id"] != receipt["task_id"]
        or run["profile"] != phase["assignee"]
        or run["claim_lock"] != receipt["claim_lock"]
    ):
        raise TaskExecutionGrantError("Grant Run row identity mismatch")
    return receipt, ref, grant, phase


def validate_spawn_receipt(board_db: Path | str, receipt: dict[str, Any]) -> None:
    """Reopen the exact Board and revalidate a Run at a process-spawn boundary."""
    board_path = Path(board_db).resolve(strict=True)
    with closing(sqlite3.connect(board_path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        validate_run_receipt(conn, receipt)


def _source_boundary_paths(
    conn: sqlite3.Connection,
    grant: dict[str, Any],
    *,
    verify_checkout: bool,
    timeout: int,
) -> tuple[str, ...]:
    _validate_grant(grant)
    try:
        from hermes_cli import kanban_db_workspace as kbw

        admission = kbw._created_workspace_admission(conn, grant["task"]["id"])
        if not isinstance(admission, dict):
            raise TaskExecutionGrantError("Grant source boundary lacks workspace admission")
        workspace = Path(admission["workspace_path"])
        if workspace.resolve(strict=True) != workspace:
            raise TaskExecutionGrantError("Grant workspace path identity drifted")
        if verify_checkout:
            kbw._verify_admitted_checkout(workspace, admission, initial=False)
        # This is the publishable-source CAS, not a filesystem sandbox: ignored
        # test/build artifacts cannot enter the candidate commit or its review.
        commands = (
            (
                "diff",
                "--name-only",
                "--no-renames",
                "-z",
                admission["base_commit"],
                "HEAD",
                "--",
            ),
            (
                "diff",
                "--name-only",
                "--no-renames",
                "-z",
                "--cached",
                admission["base_commit"],
                "--",
            ),
            ("diff", "--name-only", "--no-renames", "-z", admission["base_commit"], "--"),
            ("ls-files", "--others", "--exclude-standard", "-z", "--"),
        )
        changed: set[str] = set()
        for args in commands:
            result = kbw._git(workspace, *args, timeout=timeout)
            if result.returncode != 0 or not isinstance(result.stdout, str):
                raise TaskExecutionGrantError("Grant source boundary Git inspection failed")
            changed.update(path for path in result.stdout.split("\0") if path)
        flags = kbw._git(workspace, "ls-files", "-v", "-z", "--", timeout=timeout)
        if flags.returncode != 0 or not isinstance(flags.stdout, str):
            raise TaskExecutionGrantError("Grant source boundary Git index inspection failed")
        unsafe_flags = [
            entry for entry in flags.stdout.split("\0")
            if entry and (entry[0].islower() or entry.startswith("S "))
        ]
        if unsafe_flags:
            raise TaskExecutionGrantError("Grant source boundary has hidden Git index state")
    except TaskExecutionGrantError:
        raise
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise TaskExecutionGrantError("Grant source boundary is UNKNOWN") from exc

    allowed = set(grant["allowed_source_paths"])
    outside = sorted(changed - allowed)
    if outside:
        detail = ", ".join(repr(path) for path in outside[:5])
        raise TaskExecutionGrantError(f"Grant source boundary exceeded by {detail}")
    return tuple(sorted(changed))


def validate_source_boundary(
    conn: sqlite3.Connection,
    grant: dict[str, Any],
) -> tuple[str, ...]:
    """Fully prove checkout identity and exact allowed changed paths.

    Callers run this before opening the Board writer transaction.  The commit
    boundary then repeats only the two bounded changed-path queries through
    :func:`_revalidate_source_boundary`.
    """
    return _source_boundary_paths(conn, grant, verify_checkout=True, timeout=30)


def _revalidate_source_boundary(
    conn: sqlite3.Connection,
    grant: dict[str, Any],
    expected_paths: tuple[str, ...],
) -> None:
    """Cheap final filesystem CAS while the Board writer transaction is held."""
    current = _source_boundary_paths(conn, grant, verify_checkout=False, timeout=5)
    if current != expected_paths:
        raise TaskExecutionGrantError("Grant source boundary changed before commit")


def _transition_state(
    conn: sqlite3.Connection,
    task_id: str,
    operation: str,
    *,
    expected_run_id: Optional[int],
    reviewer: Optional[str] = None,
) -> Optional[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
    """Return the exact receipt/Grant/phase after non-filesystem checks."""
    active = active_task_execution_grant(conn)
    if active is None:
        return None
    if active[0]["task"]["id"] != task_id:
        raise PermissionError(
            f"{operation} refused for sibling mutation while "
            f"TaskExecutionGrantV1 owns {active[0]['task']['id']}"
        )
    if expected_run_id is None:
        raise PermissionError(f"{operation} requires the exact Grant Run identity")
    receipt = run_receipt_for_task(conn, task_id, expected_run_id)
    if receipt is None:
        raise PermissionError(f"{operation} lacks a TaskExecutionGrantV1 consumption")
    grant, phase = validate_run_receipt(conn, receipt)
    index = receipt["phase_index"]
    if operation == "request_review":
        if index + 1 >= len(grant["phases"]):
            raise PermissionError("final Grant phase cannot request another review")
        expected = grant["phases"][index + 1]
        if expected["lane"] != "review" or reviewer != expected["assignee"]:
            raise PermissionError("review handoff differs from the exact Grant Reviewer")
    elif operation == "complete":
        if index != len(grant["phases"]) - 1 or phase["lane"] != "review":
            raise PermissionError("TaskExecutionGrantV1 requires the independent Reviewer Run")
    elif operation == "request_changes":
        if index != len(grant["phases"]) - 1 or phase["lane"] != "review":
            raise PermissionError("only the exact Grant Reviewer may request changes")
    return receipt, grant, phase


def prepare_transition(
    conn: sqlite3.Connection,
    task_id: str,
    operation: str,
    *,
    expected_run_id: Optional[int],
    reviewer: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Build a full source proof before the lifecycle writer transaction."""
    state = _transition_state(
        conn,
        task_id,
        operation,
        expected_run_id=expected_run_id,
        reviewer=reviewer,
    )
    if state is None or operation not in {"request_review", "complete"}:
        return None
    receipt, grant, _phase = state
    ref = grant_reference(grant)
    return {
        "grant_id": ref["grant_id"],
        "digest": ref["digest"],
        "task_id": task_id,
        "operation": operation,
        "run_id": receipt["run_id"],
        "changed_paths": list(validate_source_boundary(conn, grant)),
    }


def validate_transition(
    conn: sqlite3.Connection,
    task_id: str,
    operation: str,
    *,
    expected_run_id: Optional[int],
    reviewer: Optional[str] = None,
    source_boundary_proof: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Enforce ordered lifecycle semantics when *task_id* is Grant-owned."""
    state = _transition_state(
        conn,
        task_id,
        operation,
        expected_run_id=expected_run_id,
        reviewer=reviewer,
    )
    if state is None:
        if source_boundary_proof is not None:
            raise TaskExecutionGrantError("Grant transition lost its active authorization")
        return None
    receipt, grant, _phase = state
    if operation in {"request_review", "complete"}:
        if source_boundary_proof is None:
            # Backward-compatible fail-closed path for internal callers that
            # have not adopted the explicit preflight/commit proof split.
            validate_source_boundary(conn, grant)
        else:
            if (
                not isinstance(source_boundary_proof, dict)
                or set(source_boundary_proof) != _SOURCE_BOUNDARY_PROOF_KEYS
                or source_boundary_proof["grant_id"] != receipt["grant_id"]
                or source_boundary_proof["digest"] != receipt["digest"]
                or source_boundary_proof["task_id"] != task_id
                or source_boundary_proof["operation"] != operation
                or source_boundary_proof["run_id"] != receipt["run_id"]
                or not isinstance(source_boundary_proof["changed_paths"], list)
                or any(not isinstance(path, str) for path in source_boundary_proof["changed_paths"])
            ):
                raise TaskExecutionGrantError("Grant source boundary proof identity mismatch")
            _revalidate_source_boundary(
                conn,
                grant,
                tuple(source_boundary_proof["changed_paths"]),
            )
    return receipt


def mark_terminal(
    conn: sqlite3.Connection,
    receipt: dict[str, Any],
    *,
    outcome: str,
    detail: Optional[str] = None,
) -> bool:
    """Close the exact Grant once; caller already holds the lifecycle transaction."""
    receipt = _validate_run_receipt_shape(receipt)
    ref = {"grant_id": receipt["grant_id"], "digest": receipt["digest"]}
    if _terminal_exists(conn, ref):
        return False
    from hermes_cli import kanban_db as kb

    kb._append_event(
        conn,
        receipt["task_id"],
        TERMINAL_EVENT,
        {
            "grant_id": receipt["grant_id"],
            "digest": receipt["digest"],
            "phase_index": receipt["phase_index"],
            "run_id": receipt["run_id"],
            "outcome": outcome,
            "detail": detail,
        },
        run_id=receipt["run_id"],
    )
    return True


def mark_terminal_for_run(
    conn: sqlite3.Connection,
    task_id: str,
    run_id: Optional[int],
    *,
    outcome: str,
    detail: Optional[str] = None,
) -> bool:
    """Terminalize a consumed Grant when an existing failure path closes its Run."""
    if run_id is None:
        return False
    receipt = run_receipt_for_task(conn, task_id, run_id)
    if receipt is not None:
        ref = {"grant_id": receipt["grant_id"], "digest": receipt["digest"]}
        if _terminal_exists(conn, ref):
            return False
        try:
            # Failure settlement must survive live Task-row drift.  Prove the
            # durable Board, issuance, consumption and Run/claim tuple without
            # re-hashing the mutable Task row.
            _validate_durable_run_receipt(conn, receipt)
        except TaskExecutionGrantError as exc:
            return _terminalize_active_failure_unknown(
                conn,
                task_id,
                run_id,
                receipt=receipt,
                outcome=outcome,
                detail=detail,
                integrity_error=exc,
            )
        return mark_terminal(conn, receipt, outcome=outcome, detail=detail)
    return _terminalize_active_failure_unknown(
        conn,
        task_id,
        run_id,
        receipt=None,
        outcome=outcome,
        detail=detail,
        integrity_error=TaskExecutionGrantError("Grant Run receipt is missing"),
    )


def _terminalize_active_failure_unknown(
    conn: sqlite3.Connection,
    task_id: str,
    run_id: int,
    *,
    receipt: Optional[dict[str, Any]],
    outcome: str,
    detail: Optional[str],
    integrity_error: TaskExecutionGrantError,
) -> bool:
    """Fail closed when failure settlement cannot prove the consumed receipt.

    The active issuance and exact target are still durable authority.  Marking
    that campaign terminal prevents a damaged receipt from reopening or
    advancing the Board after the Run itself has already failed.
    """
    active = active_task_execution_grant(conn)
    if active is None:
        return False
    grant, ref = active
    if grant["task"]["id"] != task_id:
        return False
    if receipt is not None and (
        receipt["grant_id"] != ref["grant_id"] or receipt["digest"] != ref["digest"]
    ):
        integrity_error = TaskExecutionGrantError(
            f"Grant Run receipt identity does not match the active issuance: {integrity_error}"
        )
        receipt = None
    if _terminal_exists(conn, ref):
        return False
    from hermes_cli import kanban_db as kb

    kb._append_event(
        conn,
        task_id,
        TERMINAL_EVENT,
        {
            "grant_id": ref["grant_id"],
            "digest": ref["digest"],
            "phase_index": receipt["phase_index"] if receipt is not None else -1,
            "run_id": run_id,
            "outcome": outcome,
            "detail": detail,
            "receipt_integrity": "unknown",
            "integrity_error": str(integrity_error),
        },
        run_id=run_id,
    )
    return True


def assert_no_grant_history_deletion(
    conn: sqlite3.Connection,
    task_id: str,
    operation: str,
) -> None:
    """Preserve Board-scoped one-shot history after a Grant is terminal."""
    if conn.execute(
        "SELECT 1 FROM task_events WHERE task_id = ? AND kind IN (?, ?, ?) LIMIT 1",
        (task_id, ISSUED_EVENT, CONSUMED_EVENT, TERMINAL_EVENT),
    ).fetchone() is not None:
        raise PermissionError(
            f"{operation} refused: TaskExecutionGrantV1 history is immutable"
        )
