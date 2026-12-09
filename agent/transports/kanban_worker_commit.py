"""Claim-bound local commits for isolated Codex worker worktrees."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path, PurePosixPath


def _validate_worker_policy(workspace: Path) -> None:
    from agent.transports.codex_app_server import WORKER_CODEX_BIN_ENV, WORKER_POLICY_ENV, worker_filesystem_permissions

    try:
        pinned = json.loads(os.environ.get(WORKER_POLICY_ENV, ""))
    except (TypeError, ValueError):
        raise ValueError("worker filesystem policy evidence is unavailable") from None
    if pinned != worker_filesystem_permissions(str(workspace), os.environ.get(WORKER_CODEX_BIN_ENV, "codex")):
        raise ValueError("worker filesystem policy differs from current Profile paths")


def _validate_git_environment(workspace: Path) -> None:
    """Do not let a workspace executable or inherited Git override redirect trusted writes."""
    from hermes_platform.resolver import locate_command

    unsafe = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_CONFIG",
              "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_EXEC_PATH", "GIT_NAMESPACE", "GIT_SHALLOW_FILE",
              "GIT_REPLACE_REF_BASE", "GH_TOKEN", "GITHUB_TOKEN"}
    if any(os.environ.get(key) for key in unsafe):
        raise ValueError("trusted commit cannot inherit Git redirection or GitHub credentials")
    for entry in os.get_exec_path():
        if not entry or not Path(entry).is_absolute() or Path(entry).resolve().is_relative_to(workspace):
            raise ValueError("trusted commit PATH includes an untrusted workspace entry")
    command = locate_command("git").command
    if not command or not Path(command[0]).is_absolute() or Path(command[0]).resolve().is_relative_to(workspace):
        raise ValueError("trusted Git executable is unavailable")


def _trusted_git(workspace: Path, git_dir: Path, *args: str, timeout: int = 30):
    from hermes_cli._subprocess_compat import noninteractive_repo_git_env
    from hermes_platform.resolver import locate_command
    from tools.environments.local import hermes_subprocess_env

    command = locate_command("git").command
    if not command:
        raise ValueError("trusted Git executable is unavailable")
    base = hermes_subprocess_env(inherit_credentials=False)
    base["PATH"] = str(Path(command[0]).parent) + os.pathsep + os.defpath
    base.update(GIT_DIR=str(git_dir), GIT_WORK_TREE=str(workspace), GIT_NO_LAZY_FETCH="1")
    env = noninteractive_repo_git_env(workspace, base=base)
    if env is None:
        raise ValueError("trusted Git configuration is unavailable")
    return subprocess.run([*command, "-C", str(workspace), *args], env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                          check=False)


def _reject_git_includes(workspace: Path, git_dir: Path) -> None:
    """Git includes can change between filter discovery and the privileged add."""
    config = _trusted_git(workspace, git_dir, "config", "--includes", "--name-only", "--list", timeout=10)
    if config.returncode != 0 or any(
        name.lower().startswith(("include.", "includeif.")) for name in config.stdout.splitlines()
    ):
        raise ValueError("trusted commit does not accept Git configuration includes")


def _reject_replacement_refs(workspace: Path, git_dir: Path) -> None:
    replacements = _trusted_git(workspace, git_dir, "for-each-ref", "--format=%(refname)", "refs/replace/")
    if replacements.returncode != 0 or replacements.stdout.strip():
        raise ValueError("trusted operation does not accept replacement refs")


def _ordinary_developer_claim(conn, task_id: str, run_id: int, claim_lock: str) -> bool:
    from hermes_cli.kanban_execution_grant import ISSUED_EVENT

    if conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind=?", (task_id, ISSUED_EVENT)).fetchone():
        return False
    rows = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='claimed'",
                        (task_id, run_id)).fetchall()
    if len(rows) != 1:
        return False
    try:
        payload = json.loads(rows[0][0])
    except (TypeError, ValueError):
        return False
    return (isinstance(payload, dict) and payload.get("run_id") == run_id
            and payload.get("lock") == claim_lock and payload.get("source_status") in (None, "ready"))


def commit_worktree(paths: list[str], message: str, author_name: str, author_email: str) -> str:
    """Commit selected workspace files for this worker's current Task and Run.

    The tool writes the existing admitted Git worktree, not a second Board or
    an external repository. It does not push or create a pull request. A lost
    reply is UNKNOWN: inspect the existing commit before taking further action.
    The result reports whether tracked or untracked changes remain after commit;
    preserve pre-existing files and remove only temporary artifacts you created.
    """
    from agent.delegation_context import is_dispatcher_owned_worker_context
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    from hermes_cli import kanban_db_workspace as kbw, kanban_execution_grant as keg

    task_id = os.environ.get("HERMES_KANBAN_TASK", "")
    claim_lock = os.environ.get("HERMES_KANBAN_CLAIM_LOCK", "")
    try:
        run_id = int(os.environ.get("HERMES_KANBAN_RUN_ID", ""))
    except ValueError:
        run_id = 0
    if not task_id or not claim_lock or run_id < 1 or not is_dispatcher_owned_worker_context():
        return json.dumps({"error": "commit requires the original claimed worker Task and Run"})
    if (not isinstance(paths, list) or not paths or len(paths) > 100
            or any(not isinstance(p, str) or not p or p.startswith(("/", "-", ":"))
                   or "\\" in p or "\x00" in p or PurePosixPath(p).as_posix() != p
                   or any(part in (".", "..") or part.casefold() == ".git" for part in p.split("/"))
                   for p in paths) or len(set(paths)) != len(paths)):
        return json.dumps({"error": "commit paths must be distinct literal workspace-relative paths"})
    if any(not isinstance(s, str) or not s.strip() or len(s) > limit or "\n" in s or "\r" in s or "\x00" in s
           for s, limit in ((message, 500), (author_name, 120), (author_email, 254))):
        return json.dumps({"error": "commit message and author identity must be single-line strings"})
    if not re.fullmatch(r"[^\s<>@]+@[^\s<>@]+", author_email):
        return json.dumps({"error": "commit author email is invalid"})
    try:
        with kbc.connect_closing() as conn:
            task = kb.get_task(conn, task_id)
            if not task or task.current_run_id != run_id or task.claim_lock != claim_lock:
                raise ValueError("Task, Run or Claim differs")
            admission = kbw._created_workspace_admission(conn, task_id)
            binding = kbw._read_workspace_binding(conn, task)
            if (not admission or not binding or binding.get("admission") != admission
                    or binding.get("run_id") != run_id or binding.get("claim_lock") != claim_lock):
                raise ValueError("native workspace binding is unavailable")
            workspace = Path(admission["workspace_path"]).resolve(strict=True)
            _validate_worker_policy(workspace)
            _validate_git_environment(workspace)
            kbw._check_workspace_claim(conn, task)
            kbw._verify_admitted_checkout(workspace, admission, initial=False)
            state = keg._transition_state(conn, task_id, "worker_commit", expected_run_id=run_id)
            if state is not None and state[2]["name"] != "developer":
                raise ValueError("only the developer phase may commit")
            if state is None and not _ordinary_developer_claim(conn, task_id, run_id, claim_lock):
                raise ValueError("only the exact ordinary developer claim may commit")
            source_paths = None
            if state is not None:
                allowed = set(state[1]["allowed_source_paths"])
                if not set(paths) <= allowed:
                    raise ValueError("commit paths exceed the Grant")
                source_paths = keg.validate_source_boundary(conn, state[1])
            return _commit_locked(conn, task, admission, paths, message, author_name, author_email,
                                  state, source_paths)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        return json.dumps({"error": f"commit refused or UNKNOWN; inspect before retrying: {exc}"})


def _commit_locked(conn, task, admission, paths, message, author_name, author_email, state, source_paths) -> str:
    from hermes_cli import kanban_db as kb, kanban_db_workspace as kbw, kanban_execution_grant as keg

    workspace = Path(admission["workspace_path"])
    common = Path(admission["common_dir"]).resolve(strict=True)
    git_dir = Path(kbw._required_git(workspace, "rev-parse", "--absolute-git-dir")).resolve(strict=True)
    if git_dir.parent != common / "worktrees":
        raise ValueError("workspace Git directory is not the admitted linked worktree")
    _reject_git_includes(workspace, git_dir)
    _reject_replacement_refs(workspace, git_dir)
    def checked(*args):
        result = _trusted_git(workspace, git_dir, *args)
        if result.returncode != 0:
            raise ValueError("trusted Git identity check failed")
        return result.stdout.strip()

    with kb.write_txn(conn):
        kbw._check_workspace_claim(conn, task)
        if (conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind IN "
                         "('wave2_publication_intent','wave2_push_attempt','wave2_publication_attempt',"
                         "'wave2_publication_recovered')", (task.id, task.current_run_id)).fetchone()
                or (conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind IN "
                                 "('wave2_push_attempt','wave2_publication_attempt')",
                                 (task.id,)).fetchone()
                    and not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='wave2_handoff'",
                                         (task.id,)).fetchone())):
            raise ValueError("commit is unavailable after publication has started")
        kbw._verify_admitted_checkout(workspace, admission, initial=False)
        _reject_git_includes(workspace, git_dir)
        current = keg._transition_state(conn, task.id, "worker_commit", expected_run_id=task.current_run_id)
        if current != state:
            raise ValueError("Grant state changed before commit")
        if state is None and not _ordinary_developer_claim(conn, task.id, task.current_run_id, task.claim_lock):
            raise ValueError("developer claim evidence changed before commit")
        if state is not None:
            keg._revalidate_source_boundary(conn, state[1], source_paths)
        branch = checked("branch", "--show-current")
        if branch != admission["branch_name"]:
            raise ValueError("admitted Git branch changed before commit")
        clean = _trusted_git(workspace, git_dir, "diff", "--cached", "--quiet", "--")
        if clean.returncode != 0:
            raise ValueError("Git index is not clean")
        add = _trusted_git(workspace, git_dir, "--literal-pathspecs", "add", "--", *paths)
        if add.returncode != 0:
            raise ValueError("Git staging failed")
        result = _trusted_git(workspace, git_dir, "-c", f"user.name={author_name}",
                          "-c", f"user.email={author_email}", "-c", "commit.gpgsign=false",
                          "--literal-pathspecs", "commit", "-m", message, "--only", "--", *paths)
        if result.returncode != 0:
            raise ValueError("Git commit failed")
        head = checked("rev-parse", "HEAD")
        status = _trusted_git(workspace, git_dir, "status", "--porcelain", "--untracked-files=all")
        if status.returncode != 0:
            raise ValueError("workspace status is unavailable after commit")
        kbw._check_workspace_claim(conn, task)
        kbw._verify_admitted_checkout(workspace, admission, initial=False)
        if state is not None:
            keg._revalidate_source_boundary(conn, state[1], source_paths)
        kb._append_event(conn, task.id, "worker_local_commit", {"head": head, "paths": paths},
                         run_id=task.current_run_id)
    return json.dumps({"status": "COMMITTED", "head": head, "branch": admission["branch_name"],
                       "workspace_clean": not bool(status.stdout.strip()),
                       "remaining_changes": status.stdout[:4096]})
