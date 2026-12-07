# health: allow FILE_LINES -- sequential Grant regressions share the existing native Board fixture.
"""TaskExecutionGrantV1 is exact, one-shot, ordered and Board-native."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_execution_grant as keg


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(cwd),
            "-c",
            "user.name=Grant Fixture",
            "-c",
            "user.email=grant@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture
def grant_board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kbd, "BOARD_EXECUTION_ENABLED", False)
    kb.init_db()

    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main", str(source)],
        check=True,
        capture_output=True,
        text=True,
    )
    (source / "README.md").write_text("fixture\n", encoding="utf-8")
    _git(source, "add", "README.md")
    _git(source, "commit", "-m", "fixture")
    _git(source, "remote", "add", "origin", "https://github.com/fixture/project.git")
    admission = {
        "version": 1,
        "repo": "fixture/project",
        "source_root": str(source.resolve()),
        "common_dir": _git(source, "rev-parse", "--path-format=absolute", "--git-common-dir"),
        "remote_url": "https://github.com/fixture/project.git",
        "base_commit": _git(source, "rev-parse", "HEAD"),
        "branch_name": "codex/grant-fixture",
        "workspace_root": str(tmp_path.resolve()),
        "workspace_path": str(tmp_path.resolve() / "worktrees" / "grant-fixture-dev-01"),
    }
    body = json.dumps(
        {
            "root_id": "t_fixture_root",
            "work_key": "fixture-work/v1",
            "task_spec_digest": "a" * 64,
            "task_spec": {
                "instructions": "Change only the approved fixture files.",
                "acceptance_criteria": "Offline fixture passes.",
            },
        },
        sort_keys=True,
    )
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(
            conn,
            title="exact fixture task",
            body=body,
            initial_status="blocked",
            workspace_kind="worktree",
            workspace_path=admission["workspace_path"],
            branch_name=admission["branch_name"],
            workspace_admission=admission,
            project_id="",
            completion_contract="local-only",
            created_by="grant-fixture",
            max_retries=1,
            max_runtime_seconds=120,
        )
    yield {
        "tmp": tmp_path,
        "task_id": task_id,
        "admission": admission,
        "db": kb.kanban_db_path().resolve(),
    }


def _phases():
    return [
        {
            "index": 0,
            "name": "developer",
            "lane": "blocked",
            "assignee": "developer-fixture",
            "provider": "fixture-provider",
            "model": "fixture-developer",
            "reasoning_effort": "high",
            "max_runtime_seconds": 120,
        },
        {
            "index": 1,
            "name": "reviewer",
            "lane": "review",
            "assignee": "reviewer-fixture",
            "provider": "fixture-provider",
            "model": "fixture-reviewer",
            "reasoning_effort": "high",
            "max_runtime_seconds": 120,
        },
    ]


def _materialize_workspace(board) -> Path:
    admission = board["admission"]
    source = Path(admission["source_root"])
    target = Path(admission["workspace_path"])
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        _git(
            source,
            "worktree",
            "add",
            "-b",
            admission["branch_name"],
            str(target),
            admission["base_commit"],
        )
    return target


def _issue(conn, board, *, now=None, expires_at=None):
    now = int(time.time()) if now is None else int(now)
    grant = keg.build_task_execution_grant(
        conn,
        task_id=board["task_id"],
        grant_id="stage-b-fixture-grant-0001",
        issued_at=now,
        expires_at=expires_at if expires_at is not None else now + 600,
        phases=_phases(),
        allowed_source_paths=["src/fixture.py", "tests/test_fixture.py"],
    )
    return grant, keg.issue_task_execution_grant(conn, grant, now=now)


def _record_retired_fixture_worker(conn, run_id: int) -> None:
    """Give the next phase positive, host-independent retirement evidence."""
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE task_runs SET worker_pid = ?, worker_started_at = ? WHERE id = ?",
            (2_147_483_647, "fixture-retired-worker", run_id),
        )


def test_exact_grant_dispatch_consumes_once_and_binds_workspace(grant_board, monkeypatch):
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: lambda _name: True)
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "normal")
    seen = []
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)

        def spawn(task, workspace, *, execution_grant=None):
            seen.append((task.id, workspace, execution_grant))

        result = kbd.dispatch_once(
            conn,
            target_task_id=grant_board["task_id"],
            execution_grant=ref,
            spawn_fn=spawn,
        )
        assert [item[0] for item in result.spawned] == [grant_board["task_id"]]
        assert len(seen) == 1
        receipt = seen[0][2]
        assert receipt["phase_name"] == "developer"
        assert receipt["run_id"] == kb.get_task(conn, grant_board["task_id"]).current_run_id
        assert Path(seen[0][1]).resolve() == Path(grant_board["admission"]["workspace_path"])
        assert keg.validate_run_receipt(conn, receipt)[1]["assignee"] == "developer-fixture"
        with pytest.raises(keg.TaskExecutionGrantError, match="lane|claim"):
            kbd.dispatch_once(
                conn,
                target_task_id=grant_board["task_id"],
                execution_grant=ref,
                spawn_fn=lambda *_args, **_kwargs: pytest.fail("Grant spawned twice"),
            )
        assert conn.execute(
            "SELECT count(*) FROM task_runs WHERE task_id = ?",
            (grant_board["task_id"],),
        ).fetchone()[0] == 1


def test_grant_rejects_windows_absolute_source_path(grant_board):
    with kbc.connect_closing() as conn:
        for path in (r"C:\fixture\escape.py", r"\Windows\System32\escape.py"):
            with pytest.raises(keg.TaskExecutionGrantError, match="repository-relative"):
                keg.build_task_execution_grant(
                    conn,
                    task_id=grant_board["task_id"],
                    grant_id="stage-b-fixture-grant-0001",
                    issued_at=1,
                    expires_at=2,
                    phases=_phases(),
                    allowed_source_paths=[path],
                )


def test_grant_rejects_non_list_source_paths(grant_board):
    with kbc.connect_closing() as conn:
        with pytest.raises(keg.TaskExecutionGrantError, match="must be a list"):
            keg.build_task_execution_grant(
                conn,
                task_id=grant_board["task_id"],
                grant_id="stage-b-fixture-grant-0001",
                issued_at=1,
                expires_at=2,
                phases=_phases(),
                allowed_source_paths="src/fixture.py",
            )


def test_grant_rejects_nonpersistent_board_identity():
    conn = sqlite3.connect(":memory:")
    try:
        with pytest.raises(keg.TaskExecutionGrantError, match="persistent, verifiable"):
            keg._main_db_identity(conn)
    finally:
        conn.close()


def test_two_connections_cannot_double_consume_one_phase(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
    barrier = threading.Barrier(2)

    def consume():
        with kbc.connect_closing() as conn:
            barrier.wait(timeout=5)
            try:
                task, receipt = keg.consume_task_execution_grant(
                    conn,
                    ref,
                    task_id=grant_board["task_id"],
                )
                return ("won", task.current_run_id, receipt["claim_lock"])
            except keg.TaskExecutionGrantError as exc:
                return ("lost", str(exc))

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [future.result(timeout=10) for future in (pool.submit(consume), pool.submit(consume))]
    assert sorted(outcome[0] for outcome in outcomes) == ["lost", "won"]
    with kbc.connect_closing() as conn:
        assert conn.execute(
            "SELECT count(*) FROM task_runs WHERE task_id = ?",
            (grant_board["task_id"],),
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id = ? AND kind = ?",
            (grant_board["task_id"], keg.CONSUMED_EVENT),
        ).fetchone()[0] == 1


def test_two_connections_cannot_issue_competing_grants(grant_board):
    with kbc.connect_closing() as conn:
        now = int(time.time())
        grant = keg.build_task_execution_grant(
            conn,
            task_id=grant_board["task_id"],
            grant_id="stage-b-fixture-grant-race",
            issued_at=now,
            expires_at=now + 600,
            phases=_phases(),
            allowed_source_paths=["src/fixture.py", "tests/test_fixture.py"],
        )
    barrier = threading.Barrier(2)

    def issue():
        with kbc.connect_closing() as conn:
            barrier.wait(timeout=5)
            try:
                return ("won", keg.issue_task_execution_grant(conn, grant, now=now))
            except keg.TaskExecutionGrantError as exc:
                return ("lost", str(exc))

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [future.result(timeout=10) for future in (pool.submit(issue), pool.submit(issue))]
    assert sorted(outcome[0] for outcome in outcomes) == ["lost", "won"]
    with kbc.connect_closing() as conn:
        assert conn.execute(
            "SELECT count(*) FROM task_events WHERE kind = ?",
            (keg.ISSUED_EVENT,),
        ).fetchone()[0] == 1


def test_consumption_ledger_phase_order_is_fail_closed(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        _task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        event = conn.execute(
            "SELECT id, payload FROM task_events WHERE task_id = ? AND kind = ?",
            (grant_board["task_id"], keg.CONSUMED_EVENT),
        ).fetchone()
        payload = json.loads(event["payload"])
        payload["phase_index"] = 1
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE task_events SET payload = ? WHERE id = ?",
                (json.dumps(payload, sort_keys=True), event["id"]),
            )
        with pytest.raises(keg.TaskExecutionGrantError, match="not consumed in order"):
            keg.peek_next_phase(conn, ref)
        assert receipt["phase_index"] == 0


def test_expiry_task_drift_and_board_copy_fail_before_run(grant_board):
    now = int(time.time())
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board, now=now, expires_at=now + 1)
        with pytest.raises(keg.TaskExecutionGrantError, match="expired"):
            keg.consume_task_execution_grant(
                conn,
                ref,
                task_id=grant_board["task_id"],
                now=now + 2,
            )
        assert conn.execute("SELECT count(*) FROM task_runs").fetchone()[0] == 0
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET title = 'drifted' WHERE id = ?",
                (grant_board["task_id"],),
            )
        with pytest.raises(keg.TaskExecutionGrantError, match="identity drifted"):
            keg.consume_task_execution_grant(
                conn,
                ref,
                task_id=grant_board["task_id"],
                now=now,
            )
        assert conn.execute("SELECT count(*) FROM task_runs").fetchone()[0] == 0

    copied = grant_board["tmp"] / "copied-board.db"
    shutil.copy2(grant_board["db"], copied)
    with kbc.connect_closing(copied) as copied_conn:
        with pytest.raises(keg.TaskExecutionGrantError, match="Board identity"):
            keg.consume_task_execution_grant(
                copied_conn,
                ref,
                task_id=grant_board["task_id"],
                now=now,
            )
        assert copied_conn.execute("SELECT count(*) FROM task_runs").fetchone()[0] == 0


def test_dispatch_observation_terminalizes_expired_unconsumed_grant(grant_board, monkeypatch):
    now = int(time.time())
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board, now=now, expires_at=now + 1)
        assert keg.active_task_execution_grant(conn, now=now + 2) is not None
        monkeypatch.setattr(keg.time, "time", lambda: now + 2)
        result = keg.dispatch_granted_target(
            conn,
            grant_board["task_id"],
            execution_grant=ref,
            spawn_fn=lambda *_args, **_kwargs: pytest.fail("expired Grant must not spawn"),
            ttl_seconds=60,
            board="default",
            failure_limit=1,
            stale_timeout_seconds=60,
            reconcile_orphans=False,
            max_spawn=1,
            max_in_progress=1,
            max_in_progress_per_profile=1,
        )
        assert result.spawned == []
        terminal = conn.execute(
            "SELECT payload, run_id FROM task_events WHERE task_id = ? AND kind = ?",
            (grant_board["task_id"], keg.TERMINAL_EVENT),
        ).fetchone()
        assert terminal["run_id"] is None
        assert json.loads(terminal["payload"])["outcome"] == "expired"
        assert keg.active_task_execution_grant(conn, now=now + 2) is None


@pytest.mark.parametrize("effort", ["HIGH", "not-a-real-effort"])
def test_grant_rejects_noncanonical_or_unknown_reasoning_effort(grant_board, effort):
    with kbc.connect_closing() as conn:
        phases = _phases()
        phases[0]["reasoning_effort"] = effort
        now = int(time.time())
        with pytest.raises(keg.TaskExecutionGrantError, match="reasoning_effort"):
            keg.build_task_execution_grant(
                conn,
                task_id=grant_board["task_id"],
                grant_id="stage-b-fixture-grant-invalid-effort",
                issued_at=now,
                expires_at=now + 600,
                phases=phases,
                allowed_source_paths=["src/fixture.py"],
            )


def test_board_inode_replacement_fails_before_run(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)

    replacement = grant_board["tmp"] / "replacement-board.db"
    shutil.copy2(grant_board["db"], replacement)
    grant_board["db"].unlink()
    replacement.rename(grant_board["db"])
    with kbc.connect_closing(grant_board["db"]) as replaced_conn:
        with pytest.raises(keg.TaskExecutionGrantError, match="Board identity"):
            keg.consume_task_execution_grant(
                replaced_conn,
                ref,
                task_id=grant_board["task_id"],
            )
        assert replaced_conn.execute("SELECT count(*) FROM task_runs").fetchone()[0] == 0


def test_dependency_and_run_identity_drift_fail_closed(grant_board):
    with kbc.connect_closing() as conn:
        sibling = kb.create_task(
            conn,
            title="dependency sibling",
            body="{}",
            initial_status="blocked",
        )
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (sibling,))
        _grant, ref = _issue(conn, grant_board)
        with kb.write_txn(conn):
            conn.execute(
                "INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)",
                (sibling, grant_board["task_id"]),
            )
        with pytest.raises(keg.TaskExecutionGrantError, match="identity drifted"):
            keg.consume_task_execution_grant(
                conn,
                ref,
                task_id=grant_board["task_id"],
            )
        with kb.write_txn(conn):
            conn.execute(
                "DELETE FROM task_links WHERE parent_id = ? AND child_id = ?",
                (sibling, grant_board["task_id"]),
            )
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        bad = dict(receipt, digest="0" * 64)
        with pytest.raises(keg.TaskExecutionGrantError, match="missing or ambiguous"):
            keg.validate_run_receipt(conn, bad)
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET provider_override = 'drifted-provider' WHERE id = ?",
                (task.id,),
            )
        with pytest.raises(
            keg.TaskExecutionGrantError,
            match="identity drifted|current exact claim",
        ):
            keg.validate_run_receipt(conn, receipt)


def test_grant_issuance_rejects_nonterminal_dependency(grant_board):
    with kbc.connect_closing() as conn:
        parent = kb.create_task(
            conn,
            title="unfinished parent",
            body="{}",
            initial_status="blocked",
        )
        with kb.write_txn(conn):
            conn.execute(
                "INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)",
                (parent, grant_board["task_id"]),
            )
        with pytest.raises(keg.TaskExecutionGrantError, match="dependencies are not terminal"):
            _issue(conn, grant_board)
        assert conn.execute("SELECT count(*) FROM task_runs").fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM task_events WHERE kind = ?",
            (keg.ISSUED_EVENT,),
        ).fetchone()[0] == 0


def test_grant_orders_developer_review_and_terminal_completion(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        developer, developer_receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        _materialize_workspace(grant_board)
        with pytest.raises(PermissionError, match="exact Grant Reviewer"):
            kb.request_changes(
                conn,
                developer.id,
                reason="developer cannot self-review",
                expected_run_id=developer.current_run_id,
                expected_claim_lock=developer.claim_lock,
            )
        with pytest.raises(PermissionError, match="exact Grant Reviewer"):
            kb.request_review(
                conn,
                developer.id,
                reviewer="wrong-reviewer",
                summary="fixture candidate",
                expected_run_id=developer.current_run_id,
                expected_claim_lock=developer.claim_lock,
            )
        assert kb.get_task(conn, developer.id).status == "running"
        assert kb.request_review(
            conn,
            developer.id,
            reviewer="reviewer-fixture",
            summary="fixture candidate",
            expected_run_id=developer.current_run_id,
            expected_claim_lock=developer.claim_lock,
        )
        assert conn.execute(
            "SELECT outcome FROM task_runs WHERE id = ?",
            (developer_receipt["run_id"],),
        ).fetchone()[0] == "review_requested"

        _record_retired_fixture_worker(conn, developer_receipt["run_id"])
        reviewer, reviewer_receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        assert reviewer.assignee == "reviewer-fixture"
        with pytest.raises(keg.TaskExecutionGrantError, match="fully consumed"):
            keg.consume_task_execution_grant(
                conn,
                ref,
                task_id=grant_board["task_id"],
            )
        assert kb.complete_task(
            conn,
            reviewer.id,
            summary="independent review approved",
            expected_run_id=reviewer.current_run_id,
            expected_claim_lock=reviewer.claim_lock,
        )
        assert conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id = ? AND kind = ?",
            (reviewer.id, keg.TERMINAL_EVENT),
        ).fetchone()[0] == 1
        assert keg.active_task_execution_grant(conn) is None
        with pytest.raises(keg.TaskExecutionGrantError, match="terminal"):
            keg.validate_run_receipt(conn, reviewer_receipt)
        conn.execute(
            "UPDATE task_events SET created_at = 1 WHERE task_id = ? AND kind IN (?, ?, ?)",
            (
                reviewer.id,
                keg.ISSUED_EVENT,
                keg.CONSUMED_EVENT,
                keg.TERMINAL_EVENT,
            ),
        )
        conn.commit()
        kb.gc_events(conn, older_than_seconds=0)
        assert conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id = ? AND kind IN (?, ?, ?)",
            (
                reviewer.id,
                keg.ISSUED_EVENT,
                keg.CONSUMED_EVENT,
                keg.TERMINAL_EVENT,
            ),
        ).fetchone()[0] == 4


def test_source_boundary_is_enforced_at_handoff_and_approval(grant_board, monkeypatch):
    from hermes_cli import kanban_db_workspace as kbw

    with kbc.connect_closing() as conn:
        git_checks = []
        original_git = kbw._git

        def tracked_git(repo_root, *args, timeout):
            git_checks.append((conn.in_transaction, timeout, args[0]))
            return original_git(repo_root, *args, timeout=timeout)

        monkeypatch.setattr(kbw, "_git", tracked_git)
        _grant, ref = _issue(conn, grant_board)
        developer, _developer_receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        workspace = _materialize_workspace(grant_board)
        forbidden = workspace / "outside.py"
        forbidden.write_text("outside\n", encoding="utf-8")
        with pytest.raises(keg.TaskExecutionGrantError, match="source boundary exceeded"):
            kb.request_review(
                conn,
                developer.id,
                reviewer="reviewer-fixture",
                summary="must not hand off",
                expected_run_id=developer.current_run_id,
                expected_claim_lock=developer.claim_lock,
            )
        assert kb.get_task(conn, developer.id).status == "running"

        forbidden.unlink()
        allowed = workspace / "src" / "fixture.py"
        allowed.parent.mkdir(parents=True)
        allowed.write_text("candidate\n", encoding="utf-8")
        assert kb.request_review(
            conn,
            developer.id,
            reviewer="reviewer-fixture",
            summary="bounded candidate",
            expected_run_id=developer.current_run_id,
            expected_claim_lock=developer.claim_lock,
        )
        _record_retired_fixture_worker(conn, developer.current_run_id)
        reviewer, _reviewer_receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        forbidden.write_text("review drift\n", encoding="utf-8")
        with pytest.raises(keg.TaskExecutionGrantError, match="source boundary exceeded"):
            kb.complete_task(
                conn,
                reviewer.id,
                summary="must not approve",
                expected_run_id=reviewer.current_run_id,
                expected_claim_lock=reviewer.claim_lock,
            )
        assert kb.get_task(conn, reviewer.id).status == "running"

        forbidden.unlink()
        assert kb.complete_task(
            conn,
            reviewer.id,
            summary="bounded review approved",
            expected_run_id=reviewer.current_run_id,
            expected_claim_lock=reviewer.claim_lock,
        )
        assert (False, 30, "diff") in git_checks
        assert (True, 5, "diff") in git_checks
        assert not any(in_txn and timeout > 5 for in_txn, timeout, _command in git_checks)


def test_source_boundary_ignores_build_artifacts_but_rejects_untracked_source(grant_board):
    with kbc.connect_closing() as conn:
        grant, _ref = _issue(conn, grant_board)
        workspace = _materialize_workspace(grant_board)
        raw_exclude = Path(_git(workspace, "rev-parse", "--git-path", "info/exclude"))
        exclude = raw_exclude if raw_exclude.is_absolute() else workspace / raw_exclude
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("hidden.out\n", encoding="utf-8")
        (workspace / "hidden.out").write_text("disposable build output\n", encoding="utf-8")
        assert keg.validate_source_boundary(conn, grant) == ()

        (workspace / "outside.py").write_text("untracked source\n", encoding="utf-8")
        with pytest.raises(keg.TaskExecutionGrantError, match="source boundary exceeded"):
            keg.validate_source_boundary(conn, grant)


def test_source_boundary_rejects_committed_path_hidden_from_worktree(grant_board):
    with kbc.connect_closing() as conn:
        grant, _ref = _issue(conn, grant_board)
        workspace = _materialize_workspace(grant_board)
        outside = workspace / "outside.py"
        outside.write_text("committed outside the Grant\n", encoding="utf-8")
        _git(workspace, "add", "outside.py")
        _git(workspace, "commit", "-m", "unauthorized committed path")
        _git(workspace, "rm", "--cached", "outside.py")
        outside.unlink()

        with pytest.raises(keg.TaskExecutionGrantError, match="source boundary exceeded"):
            keg.validate_source_boundary(conn, grant)


def test_source_boundary_rejects_staged_path_hidden_from_worktree(grant_board):
    with kbc.connect_closing() as conn:
        grant, _ref = _issue(conn, grant_board)
        workspace = _materialize_workspace(grant_board)
        outside = workspace / "staged-outside.py"
        outside.write_text("staged outside the Grant\n", encoding="utf-8")
        _git(workspace, "add", "staged-outside.py")
        outside.unlink()

        with pytest.raises(keg.TaskExecutionGrantError, match="source boundary exceeded"):
            keg.validate_source_boundary(conn, grant)


@pytest.mark.parametrize(
    ("hide_flag", "restore_flag"),
    [
        ("--assume-unchanged", "--no-assume-unchanged"),
        ("--skip-worktree", "--no-skip-worktree"),
    ],
)
def test_source_boundary_rejects_hidden_tracked_index_state(
    grant_board, hide_flag, restore_flag,
):
    with kbc.connect_closing() as conn:
        grant, _ref = _issue(conn, grant_board)
        workspace = _materialize_workspace(grant_board)
        _git(workspace, "update-index", hide_flag, "README.md")
        try:
            (workspace / "README.md").write_text("hidden drift\n", encoding="utf-8")
            with pytest.raises(keg.TaskExecutionGrantError, match="hidden Git index state"):
                keg.validate_source_boundary(conn, grant)
        finally:
            _git(workspace, "update-index", restore_flag, "README.md")


def test_live_completion_contract_transition_keeps_original_created_binding(
    grant_board, monkeypatch,
):
    from hermes_cli import kanban_pr_acceptance_store as acceptance_store

    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        developer, _developer_receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        _materialize_workspace(grant_board)
        created = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'created'",
            (developer.id,),
        ).fetchone()[0])
        assert created["completion_contract"] == "local-only"
        assert kb.request_review(
            conn,
            developer.id,
            reviewer="reviewer-fixture",
            summary="candidate publication",
            expected_run_id=developer.current_run_id,
            expected_claim_lock=developer.claim_lock,
        )
        _record_retired_fixture_worker(conn, developer.current_run_id)
        reviewer, _reviewer_receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=developer.id,
        )
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET completion_contract = ? WHERE id = ?",
                ("fixture/project", developer.id),
            )
        monkeypatch.setattr(
            acceptance_store,
            "collect_acceptance",
            lambda *_args, **_kwargs: {"ok": True},
        )
        published = "https://github.com/fixture/project/pull/1"
        assert kb.complete_task(
            conn,
            reviewer.id,
            summary="publication accepted",
            metadata={"published_pr": published},
            expected_run_id=reviewer.current_run_id,
            expected_claim_lock=reviewer.claim_lock,
        )
        assert kb.get_task(conn, reviewer.id).completion_contract == published
        assert created["completion_contract"] == "local-only"


def test_wave2_handoff_contract_transition_keeps_reviewer_phase_consumable(
    grant_board, monkeypatch,
):
    from hermes_cli import kanban_pr_acceptance_store as acceptance_store

    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        developer, _developer_receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        _materialize_workspace(grant_board)
        published = "https://github.com/fixture/project/pull/1"
        handoff = {
            "url": published,
            "head": "b" * 40,
            "base": "main",
            "branch": grant_board["admission"]["branch_name"],
            "implementer": "developer-fixture",
            "reviewer": "reviewer-fixture",
            "run_id": developer.current_run_id,
            "claim_lock": developer.claim_lock,
        }
        monkeypatch.setattr(
            acceptance_store,
            "prepare_wave2_handoff",
            lambda *_args, **_kwargs: handoff,
        )
        monkeypatch.setattr(
            acceptance_store,
            "validate_wave2_handoff",
            lambda *_args, **_kwargs: True,
        )
        assert kb.request_review(
            conn,
            developer.id,
            reviewer="reviewer-fixture",
            summary="bounded candidate",
            metadata={"published_pr": published},
            expected_run_id=developer.current_run_id,
            expected_claim_lock=developer.claim_lock,
        )
        assert kb.get_task(conn, developer.id).completion_contract == published
        _record_retired_fixture_worker(conn, developer.current_run_id)
        reviewer, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=developer.id,
        )
        assert reviewer.current_run_id == receipt["run_id"]
        assert receipt["phase_name"] == "reviewer"
        from gateway.session_kanban import _kanban_request_id

        request = _kanban_request_id(
            {
                "board": "default",
                "task_id": reviewer.id,
                "run_id": reviewer.current_run_id,
                "execution_grant": receipt,
            }
        )
        marker = {
            "session_id": "grant-review-owner",
            "request_id": request,
            "db": "/owner/session.db",
            "pid": 123,
            "birth": 42.0,
        }
        binding = {
            "session_id": marker["session_id"],
            "request_id": request,
            "admission_id": "grant-review-admission",
        }
        with kb.write_txn(conn):
            kb._append_event(
                conn, reviewer.id, "owner_admitted", marker,
                run_id=reviewer.current_run_id,
            )
            kb._append_event(
                conn, reviewer.id, "owner_admission_bound", binding,
                run_id=reviewer.current_run_id,
            )
        admitted = acceptance_store._wave2_event(
            conn, reviewer.id, "owner_admitted", reviewer.current_run_id,
        )
        owner = acceptance_store._wave2_event(
            conn, reviewer.id, "owner_admission_bound", reviewer.current_run_id,
        )
        assert acceptance_store._wave2_owner_binding(
            conn, reviewer.id, reviewer.current_run_id, admitted, owner,
        )
        assert not acceptance_store._wave2_owner_binding(
            conn,
            reviewer.id,
            reviewer.current_run_id,
            (admitted[0], {}),
            owner,
        )
        assert acceptance_store.wave2_review_claim(
            conn,
            reviewer.id,
            reviewer.current_run_id,
            reviewer.claim_lock,
        ) is not None
        with kb.write_txn(conn):
            assert keg.mark_terminal(conn, receipt, outcome="fixture_stop")
        assert not acceptance_store._wave2_owner_binding(
            conn,
            reviewer.id,
            reviewer.current_run_id,
            admitted,
            owner,
        )


def test_terminal_receipt_is_idempotent_for_competing_failure_settlement(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        with kb.write_txn(conn):
            assert keg.mark_terminal(conn, receipt, outcome="spawn_failed") is True
            assert keg.mark_terminal(conn, receipt, outcome="spawn_failed") is False
        assert conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id = ? AND kind = ?",
            (task.id, keg.TERMINAL_EVENT),
        ).fetchone()[0] == 1


def test_grant_phase_profiles_are_canonical_and_independent(grant_board):
    with kbc.connect_closing() as conn:
        phases = _phases()
        phases[0]["assignee"] = " Developer-Fixture "
        phases[1]["assignee"] = "REVIEWER-FIXTURE"
        grant = keg.build_task_execution_grant(
            conn,
            task_id=grant_board["task_id"],
            grant_id="stage-b-canonical-profile-0001",
            issued_at=int(time.time()),
            expires_at=int(time.time()) + 600,
            phases=phases,
            allowed_source_paths=["src/fixture.py"],
        )
        assert [phase["assignee"] for phase in grant["phases"]] == [
            "developer-fixture",
            "reviewer-fixture",
        ]

        same_profile = _phases()
        same_profile[0]["assignee"] = "Developer-Fixture"
        same_profile[1]["assignee"] = " developer-fixture "
        with pytest.raises(keg.TaskExecutionGrantError, match="independent profiles"):
            keg.build_task_execution_grant(
                conn,
                task_id=grant_board["task_id"],
                grant_id="stage-b-canonical-profile-0002",
                issued_at=int(time.time()),
                expires_at=int(time.time()) + 600,
                phases=same_profile,
                allowed_source_paths=["src/fixture.py"],
            )

        grant["phases"][0]["assignee"] = "Developer-Fixture"
        with pytest.raises(keg.TaskExecutionGrantError, match="assignee must be canonical"):
            keg.grant_reference(grant)


def test_reviewer_requires_positive_prior_process_retirement(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        developer, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        _materialize_workspace(grant_board)
        assert kb.request_review(
            conn,
            developer.id,
            reviewer="reviewer-fixture",
            summary="bounded candidate",
            expected_run_id=developer.current_run_id,
            expected_claim_lock=developer.claim_lock,
        )
        with pytest.raises(keg.TaskExecutionGrantError, match="not clear"):
            keg.consume_task_execution_grant(
                conn,
                ref,
                task_id=developer.id,
            )
        _record_retired_fixture_worker(conn, receipt["run_id"])
        reviewer, reviewer_receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=developer.id,
        )
        assert reviewer.current_run_id == reviewer_receipt["run_id"]


def test_reviewer_waits_for_exact_developer_process_retirement(grant_board, monkeypatch):
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: lambda _name: True)
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "normal")
    monkeypatch.setattr(kbd, "_process_fingerprint", lambda _pid: "fixture-fingerprint")
    monkeypatch.setattr(kbd, "_worker_alive", lambda _pid, _fingerprint: True)
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        developer = kbd.dispatch_once(
            conn,
            target_task_id=grant_board["task_id"],
            execution_grant=ref,
            spawn_fn=lambda _task, _workspace: 424242,
        )
        assert developer.spawned
        task = kb.get_task(conn, grant_board["task_id"])
        developer_run_id = task.current_run_id
        assert kb.request_review(
            conn,
            task.id,
            reviewer="reviewer-fixture",
            summary="fixture candidate",
            expected_run_id=task.current_run_id,
            expected_claim_lock=task.claim_lock,
        )
        with pytest.raises(keg.TaskExecutionGrantError, match="not clear"):
            kbd.dispatch_once(
                conn,
                target_task_id=grant_board["task_id"],
                execution_grant=ref,
                spawn_fn=lambda *_args: pytest.fail("Reviewer spawned beside Developer"),
            )
        assert conn.execute(
            "SELECT worker_pid FROM task_runs WHERE id = ?",
            (developer_run_id,),
        ).fetchone()[0] == 424242

        monkeypatch.setattr(kbd, "_worker_alive", lambda _pid, _fingerprint: False)
        reviewer = kbd.dispatch_once(
            conn,
            target_task_id=grant_board["task_id"],
            execution_grant=ref,
            spawn_fn=lambda _task, _workspace: None,
        )
        assert reviewer.spawned
        cleared = conn.execute(
            "SELECT worker_pid, worker_started_at FROM task_runs WHERE id = ?",
            (developer_run_id,),
        ).fetchone()
        assert tuple(cleared) == (None, None)


def test_orphaned_grant_run_writes_terminal_receipt(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET claim_lock = NULL, claim_expires = NULL WHERE id = ?",
                (task.id,),
            )
        assert kbd.reconcile_orphaned_running(conn) == [task.id]
        terminal = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ?",
            (task.id, keg.TERMINAL_EVENT),
        ).fetchone()
        assert terminal is not None
        assert json.loads(terminal["payload"])["run_id"] == receipt["run_id"]
        assert keg.active_task_execution_grant(conn) is None


def test_exact_grant_dispatch_never_runs_board_wide_reclaim_or_mutates_sibling(
    grant_board,
    monkeypatch,
):
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: lambda _name: True)
    with kbc.connect_closing() as conn:
        sibling = kb.create_task(
            conn,
            title="unrelated ready sibling",
            initial_status="blocked",
            assignee="sibling-fixture",
        )
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (sibling,))
        _grant, ref = _issue(conn, grant_board)
        monkeypatch.setattr(
            kbd,
            "_run_reclaim_phase",
            lambda *_args, **_kwargs: pytest.fail("Grant dispatch ran a board-wide sweep"),
        )

        result = kbd.dispatch_once(
            conn,
            target_task_id=grant_board["task_id"],
            execution_grant=ref,
            spawn_fn=lambda *_args, **_kwargs: None,
        )
        assert [item[0] for item in result.spawned] == [grant_board["task_id"]]
        sibling_row = kb.get_task(conn, sibling)
        assert sibling_row.status == "ready"
        assert sibling_row.current_run_id is None


def test_failure_settlement_survives_live_task_identity_drift(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET title = ?, claim_lock = NULL, claim_expires = NULL "
                "WHERE id = ?",
                ("drifted before failure settlement", task.id),
            )

        assert kbd.reconcile_orphaned_running(conn) == [task.id]
        run = conn.execute(
            "SELECT outcome, ended_at FROM task_runs WHERE id = ?",
            (receipt["run_id"],),
        ).fetchone()
        assert run["outcome"] == "reclaimed"
        assert run["ended_at"] is not None
        assert keg.active_task_execution_grant(conn) is None


def test_failure_settlement_terminalizes_unknown_receipt_integrity(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        with kb.write_txn(conn):
            event = conn.execute(
                "SELECT id, payload FROM task_events WHERE task_id = ? AND run_id = ? "
                "AND kind = ?",
                (task.id, receipt["run_id"], keg.CONSUMED_EVENT),
            ).fetchone()
            payload = json.loads(event["payload"])
            payload["claim_lock"] = "tampered-receipt"
            conn.execute(
                "UPDATE task_events SET payload = ? WHERE id = ?",
                (json.dumps(payload), event["id"]),
            )
            conn.execute(
                "UPDATE tasks SET claim_lock = NULL, claim_expires = NULL WHERE id = ?",
                (task.id,),
            )

        assert kbd.reconcile_orphaned_running(conn) == [task.id]
        run = conn.execute(
            "SELECT outcome, ended_at FROM task_runs WHERE id = ?",
            (receipt["run_id"],),
        ).fetchone()
        assert run["outcome"] == "reclaimed" and run["ended_at"] is not None
        terminal = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ?",
            (task.id, keg.TERMINAL_EVENT),
        ).fetchone()
        assert json.loads(terminal["payload"])["receipt_integrity"] == "unknown"
        assert keg.active_task_execution_grant(conn) is None


def test_failure_settlement_terminalizes_mismatched_receipt_identity(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        with kb.write_txn(conn):
            event = conn.execute(
                "SELECT id, payload FROM task_events WHERE task_id = ? AND run_id = ? "
                "AND kind = ?",
                (task.id, receipt["run_id"], keg.CONSUMED_EVENT),
            ).fetchone()
            payload = json.loads(event["payload"])
            payload["digest"] = "f" * 64
            conn.execute(
                "UPDATE task_events SET payload = ? WHERE id = ?",
                (json.dumps(payload), event["id"]),
            )
            conn.execute(
                "UPDATE tasks SET claim_lock = NULL, claim_expires = NULL WHERE id = ?",
                (task.id,),
            )

        assert kbd.reconcile_orphaned_running(conn) == [task.id]
        run = conn.execute(
            "SELECT outcome, ended_at FROM task_runs WHERE id = ?",
            (receipt["run_id"],),
        ).fetchone()
        assert run["outcome"] == "reclaimed" and run["ended_at"] is not None
        terminal = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ?",
            (task.id, keg.TERMINAL_EVENT),
        ).fetchone()
        payload = json.loads(terminal["payload"])
        assert payload["receipt_integrity"] == "unknown"
        assert payload["phase_index"] == -1
        assert keg.active_task_execution_grant(conn) is None


def test_terminal_grant_history_cannot_be_deleted_or_reissued(grant_board):
    with kbc.connect_closing() as conn:
        _grant, _ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            _ref,
            task_id=grant_board["task_id"],
        )
        with kb.write_txn(conn):
            assert keg.mark_terminal(conn, receipt, outcome="fixture_stop")
        assert kb.archive_task(conn, task.id)
        with pytest.raises(PermissionError, match="history is immutable"):
            kb.delete_archived_task(conn, task.id)
        with pytest.raises(PermissionError, match="history is immutable"):
            kb.delete_task(conn, task.id)
        assert conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id = ? AND kind = ?",
            (task.id, keg.ISSUED_EVENT),
        ).fetchone()[0] == 1


@pytest.mark.parametrize("failure", ["timed_out", "stale", "crashed", "claim_expired"])
def test_grant_run_failure_sweeps_write_terminal_receipt(
    grant_board,
    monkeypatch,
    failure,
):
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        assert task.claim_lock.startswith(kb._host_prefix())
        old = int(time.time()) - 10_000
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET worker_pid = ?, worker_started_at = ?, "
                "started_at = ?, last_heartbeat_at = NULL WHERE id = ?",
                (424242, "fixture-fingerprint", old, task.id),
            )
            conn.execute(
                "UPDATE task_runs SET worker_pid = ?, worker_started_at = ?, "
                "started_at = ? WHERE id = ?",
                (424242, "fixture-fingerprint", old, receipt["run_id"]),
            )

        if failure == "timed_out":
            assert kbd.enforce_max_runtime(
                conn,
                signal_fn=lambda *_args: None,
            ) == [task.id]
        elif failure == "stale":
            assert kbd.detect_stale_running(
                conn,
                stale_timeout_seconds=1,
                signal_fn=lambda *_args: None,
            ) == [task.id]
        else:
            if failure == "crashed":
                assert kbd.detect_crashed_workers(conn) == [task.id]
            else:
                with kb.write_txn(conn):
                    conn.execute(
                        "UPDATE tasks SET claim_expires = ? WHERE id = ?",
                        (old, task.id),
                    )
                assert kb.release_stale_claims(
                    conn,
                    signal_fn=lambda *_args: None,
                ) == 1

        terminal = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ?",
            (task.id, keg.TERMINAL_EVENT),
        ).fetchone()
        assert terminal is not None
        payload = json.loads(terminal["payload"])
        assert payload["run_id"] == receipt["run_id"]
        assert payload["outcome"] == (
            "reclaimed" if failure == "claim_expired" else failure
        )
        assert keg.active_task_execution_grant(conn) is None


def test_budget_exhaustion_gave_up_terminalizes_grant(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )

        assert kbd._record_task_failure(
            conn,
            task.id,
            "fixture budget exhausted",
            outcome="timed_out",
            release_claim=True,
            end_run=True,
            expected_run_id=task.current_run_id,
            expected_claim_lock=task.claim_lock,
        )
        terminal = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ?",
            (task.id, keg.TERMINAL_EVENT),
        ).fetchone()
        assert terminal is not None
        payload = json.loads(terminal["payload"])
        assert payload["run_id"] == receipt["run_id"]
        assert payload["outcome"] == "gave_up"
        assert keg.active_task_execution_grant(conn) is None


@pytest.mark.parametrize(
    ("column", "value", "error"),
    [
        ("model_override", "drifted-model", "current exact claim"),
        ("provider_override", "drifted-provider", "current exact claim"),
        ("reasoning_effort", "low", "current exact claim"),
        ("max_runtime_seconds", 999, "current exact claim"),
        ("skills", json.dumps(["unexpected-skill"]), "Task identity drifted"),
        ("goal_mode", 1, "Task identity drifted"),
        ("goal_max_turns", 99, "Task identity drifted"),
    ],
)
def test_live_run_model_provider_and_runtime_drift_fail_closed(
    grant_board,
    column,
    value,
    error,
):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        with kb.write_txn(conn):
            conn.execute(
                f"UPDATE tasks SET {column} = ? WHERE id = ?",
                (value, task.id),
            )
        with pytest.raises(keg.TaskExecutionGrantError, match=error):
            keg.validate_run_receipt(conn, receipt)


def test_d_closed_direct_and_sibling_mutations_never_consume_grant(grant_board):
    with kbc.connect_closing() as conn:
        sibling = kb.create_task(
            conn,
            title="inert sibling",
            body="{}",
            initial_status="blocked",
        )
        archived_sibling = kb.create_task(
            conn,
            title="archived sibling",
            body="{}",
            initial_status="blocked",
        )
        review_sibling = kb.create_task(
            conn,
            title="review sibling",
            body="{}",
            initial_status="blocked",
        )
        triage_sibling = kb.create_task(
            conn,
            title="triage sibling",
            body="{}",
            triage=True,
        )
        link_parent = kb.create_task(
            conn,
            title="link parent",
            body="{}",
            initial_status="blocked",
        )
        linked_child = kb.create_task(
            conn,
            title="linked child",
            body="{}",
            initial_status="blocked",
        )
        kb.link_tasks(conn, link_parent, linked_child)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (archived_sibling,))
            conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (review_sibling,))
        _grant, _ref = _issue(conn, grant_board)
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.assign_task(conn, sibling, "other")
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.block_task(conn, sibling, reason="must remain inert")
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.complete_task(conn, sibling, summary="must not complete")
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.edit_task(conn, sibling, title="must not edit")
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.set_model_override(conn, sibling, "fixture-model", "fixture-provider")
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.set_reasoning_effort(conn, sibling, "low")
        with pytest.raises(PermissionError, match="target mutation"):
            kb.link_tasks(conn, sibling, grant_board["task_id"])
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.unlink_tasks(conn, link_parent, linked_child)
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.specify_triage_task(conn, triage_sibling, title="must not specify")
        from hermes_cli import kanban_db_workspace as kbw

        with pytest.raises(PermissionError, match="sibling mutation"):
            kbw.set_workspace_path(conn, sibling, grant_board["tmp"] / "other")
        from hermes_cli.kanban_db_graph import decompose_triage_task

        with pytest.raises(PermissionError, match="sibling mutation"):
            decompose_triage_task(
                conn,
                triage_sibling,
                root_assignee="other",
                children=[{"title": "must not create"}],
            )
        from plugins.kanban.dashboard import plugin_api as dashboard_api

        with pytest.raises(PermissionError, match="sibling mutation"):
            dashboard_api._patch_title_body(
                conn,
                sibling,
                dashboard_api.UpdateTaskBody(title="must not patch"),
                None,
            )
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.create_task(
                conn,
                title="late sibling",
                body="{}",
                initial_status="blocked",
            )
        with pytest.raises(PermissionError, match="target mutation"):
            kb.claim_task(conn, grant_board["task_id"])
        with pytest.raises(PermissionError, match="target mutation"):
            kb.unblock_task(conn, grant_board["task_id"])
        with pytest.raises(PermissionError, match="target mutation"):
            kb.promote_task(conn, grant_board["task_id"], actor="fixture")
        with pytest.raises(PermissionError, match="target mutation"):
            kb.reclaim_task(conn, grant_board["task_id"])
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.schedule_task(conn, sibling)
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.archive_task(conn, sibling)
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.delete_archived_task(conn, archived_sibling)
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.delete_task(conn, sibling)
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.reopen_review_task(conn, review_sibling)
        with pytest.raises(PermissionError, match="sibling mutation"):
            kb.invalidate_descendants_for_parent_reopen(
                conn,
                sibling,
                author="fixture",
            )
        assert conn.execute("SELECT count(*) FROM task_runs").fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM task_events WHERE kind = ?",
            (keg.CONSUMED_EVENT,),
        ).fetchone()[0] == 0
    from tools import kanban_tools as kt

    result = json.loads(kt._handle_create({
        "title": "tool sibling",
        "assignee": "other",
        "workspace_kind": "scratch",
        "project": "",
    }))
    assert "sibling mutation" in result["error"]


def test_cli_claim_unblock_and_promote_cannot_bypass_closed_d(grant_board, monkeypatch):
    from hermes_cli import kanban as kanban_cli

    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(
        kb,
        "claim_task",
        lambda *_args, **_kwargs: pytest.fail("CLI claim reached Board mutation"),
    )
    monkeypatch.setattr(
        kb,
        "unblock_task",
        lambda *_args, **_kwargs: pytest.fail("CLI unblock reached Board mutation"),
    )
    monkeypatch.setattr(
        kb,
        "promote_task",
        lambda *_args, **_kwargs: pytest.fail("CLI promote reached Board mutation"),
    )
    assert kanban_cli._cmd_claim(SimpleNamespace(
        task_id=grant_board["task_id"],
        ttl=None,
    )) == 1
    assert kanban_cli._cmd_unblock(SimpleNamespace(
        task_id=grant_board["task_id"],
    )) == 1
    assert kanban_cli._cmd_promote(SimpleNamespace(
        task_id=grant_board["task_id"],
        task_ids=[],
        reason=[],
        dry_run=False,
        json=False,
    )) == 1
    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, grant_board["task_id"])
        assert task.status == "blocked"
        assert task.current_run_id is None


def test_owner_and_final_spawn_recheck_reject_post_claim_identity_drift(
    grant_board, monkeypatch,
):
    from gateway.session_kanban import _validate_policy_execution_grant
    from hermes_state_runtime import RuntimeStoreError

    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
    policy = SimpleNamespace(
        source="kanban",
        request_json=json.dumps({"source": "kanban", "task_id": task.id}),
        kanban_json=json.dumps(
            {
                "db": str(grant_board["db"]),
                "task_id": task.id,
                "run_id": task.current_run_id,
                "claim_lock": task.claim_lock,
                "execution_grant": receipt,
                "execution_allowed_source_paths": [
                    "src/fixture.py",
                    "tests/test_fixture.py",
                ],
            }
        ),
    )
    _validate_policy_execution_grant(policy)

    with kbc.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET title = 'post-claim drift' WHERE id = ?", (task.id,))

    with pytest.raises(RuntimeStoreError, match="unknown_execution"):
        _validate_policy_execution_grant(policy)
    monkeypatch.setattr(
        kbd.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("Popen reached after Grant drift"),
    )
    with pytest.raises(keg.TaskExecutionGrantError, match="identity drifted"):
        kbd._default_spawn(
            task,
            str(grant_board["tmp"]),
            board="default",
            execution_grant=receipt,
        )

    with kbc.connect_closing() as conn, kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET title = 'exact fixture task' WHERE id = ?",
            (task.id,),
        )
    workspace = Path(grant_board["admission"]["workspace_path"])
    workspace.mkdir(parents=True)

    def drift_after_environment(env):
        with kbc.connect_closing() as conn, kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET title = 'pre-Popen drift' WHERE id = ?",
                (task.id,),
            )
        return env

    monkeypatch.setattr("tools.process_registry.systemd_user_bus_env", drift_after_environment)
    monkeypatch.setattr(
        kbd,
        "_open_worker_log",
        lambda *_args, **_kwargs: pytest.fail("worker log opened after final Grant drift"),
    )
    with pytest.raises(keg.TaskExecutionGrantError, match="identity drifted"):
        kbd._default_spawn(
            task,
            str(workspace),
            board="default",
            execution_grant=receipt,
        )


def test_persisted_grant_policy_with_null_board_path_fails_closed():
    from gateway.session_kanban import _validate_policy_execution_grant
    from hermes_state_runtime import RuntimeStoreError

    policy = SimpleNamespace(
        kanban_json=json.dumps({"db": None, "execution_grant": {"grant_id": "invalid"}}),
    )
    with pytest.raises(RuntimeStoreError, match="unknown_execution"):
        _validate_policy_execution_grant(policy)


def test_owner_policy_binds_grant_source_and_profile_identity(grant_board, monkeypatch):
    from contextlib import closing
    from dataclasses import asdict
    from gateway.session_contract import Principal
    from gateway.session_kanban import build_kanban_policy, check_board_execution
    from hermes_state import SessionDB
    from hermes_state_local import POLICY_PREFIX
    from hermes_state_runtime import RuntimeStoreError

    profile_home = grant_board["tmp"] / "profiles" / "developer-fixture"
    profile_home.mkdir(parents=True)
    workspace = Path(grant_board["admission"]["workspace_path"])
    workspace.mkdir(parents=True)
    monkeypatch.setattr(
        "hermes_cli.profiles.resolve_profile_env",
        lambda name: str(profile_home) if name == "developer-fixture" else str(grant_board["tmp"] / name),
    )
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
    actor = Principal(
        "owner",
        str(profile_home),
        frozenset({"session:create"}),
        "transport",
    )
    connection = SimpleNamespace(
        authority=SimpleNamespace(profile_id=str(profile_home)),
        actor=actor,
        native_owner=True,
    )
    params = {
        "board": "default",
        "db": str(grant_board["db"]),
        "task_id": task.id,
        "run_id": task.current_run_id,
        "claim_lock": task.claim_lock,
        "execution_grant": receipt,
    }
    policy, _private = build_kanban_policy(
        connection,
        params,
        {
            "model": {
                "default": "fixture-developer",
                "provider": "fixture-provider",
            },
            "platform_toolsets": {"cli": ["terminal", "file"]},
            "agent": {"coding_context": "focus"},
        },
    )
    context = json.loads(policy.kanban_json)
    assert policy.model == "fixture-developer"
    assert context["execution_grant"] == receipt
    assert context["execution_allowed_source_paths"] == [
        "src/fixture.py",
        "tests/test_fixture.py",
    ]
    assert context["execution_reviewer"] == "reviewer-fixture"
    assert "TaskExecutionGrantV1 source boundary" in context["context"]
    assert "`src/fixture.py`" in context["context"]
    assert "exact independent Reviewer is `reviewer-fixture`" in context["context"]

    with monkeypatch.context() as patched:
        patched.setattr(
            keg,
            "validate_run_receipt",
            lambda *_args, **_kwargs: (_grant, _grant["phases"][0]),
        )
        with pytest.raises(RuntimeStoreError, match="invalid_kanban_claim"):
            build_kanban_policy(
                connection,
                params | {"execution_grant": receipt | {"task_id": "t_other"}},
                {
                    "model": {
                        "default": "fixture-developer",
                        "provider": "fixture-provider",
                    },
                    "platform_toolsets": {"cli": ["terminal", "file"]},
                    "agent": {"coding_context": "focus"},
                },
            )

    session_id = "grant-owner-session"
    with closing(SessionDB(grant_board["tmp"] / "owner-state.db")) as owner_db:
        owner_db.create_session(
            session_id,
            "kanban",
            chat_id="local-grant-owner",
            profile_name=str(profile_home),
        )
        owner_db._execute_write(
            lambda conn: conn.execute(
                "INSERT INTO state_meta(key, value) VALUES (?, ?)",
                (
                    POLICY_PREFIX + session_id,
                    json.dumps(
                        {
                            "session_id": session_id,
                            "profile_id": str(profile_home),
                            "request_id": "kanban:grant-owner",
                            "policy": asdict(policy),
                        },
                        sort_keys=True,
                    ),
                ),
            )
        )
        authority = SimpleNamespace(
            db=owner_db,
            profile_id=str(profile_home),
            sessions={},
        )
        ref = SimpleNamespace(session_id=session_id)
        check_board_execution(authority, ref, policy=policy)
        from dataclasses import replace
        from hermes_state_runtime import RuntimeStoreError

        with pytest.raises(RuntimeStoreError, match="storage_unavailable"):
            check_board_execution(
                authority,
                SimpleNamespace(session_id="another-session"),
                policy=policy,
            )
        with pytest.raises(RuntimeStoreError, match="storage_unavailable"):
            check_board_execution(authority, ref, policy=replace(policy, model="other-model"))
        with kbc.connect_closing() as conn, kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET title = 'persisted owner drift' WHERE id = ?",
                (task.id,),
            )
        with pytest.raises(RuntimeStoreError, match="unknown_execution"):
            check_board_execution(authority, ref, policy=policy)


def test_terminal_owner_admission_replay_uses_durable_grant_receipt(grant_board):
    from gateway.session_kanban import (
        _bind_owner_admission,
        _kanban_request_id,
        _validate_admission_execution_grant,
    )
    from hermes_state_runtime import RuntimeStoreError

    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        params = {
            "board": "default",
            "task_id": task.id,
            "run_id": task.current_run_id,
            "claim_lock": task.claim_lock,
            "execution_grant": receipt,
        }
        request_id = _kanban_request_id(params)
        with kb.write_txn(conn):
            kb._append_event(
                conn,
                task.id,
                "owner_admitted",
                {"session_id": "grant-session", "request_id": request_id},
                run_id=task.current_run_id,
            )
        _bind_owner_admission(
            conn,
            params,
            "grant-session",
            request_id,
            "grant-admission",
        )
        with kb.write_txn(conn):
            kb._end_run(conn, task.id, outcome="crashed", status="ready")
            conn.execute(
                "UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL WHERE id=?",
                (task.id,),
            )
        with pytest.raises(RuntimeStoreError, match="unknown_execution"):
            _validate_admission_execution_grant(conn, params, require_current=True)
        _validate_admission_execution_grant(conn, params, require_current=False)
        _bind_owner_admission(
            conn,
            params,
            "grant-session",
            request_id,
            "grant-admission",
        )
        with pytest.raises(RuntimeStoreError, match="unknown_execution"):
            _bind_owner_admission(
                conn,
                params,
                "grant-session",
                request_id,
                "different-admission",
            )


def test_kanban_request_id_rejects_non_object_grant():
    from gateway.session_kanban import _kanban_request_id
    from hermes_state_runtime import RuntimeStoreError

    with pytest.raises(RuntimeStoreError, match="invalid_kanban_claim"):
        _kanban_request_id(
            {
                "board": "default",
                "task_id": "t_exact",
                "run_id": 1,
                "execution_grant": ["not", "a", "receipt"],
            }
        )


def test_committed_owner_replay_never_submits_different_work():
    from gateway.session_kanban import _committed_admission_receipt
    from hermes_state_runtime import RuntimeStoreError

    expected = {"text": "work kanban task t_exact", "finite": True}
    receipt = object()
    authority = SimpleNamespace(_receipt=lambda row: receipt)
    committed = {"intent": "queue", "payload": expected}
    assert _committed_admission_receipt(authority, committed, expected) is receipt

    for drift in (
        {**committed, "intent": "steer"},
        {**committed, "payload": {"text": "different work", "finite": True}},
    ):
        with pytest.raises(RuntimeStoreError, match="unknown_execution"):
            _committed_admission_receipt(authority, drift, expected)


@pytest.mark.asyncio
async def test_owner_finish_recovery_accepts_exact_grant_request_identity(
    grant_board,
    monkeypatch,
):
    from hermes_cli import kanban_owner_recovery as recovery
    from gateway.session_kanban import _kanban_request_id

    observed = []
    monkeypatch.setattr(recovery, "_matching_profile_home", lambda *_args: grant_board["tmp"])

    def absent_owner(home):
        observed.append(Path(home))
        return SimpleNamespace(state="absent", endpoint=None)

    monkeypatch.setattr("hermes_cli.gateway_runtime.discover_gateway_endpoint", absent_owner)
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(
            conn,
            ref,
            task_id=grant_board["task_id"],
        )
        request = _kanban_request_id(
            {
                "board": kb.get_current_board(),
                "task_id": task.id,
                "run_id": task.current_run_id,
                "execution_grant": receipt,
            }
        )
        with kb.write_txn(conn):
            kb._append_event(
                conn,
                task.id,
                "owner_admitted",
                {"session_id": "s", "request_id": request},
                run_id=task.current_run_id,
            )
            kb._append_event(
                conn,
                task.id,
                "owner_admission_bound",
                {"session_id": "s", "request_id": request, "admission_id": "a"},
                run_id=task.current_run_id,
            )

        result = await recovery._read_owner_finish(
            conn,
            task.id,
            task.current_run_id,
            profile_home=grant_board["tmp"],
        )
        assert result["receipt"] == "UNKNOWN"
        assert observed == [grant_board["tmp"]]

        with kb.write_txn(conn):
            bad = request.replace(receipt["digest"], "0" * 64)
            conn.execute(
                "UPDATE task_events SET payload = json_set(payload, '$.request_id', ?) "
                "WHERE task_id = ? AND run_id = ? AND kind IN ('owner_admitted', 'owner_admission_bound')",
                (bad, task.id, task.current_run_id),
            )
        await recovery._read_owner_finish(
            conn,
            task.id,
            task.current_run_id,
            profile_home=grant_board["tmp"],
        )
        assert observed == [grant_board["tmp"]]


def _next_grant(conn, board, grant_id="stage-b-fixture-grant-next"):
    now = int(time.time())
    return keg.build_task_execution_grant(
        conn, task_id=board["task_id"], grant_id=grant_id,
        issued_at=now, expires_at=now + 600, phases=_phases(),
        allowed_source_paths=["src/fixture.py", "tests/test_fixture.py"],
    )


def _expire_unconsumed(conn, board):
    now = int(time.time())
    grant, ref = _issue(conn, board, now=now - 20, expires_at=now - 10)
    assert keg.settle_expired_task_execution_grant(conn, ref, task_id=board["task_id"], now=now)
    return grant, ref


@pytest.mark.parametrize("outcome", ["expired", "identity_drift"])
def test_terminal_unconsumed_grant_allows_new_identity_without_changing_history(grant_board, outcome):
    with kbc.connect_closing() as conn:
        _expire_unconsumed(conn, grant_board)
        if outcome == "identity_drift":
            row = conn.execute("SELECT id, payload FROM task_events WHERE kind=?", (keg.TERMINAL_EVENT,)).fetchone()
            payload = json.loads(row["payload"])
            payload["outcome"] = outcome
            conn.execute("UPDATE task_events SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
        old = [tuple(row) for row in conn.execute(
            "SELECT id, task_id, run_id, kind, payload FROM task_events ORDER BY id"
        )]
        new = _next_grant(conn, grant_board)
        ref = keg.issue_task_execution_grant(conn, new)
        assert ref == keg.grant_reference(new)
        assert [tuple(row) for row in conn.execute(
            "SELECT id, task_id, run_id, kind, payload FROM task_events WHERE id <= ? ORDER BY id",
            (old[-1][0],),
        )] == old
        assert keg.active_task_execution_grant(conn)[1] == ref
        assert conn.execute("SELECT count(*) FROM task_events WHERE kind=?", (keg.ISSUED_EVENT,)).fetchone()[0] == 2


@pytest.mark.parametrize("condition", ["active", "same_id", "bad_issued", "missing_terminal",
                                      "duplicate_terminal", "bad_terminal", "unknown_terminal",
                                      "unknown_integrity", "orphan_receipt"])
def test_prior_grant_uncertainty_refuses_new_issuance_without_writes(grant_board, condition):
    with kbc.connect_closing() as conn:
        if condition == "active":
            _issue(conn, grant_board)
        else:
            _expire_unconsumed(conn, grant_board)
        new = _next_grant(conn, grant_board,
                          "stage-b-fixture-grant-0001" if condition == "same_id"
                          else "stage-b-fixture-grant-next")
        if condition == "bad_issued":
            conn.execute("UPDATE task_events SET payload='{' WHERE kind=?", (keg.ISSUED_EVENT,))
        if condition == "missing_terminal":
            conn.execute("DELETE FROM task_events WHERE kind=?", (keg.TERMINAL_EVENT,))
        if condition == "duplicate_terminal":
            row = conn.execute("SELECT task_id, payload FROM task_events WHERE kind=?", (keg.TERMINAL_EVENT,)).fetchone()
            kb._append_event(conn, row["task_id"], keg.TERMINAL_EVENT, json.loads(row["payload"]))
        if condition in ("bad_terminal", "unknown_terminal", "unknown_integrity"):
            row = conn.execute("SELECT id, payload FROM task_events WHERE kind=?", (keg.TERMINAL_EVENT,)).fetchone()
            payload = json.loads(row["payload"])
            if condition == "bad_terminal":
                payload["phase_index"] = "invalid"
            elif condition == "unknown_terminal":
                payload["outcome"] = "UNKNOWN"
            else:
                payload["receipt_integrity"] = "unknown"
            conn.execute("UPDATE task_events SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
        if condition == "orphan_receipt":
            kb._append_event(conn, grant_board["task_id"], keg.CONSUMED_EVENT,
                             {"grant_id": "unknown-grant", "digest": "f" * 64})
        before = list(conn.iterdump())
        with pytest.raises(keg.TaskExecutionGrantError):
            keg.issue_task_execution_grant(conn, new)
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize("condition", ["no_proof", "live_run", "owner_custody", "unknown_status"])
def test_prior_consumed_run_without_retirement_evidence_refuses_new_grant(grant_board, condition):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        task, receipt = keg.consume_task_execution_grant(conn, ref, task_id=grant_board["task_id"])
        with kb.write_txn(conn):
            assert keg.mark_terminal(conn, receipt, outcome="fixture_stop")
            conn.execute("UPDATE task_runs SET status='completed', outcome='completed', ended_at=1 WHERE id=?",
                         (receipt["run_id"],))
            conn.execute("UPDATE tasks SET status='blocked', assignee=NULL, current_run_id=NULL, "
                         "claim_lock=NULL, claim_expires=NULL "
                         "WHERE id=?", (task.id,))
            if condition != "no_proof":
                kb._append_event(conn, task.id, "terminal_worker_reaped", {
                    "pid": 424242, "worker_started_at": "fixture-fingerprint", "already_gone": True,
                }, run_id=receipt["run_id"])
            if condition == "live_run":
                conn.execute("UPDATE task_runs SET worker_pid=424242, worker_started_at='fixture' WHERE id=?",
                             (receipt["run_id"],))
            elif condition == "owner_custody":
                kb._append_event(conn, task.id, "owner_admitted", {"fixture": True}, run_id=receipt["run_id"])
            elif condition == "unknown_status":
                conn.execute("UPDATE task_runs SET status='unknown' WHERE id=?", (receipt["run_id"],))
        new = _next_grant(conn, grant_board)
        before = list(conn.iterdump())
        with pytest.raises(keg.TaskExecutionGrantError):
            keg.issue_task_execution_grant(conn, new)
        assert list(conn.iterdump()) == before


def test_new_identity_drift_after_terminal_grant_refuses_without_writes(grant_board):
    with kbc.connect_closing() as conn:
        _expire_unconsumed(conn, grant_board)
        new = _next_grant(conn, grant_board)
        conn.execute("UPDATE tasks SET title='changed' WHERE id=?", (grant_board["task_id"],))
        before = list(conn.iterdump())
        with pytest.raises(keg.TaskExecutionGrantError, match="identity changed"):
            keg.issue_task_execution_grant(conn, new)
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize("gate", [True, None])
def test_grant_issuance_refuses_non_false_d_without_writes(grant_board, monkeypatch, gate):
    with kbc.connect_closing() as conn:
        grant = _next_grant(conn, grant_board)
        monkeypatch.setattr(kbd, "BOARD_EXECUTION_ENABLED", gate)
        before = list(conn.iterdump())
        with pytest.raises(keg.TaskExecutionGrantError, match="D gate"):
            keg.issue_task_execution_grant(conn, grant)
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize("gate", [True, None])
def test_exact_grant_dispatch_refuses_non_false_d_without_writes(grant_board, monkeypatch, gate):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        monkeypatch.setattr(kbd, "BOARD_EXECUTION_ENABLED", gate)
        before = list(conn.iterdump())
        spawned = []
        with pytest.raises(keg.TaskExecutionGrantError, match="D gate"):
            keg.dispatch_granted_target(
                conn, grant_board["task_id"], execution_grant=ref,
                spawn_fn=lambda *args: spawned.append(args), ttl_seconds=None, board=None,
                failure_limit=3, stale_timeout_seconds=0, reconcile_orphans=True,
                max_spawn=None, max_in_progress=None, max_in_progress_per_profile=None,
            )
        assert not spawned
        assert list(conn.iterdump()) == before


def test_dispatch_entry_rejects_unknown_d_for_grant(grant_board, monkeypatch):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        monkeypatch.setattr(kbd, "BOARD_EXECUTION_ENABLED", None)
        before = list(conn.iterdump())
        with pytest.raises(keg.TaskExecutionGrantError, match="D gate"):
            kbd.dispatch_once(conn, target_task_id=grant_board["task_id"], execution_grant=ref,
                              spawn_fn=lambda *_args, **_kwargs: pytest.fail("unexpected spawn"))
        assert list(conn.iterdump()) == before


def test_retired_prior_run_allows_a_new_task_grant(grant_board):
    with kbc.connect_closing() as conn:
        _grant, ref = _issue(conn, grant_board)
        old_task, receipt = keg.consume_task_execution_grant(conn, ref, task_id=grant_board["task_id"])
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET status='completed', outcome='completed', ended_at=1 WHERE id=?",
                         (receipt["run_id"],))
            conn.execute("UPDATE tasks SET status='done', current_run_id=NULL, claim_lock=NULL, "
                         "claim_expires=NULL, worker_pid=NULL, worker_started_at=NULL WHERE id=?", (old_task.id,))
            assert keg.mark_terminal(conn, receipt, outcome="completed")
            kb._append_event(conn, old_task.id, "terminal_worker_reaped", {
                "pid": 424242, "worker_started_at": "fixture-fingerprint", "already_gone": True,
            }, run_id=receipt["run_id"])
        admission = dict(grant_board["admission"])
        admission["branch_name"] = "codex/grant-next-fixture"
        admission["workspace_path"] = str(grant_board["tmp"] / "worktrees" / "grant-next")
        body = json.dumps({"root_id": "t_fixture_root", "work_key": "fixture-next/v1",
                           "task_spec_digest": "b" * 64})
        task_id = kb.create_task(conn, title="next fixture", body=body, initial_status="blocked",
                                 workspace_kind="worktree", workspace_path=admission["workspace_path"],
                                 branch_name=admission["branch_name"], workspace_admission=admission,
                                 project_id="", completion_contract="local-only")
        new = _next_grant(conn, {"task_id": task_id})
        old_rows = [tuple(row) for row in conn.execute("SELECT id, payload FROM task_events WHERE kind IN (?, ?, ?)",
                                                       (keg.ISSUED_EVENT, keg.CONSUMED_EVENT, keg.TERMINAL_EVENT))]
        assert keg.issue_task_execution_grant(conn, new) == keg.grant_reference(new)
        assert [tuple(row) for row in conn.execute("SELECT id, payload FROM task_events WHERE id <= ? "
                                                   "AND kind IN (?, ?, ?)",
                                                   (old_rows[-1][0], keg.ISSUED_EVENT, keg.CONSUMED_EVENT,
                                                    keg.TERMINAL_EVENT))] == old_rows
