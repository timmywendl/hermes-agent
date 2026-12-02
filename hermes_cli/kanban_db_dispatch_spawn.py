"""Claimed-task workspace binding and worker spawn for the Kanban dispatcher.

Split out of ``kanban_db_dispatch`` so the generic dispatcher and the bounded
TaskExecutionGrant path share one claim-to-Popen boundary.
"""

from __future__ import annotations

import inspect
import logging
import sqlite3
from typing import Any, Callable, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Task
    from hermes_cli.kanban_db_dispatch import DispatchResult

_log = logging.getLogger(__name__)


def call_spawn_fn(
    spawn_fn: Callable[..., Optional[int]],
    task: Task,
    workspace: str,
    board: Optional[str],
    *,
    lane: str = "ready",
    execution_grant: Optional[dict[str, Any]] = None,
) -> Optional[int]:
    """Call a worker spawn seam while preserving older test/caller signatures."""
    if lane == "review":
        task.skills = list(dict.fromkeys([*(task.skills or []), "sdlc-review"]))
    try:
        parameters = inspect.signature(spawn_fn).parameters
    except (TypeError, ValueError):
        parameters = {}
    kwargs = {}
    if "board" in parameters:
        kwargs["board"] = board
    if "execution_grant" in parameters:
        kwargs["execution_grant"] = execution_grant
    return spawn_fn(task, workspace, **kwargs)


def _mark_grant_terminal(
    conn: sqlite3.Connection,
    execution_grant: Optional[dict[str, Any]],
    *,
    outcome: str,
    detail: Optional[str] = None,
) -> None:
    if execution_grant is None:
        return
    from hermes_cli import kanban_execution_grant as keg

    keg.mark_terminal(conn, execution_grant, outcome=outcome, detail=detail)


def spawn_claimed_task(
    conn: sqlite3.Connection,
    claimed: Task,
    result: DispatchResult,
    *,
    lane: str,
    board: Optional[str],
    failure_limit: int,
    spawn_fn,
    strict_dispatch: bool,
    execution_grant: Optional[dict[str, Any]] = None,
) -> bool:
    """Resolve, bind and spawn a Task whose exact claim already committed."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_db_workspace as kbw

    try:
        resolved_branch_name = None
        if claimed.workspace_kind == "worktree":
            workspace, resolved_branch_name = kbw._resolve_worktree_workspace(
                claimed, board=board, conn=conn,
            )
        else:
            workspace = kbw.resolve_workspace(claimed, board=board, conn=conn)
    except Exception as exc:  # health: allow BLE001 -- workspace/git boundary: every failure is logged, persisted, and closes the exact claim
        _log.exception(
            "kanban dispatcher: workspace resolution failed for %s",
            claimed.id,
        )
        if kbd._record_task_failure(
            conn, claimed.id, f"workspace: {exc}",
            outcome="spawn_failed", failure_limit=failure_limit, release_claim=True, end_run=True,
            expected_run_id=claimed.current_run_id, expected_claim_lock=claimed.claim_lock,
        ):
            result.auto_blocked.append(claimed.id)
        if execution_grant is not None:
            with kb.write_txn(conn):
                _mark_grant_terminal(
                    conn,
                    execution_grant,
                    outcome="workspace_failed",
                    detail=str(exc),
                )
        return False
    try:
        with kbw._workspace_claim_guard(conn, claimed, workspace, resolved_branch_name) as current:
            if not current:
                _mark_grant_terminal(conn, execution_grant, outcome="claim_drifted")
                return False
            pid = call_spawn_fn(
                spawn_fn if spawn_fn is not None else kbd._default_spawn,
                claimed,
                str(workspace),
                board,
                lane=lane,
                execution_grant=execution_grant,
            )
            if pid:
                kbd._set_worker_pid(
                    conn,
                    claimed.id,
                    int(pid),
                    run_id=claimed.current_run_id,
                    claim_lock=claimed.claim_lock,
                )
        kbw._maybe_emit_scratch_tip(conn, claimed.id, claimed.workspace_kind)
        if not strict_dispatch:
            kb._fire_worker_spawned_hook(conn, claimed, str(workspace), pid, board=board)
        result.spawned.append((claimed.id, claimed.assignee or "", str(workspace)))
        return True
    except Exception as exc:  # health: allow BLE001 -- final spawn boundary: every host/runtime failure is logged and settles the claimed Run
        from tools.process_registry import RestartSafeScopeUnavailable

        infrastructure = isinstance(exc, RestartSafeScopeUnavailable)
        _log.warning(
            "kanban dispatcher: spawn of %s %s: %s",
            claimed.id,
            "deferred because the host cannot place the worker" if infrastructure else "failed",
            exc,
            exc_info=True,
        )
        if kbd._record_task_failure(
            conn, claimed.id, str(exc),
            outcome="spawn_failed", failure_limit=failure_limit, release_claim=True, end_run=True,
            infrastructure=infrastructure,
            expected_run_id=claimed.current_run_id, expected_claim_lock=claimed.claim_lock,
        ):
            result.auto_blocked.append(claimed.id)
        if execution_grant is not None:
            with kb.write_txn(conn):
                _mark_grant_terminal(
                    conn,
                    execution_grant,
                    outcome="spawn_failed",
                    detail=str(exc),
                )
        return False
