"""The worker-scoped MCP equivalent of the publication-intent CLI command."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path


def publication_intent(repo: str, base: str, branch: str, head: str, attempt: bool = False) -> str:
    """Record an intent or reserve the one PR-create attempt for the current Run.

    This is the App Server equivalent of ``hermes kanban publication-intent``.
    It does not grant publication authority beyond the existing task protocol.
    A lost or refused reservation is UNKNOWN: stop and ask an operator to reconcile.
    This worker interface never provides the operator-only reconcile operation.
    """
    from agent.delegation_context import is_dispatcher_owned_worker_context
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    from hermes_cli.kanban_db_workspace import _required_git
    from hermes_cli.kanban_pr_acceptance import publication_ready
    from hermes_cli.kanban_pr_acceptance_store import record_publication_intent

    task_id = os.environ.get("HERMES_KANBAN_TASK", "")
    lock = os.environ.get("HERMES_KANBAN_CLAIM_LOCK", "")
    try:
        run_id = int(os.environ.get("HERMES_KANBAN_RUN_ID", ""))
    except ValueError:
        run_id = 0
    if not task_id or not lock or run_id < 1 or not is_dispatcher_owned_worker_context():
        return json.dumps({"error": "publication requires the original claimed worker Task and Run"})
    if type(attempt) is not bool:
        return json.dumps({"error": "attempt must be a boolean"})
    try:
        with kbc.connect_closing() as conn:
            task = kb.get_task(conn, task_id)
            if not task or not task.workspace_path:
                return json.dumps({"error": "publication workspace unavailable"})
            workspace = Path(task.workspace_path)
            if (_required_git(workspace, "rev-parse", "HEAD") != head
                    or _required_git(workspace, "branch", "--show-current") != branch):
                return json.dumps({"error": "publication HEAD or branch differs from the workspace"})
            values = dict(run_id=run_id, claim_lock=lock, repo=repo, base=base, branch=branch, head=head)
            if not record_publication_intent(conn, task_id, **values):
                return json.dumps({"error": "publication intent refused; stop and ask an operator to reconcile"})
            if attempt:
                if conn.execute(
                    "SELECT 1 FROM task_events WHERE task_id=? AND kind='wave2_publication_attempt'",
                    (task_id,),
                ).fetchone():
                    return json.dumps({"error": "reservation already spent; do not create another PR"})
                if not publication_ready(repo, base, branch, head, assignee=task.assignee):
                    return json.dumps({"error": "publication UNKNOWN; stop and ask an operator to reconcile"})
                if not record_publication_intent(conn, task_id, **values, attempt=True):
                    return json.dumps({"error": "reservation refused or spent; do not create another PR"})
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        return json.dumps({"error": f"publication UNKNOWN; stop and reconcile: {exc}"})
    return json.dumps({"status": "ATTEMPT_RESERVED" if attempt else "INTENT_RECORDED", "task_id": task_id})
