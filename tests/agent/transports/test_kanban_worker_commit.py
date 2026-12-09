"""Claim-bound commits against real disposable native worktrees; no Grants are issued."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agent.transports.kanban_worker_commit import commit_worktree
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_workspace as kbw
from hermes_cli import kanban_db_dispatch as dispatch


def git(path, *args):
    result = subprocess.run(['git', '-C', str(path), '-c', 'user.name=Fixture',
                             '-c', 'user.email=fixture@example.invalid', *args],
                            capture_output=True, text=True, check=True)
    return result.stdout.strip()


@pytest.fixture
def claimed_worktree(tmp_path, monkeypatch):
    home = tmp_path/'home'; home.mkdir()
    source = tmp_path/'source'; source.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_KANBAN_DB', str(home/'kanban.db'))
    monkeypatch.setenv('HERMES_KANBAN_BOARD', 'default')
    monkeypatch.setattr(dispatch, 'BOARD_EXECUTION_ENABLED', True)
    subprocess.run(['git', 'init', '-q', '-b', 'main', str(source)], check=True)
    (source/'file.txt').write_text('base\n')
    git(source, 'add', 'file.txt')
    git(source, 'commit', '-qm', 'base')
    git(source, 'remote', 'add', 'origin', 'https://github.com/fixture/repo.git')
    workspace = tmp_path/'worktrees'/'worker'
    admission = {'version':1, 'repo':'fixture/repo', 'source_root':str(source.resolve()),
                 'common_dir':git(source, 'rev-parse', '--path-format=absolute', '--git-common-dir'),
                 'remote_url':'https://github.com/fixture/repo.git', 'base_commit':git(source, 'rev-parse', 'HEAD'),
                 'branch_name':'fixture/worker', 'workspace_root':str(tmp_path.resolve()),
                 'workspace_path':str(workspace)}
    kb.init_db()
    with kbc.connect_closing() as conn:
        body = json.dumps({'publication_protocol':'wave2_v1',
                           'publication_target':{'repo':'fixture/repo', 'base':'main', 'branch':'fixture/worker'}})
        task_id = kb.create_task(conn, title='disposable', body=body, created_by='ai-colleague-stage3',
                                 completion_contract='fixture/repo', assignee='default', workspace_kind='worktree',
                                 workspace_path=str(workspace), branch_name='fixture/worker',
                                 workspace_admission=admission)
        task = kb.claim_task(conn, task_id, claimer='fixture')
        assert task is not None
        assert kbw.resolve_workspace(task, conn=conn) == workspace
    monkeypatch.setenv('HERMES_KANBAN_TASK', task_id)
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(task.current_run_id))
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', task.claim_lock)
    from agent.transports.codex_app_server import WORKER_POLICY_ENV, worker_filesystem_permissions
    monkeypatch.setenv(WORKER_POLICY_ENV, json.dumps(worker_filesystem_permissions(str(workspace)),
                                                    sort_keys=True, separators=(',', ':')))
    return workspace, task


def call(paths):
    return json.loads(commit_worktree(paths, 'fixture commit', 'Fixture', 'fixture@example.invalid'))


def test_commits_exact_paths_in_real_linked_worktree(claimed_worktree):
    workspace, task = claimed_worktree
    before = git(workspace, 'rev-parse', 'HEAD')
    (workspace/'file.txt').write_text('candidate\n')
    result = call(['file.txt'])
    assert result['status'] == 'COMMITTED'
    assert result['workspace_clean'] is True and result['remaining_changes'] == ''
    assert result['head'] == git(workspace, 'rev-parse', 'HEAD') != before
    assert git(workspace, 'show', 'HEAD:file.txt') == 'candidate'
    with kbc.connect_closing() as conn:
        events = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='worker_local_commit'",
                              (task.id,)).fetchall()
        assert len(events) == 1 and json.loads(events[0][0])['head'] == result['head']


def test_commit_reports_uncommitted_workspace_artifacts(claimed_worktree):
    workspace, _ = claimed_worktree
    (workspace/'file.txt').write_text('candidate\n')
    (workspace/'generated-cache').write_text('temporary\n')
    result = call(['file.txt'])
    assert result['status'] == 'COMMITTED'
    assert result['workspace_clean'] is False
    assert 'generated-cache' in result['remaining_changes']


@pytest.mark.parametrize('paths', [['../outside'], ['.git/config'], [':(glob)**'], ['file.txt', 'file.txt']])
def test_rejects_invalid_paths_before_git_writes(claimed_worktree, paths):
    workspace, _ = claimed_worktree
    before = git(workspace, 'rev-parse', 'HEAD')
    assert 'error' in call(paths)
    assert git(workspace, 'rev-parse', 'HEAD') == before
    assert git(workspace, 'status', '--porcelain') == ''


def test_rejects_stale_claim_without_git_writes(claimed_worktree, monkeypatch):
    workspace, task = claimed_worktree
    before = git(workspace, 'rev-parse', 'HEAD')
    (workspace/'file.txt').write_text('candidate\n')
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', task.claim_lock + '-stale')
    assert 'error' in call(['file.txt'])
    assert git(workspace, 'rev-parse', 'HEAD') == before
    assert git(workspace, 'diff', '--cached', '--name-only') == ''


def test_rechecks_claim_before_staging(claimed_worktree, monkeypatch):
    workspace, _ = claimed_worktree
    before = git(workspace, 'rev-parse', 'HEAD')
    (workspace/'file.txt').write_text('candidate\n')
    original = kbw._check_workspace_claim
    calls = 0

    def expire(conn, task):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError('claim expired at writer boundary')
        return original(conn, task)

    monkeypatch.setattr(kbw, '_check_workspace_claim', expire)
    assert 'error' in call(['file.txt'])
    assert git(workspace, 'rev-parse', 'HEAD') == before
    assert git(workspace, 'diff', '--cached', '--name-only') == ''


def test_reports_unknown_if_claim_is_lost_after_git_commit(claimed_worktree, monkeypatch):
    workspace, task = claimed_worktree
    before = git(workspace, 'rev-parse', 'HEAD')
    (workspace/'file.txt').write_text('candidate\n')
    original = kbw._check_workspace_claim
    calls = 0

    def expire(conn, current):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise ValueError('claim expired after local commit')
        return original(conn, current)

    monkeypatch.setattr(kbw, '_check_workspace_claim', expire)
    assert 'UNKNOWN' in call(['file.txt'])['error']
    assert git(workspace, 'rev-parse', 'HEAD') != before
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='worker_local_commit'",
                            (task.id,)).fetchone()[0] == 0


def test_git_hooks_and_clean_filters_do_not_run(claimed_worktree, tmp_path):
    workspace, _ = claimed_worktree
    source = tmp_path/'source'
    hook_marker = tmp_path/'hook-ran'
    filter_marker = tmp_path/'filter-ran'
    hook = source/'.git'/'hooks'/'pre-commit'
    hook.write_text('#!/bin/sh\ntouch ' + str(hook_marker) + '\n')
    hook.chmod(0o700)
    git(source, 'config', 'filter.fixture.clean', 'touch ' + str(filter_marker) + '; cat')
    (workspace/'.gitattributes').write_text('file.txt filter=fixture\n')
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    assert not hook_marker.exists() and not filter_marker.exists()
    assert git(workspace, 'show', 'HEAD:file.txt') == 'candidate'


def test_refuses_git_config_include_in_writable_workspace(claimed_worktree, tmp_path):
    workspace, _ = claimed_worktree
    source = tmp_path/'source'
    include = workspace/'included-config'
    include.write_text('[filter "fixture"]\n clean = cat\n')
    git(source, 'config', '--local', 'include.path', str(include))
    (workspace/'file.txt').write_text('candidate\n')
    before = git(workspace, 'rev-parse', 'HEAD')
    assert 'error' in call(['file.txt'])
    assert git(workspace, 'rev-parse', 'HEAD') == before
    assert git(workspace, 'diff', '--cached', '--name-only') == ''


def test_refuses_existing_staged_changes(claimed_worktree):
    workspace, _ = claimed_worktree
    before = git(workspace, 'rev-parse', 'HEAD')
    (workspace/'file.txt').write_text('candidate\n')
    git(workspace, 'add', 'file.txt')
    assert 'error' in call(['file.txt'])
    assert git(workspace, 'rev-parse', 'HEAD') == before
    assert git(workspace, 'diff', '--cached', '--name-only') == 'file.txt'


def test_refuses_inherited_git_index_redirect(claimed_worktree, monkeypatch, tmp_path):
    workspace, _ = claimed_worktree
    (workspace/'file.txt').write_text('candidate\n')
    monkeypatch.setenv('GIT_INDEX_FILE', str(tmp_path/'elsewhere'))
    assert 'error' in call(['file.txt'])
    assert not (tmp_path/'elsewhere').exists()


def test_refuses_git_executable_from_workspace(claimed_worktree, monkeypatch):
    workspace, _ = claimed_worktree
    marker = workspace/'fake-git-ran'
    executable = workspace/'git'
    executable.write_text('#!/bin/sh\ntouch ' + str(marker) + '\n')
    executable.chmod(0o700)
    monkeypatch.setenv('PATH', str(workspace) + os.pathsep + os.environ['PATH'])
    assert 'error' in call(['file.txt'])
    assert not marker.exists()


def test_publication_intent_rejects_workspace_git_before_invocation(claimed_worktree, monkeypatch):
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, _ = claimed_worktree
    head = git(workspace, 'rev-parse', 'HEAD')
    marker = workspace/'fake-git-ran'
    executable = workspace/'git'
    executable.write_text('#!/bin/sh\ntouch ' + str(marker) + '\n')
    executable.chmod(0o700)
    monkeypatch.setenv('PATH', str(workspace) + os.pathsep + os.environ['PATH'])
    result = json.loads(publication_intent('fixture/repo', 'main', 'fixture/worker', head))
    assert 'error' in result
    assert not marker.exists()


def test_refuses_review_run(claimed_worktree):
    workspace, task = claimed_worktree
    before = git(workspace, 'rev-parse', 'HEAD')
    (workspace/'file.txt').write_text('candidate\n')
    with kbc.connect_closing() as conn:
        row = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='claimed'",
                           (task.id, task.current_run_id)).fetchone()
        payload = json.loads(row[0])
        payload['source_status'] = 'review'
        conn.execute("UPDATE task_events SET payload=? WHERE task_id=? AND run_id=? AND kind='claimed'",
                     (json.dumps(payload), task.id, task.current_run_id))
        conn.commit()
    assert 'error' in call(['file.txt'])
    assert git(workspace, 'rev-parse', 'HEAD') == before


def test_refuses_missing_claim_event(claimed_worktree):
    workspace, task = claimed_worktree
    before = git(workspace, 'rev-parse', 'HEAD')
    (workspace/'file.txt').write_text('candidate\n')
    with kbc.connect_closing() as conn:
        conn.execute("DELETE FROM task_events WHERE task_id=? AND run_id=? AND kind='claimed'",
                     (task.id, task.current_run_id))
        conn.commit()
    assert 'error' in call(['file.txt'])
    assert git(workspace, 'rev-parse', 'HEAD') == before


@pytest.fixture
def fake_publication(claimed_worktree, tmp_path, monkeypatch):
    """A real local Git remote and an explicitly simulated GitHub CLI."""
    from agent.transports import kanban_worker_publish as publisher
    from hermes_cli import kanban_pr_acceptance as acceptance

    workspace, task = claimed_worktree
    home = tmp_path/'home'
    (home/'.env').write_text('GH_TOKEN=fixture-token-only\n')
    monkeypatch.delenv('GH_TOKEN', raising=False)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    monkeypatch.setattr(acceptance, '_assignee_profile_home', lambda _: str(home))
    remote = tmp_path/'remote.git'
    subprocess.run(['git', 'init', '--bare', '-q', str(remote)], check=True)
    fakebin = tmp_path/'bin'; fakebin.mkdir()
    state = tmp_path/'pr.json'
    count = tmp_path/'post-count'
    lost = tmp_path/'lost-response'
    bad_base = tmp_path/'bad-base'
    calls = tmp_path/'api-calls'
    gh = fakebin/'gh'
    gh.write_text('#!/usr/bin/python3\n'
        'import json,os,pathlib,subprocess,sys\n'
        f'remote={str(remote)!r}; state=pathlib.Path({str(state)!r}); count=pathlib.Path({str(count)!r}); lost=pathlib.Path({str(lost)!r}); calls=pathlib.Path({str(calls)!r}); bad_base=pathlib.Path({str(bad_base)!r})\n'
        'if sys.argv[1:3]==["auth","token"]: print("fixture-token-only"); sys.exit(0)\n'
        'if os.environ.get("GH_TOKEN"): assert os.environ["GH_TOKEN"]=="fixture-token-only"\n'
        'else: assert "fixture-token-only" in (pathlib.Path(os.environ["GH_CONFIG_DIR"])/"hosts.yml").read_text()\n'
        'args=sys.argv[1:]; endpoint=next(x for x in args if x.startswith("repos/"))\n'
        'with calls.open("a") as f: f.write(endpoint+"\\n")\n'
        'if "POST" in args:\n'
        ' data=json.load(sys.stdin); assert data["draft"] is True and data["head"]=="fixture/worker" and data["base"]=="main"\n'
        ' count.write_text(str(int(count.read_text())+1 if count.exists() else 1))\n'
        ' sha=subprocess.check_output(["git","--git-dir",remote,"rev-parse","refs/heads/fixture/worker"],text=True).strip()\n'
        ' pr={"html_url":"https://github.com/fixture/repo/pull/1","state":"open","draft":True,"head":{"sha":sha,"ref":"fixture/worker","repo":{"full_name":"fixture/repo"}},"base":{"ref":"main","repo":{"full_name":"fixture/repo"}}}\n'
        ' if bad_base.exists(): pr["base"]["repo"]["full_name"]="other/repo"\n'
        ' state.write_text(json.dumps(pr))\n'
        ' if lost.exists(): sys.exit(1)\n'
        ' print(json.dumps({"html_url":pr["html_url"]}))\n'
        'elif "/git/ref/" in endpoint:\n'
        ' sha=subprocess.check_output(["git","--git-dir",remote,"rev-parse","refs/heads/fixture/worker"],text=True).strip(); print(json.dumps({"object":{"sha":sha}}))\n'
        'elif "/pulls?" in endpoint:\n'
        ' print(json.dumps([[json.loads(state.read_text())] if state.exists() else []]))\n'
        'else:\n'
        ' pr=json.loads(state.read_text()); pr["head"]["sha"]=subprocess.check_output(["git","--git-dir",remote,"rev-parse","refs/heads/fixture/worker"],text=True).strip(); print(json.dumps(pr))\n')
    gh.chmod(0o700)
    monkeypatch.setenv('PATH', str(fakebin) + os.pathsep + os.environ['PATH'])
    monkeypatch.setattr(publisher, '_github_url', lambda _: remote.as_uri())
    return workspace, task, remote, state, count, lost


def _publication_args(workspace):
    return {'repo':'fixture/repo', 'base':'main', 'branch':'fixture/worker',
            'head':git(workspace, 'rev-parse', 'HEAD')}


def test_revision_recovery_requires_previous_matching_push_and_remote_head(monkeypatch):
    from agent.transports import kanban_worker_publish as publisher
    from hermes_cli import kanban_pr_acceptance as acceptance, kanban_pr_acceptance_store as store

    intent = {'repo': 'fixture/repo', 'base': 'main', 'branch': 'fixture/worker', 'head': 'b' * 40}
    full_intent = {**intent, 'implementer': 'default'}
    events = {('wave2_handoff', None): (10, {}), ('wave2_push_attempt', None): (12, intent),
              ('wave2_publication_intent', 2): (11, full_intent),
              ('wave2_publication_intent', 3): (13, full_intent)}
    monkeypatch.setattr(store, '_wave2_event', lambda conn, task, kind, run_id=None: events.get((kind, run_id)))
    class Conn:
        def execute(self, *args):
            return self
        def fetchone(self):
            return (2,)
    conn = Conn()
    assert publisher._prior_revision_push(conn, 'task', 3, intent) == 12
    events[('wave2_push_attempt', None)] = (9, intent)
    assert publisher._prior_revision_push(conn, 'task', 3, intent) is None
    events[('wave2_push_attempt', None)] = (12, {**intent, 'head': 'c' * 40})
    assert publisher._prior_revision_push(conn, 'task', 3, intent) is None
    monkeypatch.setattr(acceptance, 'verify_publication', lambda *args, **kwargs: False)
    with pytest.raises(ValueError, match='UNKNOWN'):
        publisher._check_remote_before_push('fixture/repo', 'main', 'fixture/worker',
            {'url': 'https://github.com/fixture/repo/pull/1', 'head': 'a' * 40}, 'default', {}, intent['head'])


def test_publication_url_requires_a_canonical_github_repository():
    from agent.transports.kanban_worker_publish import _github_url

    assert _github_url('fixture/repo') == 'https://github.com/fixture/repo.git'
    with pytest.raises(ValueError):
        _github_url('fixture/repo/extra')


@pytest.mark.platforms('macos')
def test_publishes_one_draft_and_hands_off(fake_publication):
    from agent.transports.kanban_publication_mcp import publication_intent
    from hermes_cli.profiles import create_profile

    workspace, task, remote, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('publish candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    (workspace/'file.txt').write_text('after intent\n')
    assert 'error' in call(['file.txt'])
    assert git(workspace, 'rev-parse', 'HEAD') == args['head']
    git(workspace, 'checkout', '--', 'file.txt')
    result = json.loads(publication_intent(**args, attempt=True))
    assert result == {'status':'PUBLISHED', 'published_pr':'https://github.com/fixture/repo/pull/1',
                      'head_sha':args['head']}
    assert git(remote, 'rev-parse', 'refs/heads/fixture/worker') == args['head']
    assert count.read_text() == '1'
    assert 'error' in json.loads(publication_intent(**args, attempt=True))
    assert count.read_text() == '1'
    create_profile('reviewer', no_alias=True)
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_publication_attempt'",
                            (task.id,)).fetchone()[0] == 1
        assert kb.request_review(conn, task.id, summary='ready', reviewer='reviewer',
                                 expected_run_id=task.current_run_id, expected_claim_lock=task.claim_lock,
                                 metadata={'published_pr':result['published_pr'], 'head_sha':args['head']})
        assert kb.get_task(conn, task.id).status == 'review'


@pytest.mark.platforms('macos')
@pytest.mark.parametrize('lost_response', [False, True])
def test_review_revision_pushes_to_original_draft_once(fake_publication, monkeypatch, lost_response):
    from agent.transports.kanban_publication_mcp import publication_intent
    from agent.transports import kanban_worker_publish as publisher
    from hermes_cli.profiles import create_profile

    workspace, first, remote, _, count, _ = fake_publication
    create_profile('reviewer', no_alias=True)
    (workspace/'file.txt').write_text('first\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    published = json.loads(publication_intent(**args, attempt=True))
    url = published['published_pr']
    with kbc.connect_closing() as conn:
        assert kb.request_review(conn, first.id, reviewer='reviewer', expected_run_id=first.current_run_id,
            expected_claim_lock=first.claim_lock, metadata={'published_pr':url, 'head_sha':args['head']})
        review = kb.claim_review_task(conn, first.id, claimer='reviewer:test')
        db = Path(conn.execute('PRAGMA database_list').fetchone()[2])
        monkeypatch.setattr(kb, 'kanban_db_path', lambda board=None: db)
        request = 'kanban:' + json.dumps(['default', first.id, review.current_run_id], separators=(',', ':'))
        kb._append_event(conn, first.id, 'owner_admitted', {'session_id':'s', 'request_id':request,
            'db':'/owner/state.db', 'pid':123, 'birth':42.0}, run_id=review.current_run_id)
        kb._append_event(conn, first.id, 'owner_admission_bound', {'session_id':'s', 'request_id':request,
            'admission_id':'a'}, run_id=review.current_run_id)
        assert kb.request_changes(conn, first.id, reason='revise', expected_run_id=review.current_run_id,
                                  expected_claim_lock=review.claim_lock) == (True, 'default')
        second = kb.claim_task(conn, first.id, claimer='developer:second')
        assert kbw.resolve_workspace(second, conn=conn) == workspace
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(second.current_run_id))
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', second.claim_lock)
    (workspace/'file.txt').write_text('revised\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    revised = _publication_args(workspace)
    if lost_response:
        push = publisher._push_exact
        def push_then_lose_response(*args):
            push(*args)
            raise ValueError('simulated lost push response')
        monkeypatch.setattr(publisher, '_push_exact', push_then_lose_response)
        assert 'error' in json.loads(publication_intent(**revised, attempt=True))
        assert git(remote, 'rev-parse', 'refs/heads/fixture/worker') == revised['head']
        with kbc.connect_closing() as conn:
            conn.execute('UPDATE tasks SET claim_expires=1 WHERE id=?', (first.id,))
            conn.commit()
            assert kb.release_stale_claims(conn) == 1
            second = kb.claim_task(conn, first.id, claimer='developer:recovery')
            assert kbw.resolve_workspace(second, conn=conn) == workspace
        monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(second.current_run_id))
        monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', second.claim_lock)
        monkeypatch.setattr(publisher, '_push_exact', lambda *args: pytest.fail('recovery repeated push'))
    result = json.loads(publication_intent(**revised, attempt=True))
    assert result == {'status':'PUBLISHED', 'published_pr':url, 'head_sha':revised['head']}
    assert git(remote, 'rev-parse', 'refs/heads/fixture/worker') == revised['head']
    assert count.read_text() == '1'
    assert 'error' in json.loads(publication_intent(**revised, attempt=True))
    with kbc.connect_closing() as conn:
        assert kb.request_review(conn, first.id, reviewer='reviewer', expected_run_id=second.current_run_id,
            expected_claim_lock=second.claim_lock, metadata={'published_pr':url, 'head_sha':revised['head']})


@pytest.mark.platforms('macos')
def test_publishes_with_protected_file_backed_gh_profile(fake_publication, tmp_path, monkeypatch):
    from agent.transports.codex_app_server import WORKER_POLICY_ENV, worker_filesystem_permissions
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, _, remote, _, count, _ = fake_publication
    gh_config = tmp_path/'profile-gh'; gh_config.mkdir()
    (gh_config/'hosts.yml').write_text('github.com:\n  user: fixture\n  oauth_token: fixture-token-only\n')
    (tmp_path/'home'/'.env').write_text('GH_CONFIG_DIR=' + str(gh_config) + '\n')
    monkeypatch.setenv(WORKER_POLICY_ENV, json.dumps(worker_filesystem_permissions(str(workspace)),
                                                    sort_keys=True, separators=(',', ':')))
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    assert json.loads(publication_intent(**args, attempt=True))['status'] == 'PUBLISHED'
    assert git(remote, 'rev-parse', 'refs/heads/fixture/worker') == args['head']
    assert count.read_text() == '1'


@pytest.mark.platforms('macos')
def test_publishes_with_protected_keychain_backed_gh_profile(fake_publication, tmp_path, monkeypatch):
    from agent.transports.codex_app_server import WORKER_POLICY_ENV, worker_filesystem_permissions
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, _, remote, _, count, _ = fake_publication
    gh_config = tmp_path/'profile-gh'; gh_config.mkdir()
    (gh_config/'hosts.yml').write_text('github.com:\n  user: fixture\n  users:\n    fixture: {}\n')
    (tmp_path/'home'/'.env').write_text('GH_CONFIG_DIR=' + str(gh_config) + '\n')
    monkeypatch.setenv(WORKER_POLICY_ENV, json.dumps(worker_filesystem_permissions(str(workspace)),
                                                    sort_keys=True, separators=(',', ':')))
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    assert json.loads(publication_intent(**args, attempt=True))['status'] == 'PUBLISHED'
    assert git(remote, 'rev-parse', 'refs/heads/fixture/worker') == args['head']
    assert count.read_text() == '1'


@pytest.mark.platforms('macos')
def test_unavailable_profile_credentials_fail_before_push(fake_publication, tmp_path, monkeypatch):
    from agent.transports.codex_app_server import WORKER_POLICY_ENV, worker_filesystem_permissions
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, task, _, _, count, _ = fake_publication
    gh_config = tmp_path/'empty-gh'; gh_config.mkdir()
    (tmp_path/'home'/'.env').write_text('GH_CONFIG_DIR=' + str(gh_config) + '\n')
    monkeypatch.setenv(WORKER_POLICY_ENV, json.dumps(worker_filesystem_permissions(str(workspace)),
                                                    sort_keys=True, separators=(',', ':')))
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    assert 'UNKNOWN' in json.loads(publication_intent(**args, attempt=True))['error']
    assert not count.exists() and not (tmp_path/'api-calls').exists()
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 0


@pytest.mark.platforms('macos')
def test_lost_create_response_is_unknown_and_never_retried(fake_publication, tmp_path, monkeypatch, capsys):
    import argparse
    from agent.transports.kanban_publication_mcp import publication_intent
    from hermes_cli import kanban as cli

    workspace, task, _, state, count, lost = fake_publication
    (workspace/'file.txt').write_text('publish candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    lost.touch()
    assert 'UNKNOWN' in json.loads(publication_intent(**args, attempt=True))['error']
    assert state.exists() and count.read_text() == '1'
    prior_calls = (tmp_path/'api-calls').read_text()
    assert 'error' in json.loads(publication_intent(**args, attempt=True))
    assert count.read_text() == '1'
    assert (tmp_path/'api-calls').read_text() == prior_calls
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_publication_attempt'",
                            (task.id,)).fetchone()[0] == 1
    for name in ('HERMES_KANBAN_TASK', 'HERMES_KANBAN_RUN_ID', 'HERMES_KANBAN_CLAIM_LOCK'):
        monkeypatch.delenv(name)
    monkeypatch.setattr(cli, '_publication_recovery_grant', lambda path: None)
    parser = argparse.ArgumentParser()
    cli.build_parser(parser.add_subparsers(dest='top'))
    argv = ['kanban', 'publication-intent', task.id, '--repo', args['repo'], '--base', args['base'],
            '--branch', args['branch'], '--head', args['head'], '--reconcile']
    assert cli.kanban_command(parser.parse_args(argv)) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt['status'] == 'MATCHED_READ_ONLY' and receipt['pr_url'] == 'https://github.com/fixture/repo/pull/1'
    assert count.read_text() == '1'
    monkeypatch.setattr(cli, '_publication_recovery_grant', lambda path: {'work_item': {'enabled': True, 'root_id': 'other'}})
    assert cli.kanban_command(parser.parse_args(argv)) == 0
    assert json.loads(capsys.readouterr().out)['pr_url'] == receipt['pr_url']
    wrong = argv.copy(); wrong[wrong.index('--head') + 1] = 'a' * 40
    assert cli.kanban_command(parser.parse_args(wrong)) == 1
    from hermes_cli import kanban_pr_acceptance as acceptance
    api = acceptance._api
    def ambiguous(endpoint, **kwargs):
        result = api(endpoint, **kwargs)
        return [result[0] * 2] if '/pulls?' in endpoint else result
    monkeypatch.setattr(acceptance, '_api', ambiguous)
    assert cli.kanban_command(parser.parse_args(argv)) == 1
    monkeypatch.setattr(acceptance, '_api', api)
    from agent.transports import kanban_worker_publish as publisher
    with kbc.connect_closing() as conn:
        conn.execute('UPDATE tasks SET claim_expires=1 WHERE id=?', (task.id,))
        conn.commit()
        assert kb.release_stale_claims(conn) == 1
        recovery = kb.claim_task(conn, task.id, claimer='developer:recover-created-pr')
        assert kbw.resolve_workspace(recovery, conn=conn) == workspace
    monkeypatch.setenv('HERMES_KANBAN_TASK', task.id)
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(recovery.current_run_id))
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', recovery.claim_lock)
    (workspace/'file.txt').write_text('before recovery\n')
    assert 'error' in call(['file.txt'])
    assert git(workspace, 'rev-parse', 'HEAD') == args['head']
    git(workspace, 'checkout', '--', 'file.txt')
    monkeypatch.setattr(publisher, '_push_exact', lambda *args: pytest.fail('recovery repeated push'))
    monkeypatch.setattr(publisher, '_create_draft', lambda *args: pytest.fail('recovery repeated PR creation'))
    recovered = json.loads(publication_intent(**args, attempt=True))
    assert recovered == {'status': 'PUBLISHED', 'published_pr': receipt['pr_url'], 'head_sha': args['head']}
    (workspace/'file.txt').write_text('undelivered change\n')
    assert 'error' in call(['file.txt'])
    assert git(workspace, 'rev-parse', 'HEAD') == args['head']
    git(workspace, 'checkout', '--', 'file.txt')
    from hermes_cli.profiles import create_profile
    create_profile('reviewer', no_alias=True)
    with kbc.connect_closing() as conn:
        assert kb.request_review(conn, task.id, reviewer='reviewer', expected_run_id=recovery.current_run_id,
            expected_claim_lock=recovery.claim_lock,
            metadata={'published_pr':receipt['pr_url'], 'head_sha':args['head']})


@pytest.mark.platforms('macos')
def test_existing_pr_prevents_push(fake_publication):
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, task, remote, state, count, _ = fake_publication
    (workspace/'file.txt').write_text('publish candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    state.write_text(json.dumps({'existing':'conflicting PR'}))
    assert 'UNKNOWN' in json.loads(publication_intent(**args, attempt=True))['error']
    assert not count.exists()
    assert subprocess.run(['git', '-C', str(remote), 'show-ref', '--verify', '--quiet',
                           'refs/heads/fixture/worker'], check=False).returncode != 0
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 0


@pytest.mark.parametrize('mismatch', ['repo', 'base', 'branch', 'head', 'claim'])
def test_publication_rejects_wrong_identity_before_external_access(fake_publication, tmp_path, monkeypatch, mismatch):
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, task, _, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    if mismatch == 'claim':
        monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', task.claim_lock + '-stale')
    else:
        args[mismatch] = {'repo':'other/repo', 'base':'other', 'branch':'other', 'head':'0' * 40}[mismatch]
    assert 'error' in json.loads(publication_intent(**args, attempt=True))
    assert not count.exists() and not (tmp_path/'api-calls').exists()
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind IN "
                            "('wave2_publication_intent','wave2_push_attempt','wave2_publication_attempt')",
                            (task.id,)).fetchone()[0] == 0


@pytest.mark.platforms('macos')
def test_concurrent_publications_create_at_most_one_draft(fake_publication):
    from concurrent.futures import ThreadPoolExecutor
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, task, _, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: json.loads(publication_intent(**args, attempt=True)), range(2)))
    assert sum(result.get('status') == 'PUBLISHED' for result in outcomes) == 1
    assert sum('error' in result for result in outcomes) == 1
    assert count.read_text() == '1'
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_publication_attempt'",
                            (task.id,)).fetchone()[0] == 1


@pytest.mark.platforms('macos')
def test_publication_tempfiles_ignore_workspace_tmpdir(fake_publication, monkeypatch):
    import tempfile
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, _, _, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    monkeypatch.setattr(tempfile, 'tempdir', str(workspace))
    assert json.loads(publication_intent(**args, attempt=True))['status'] == 'PUBLISHED'
    assert count.read_text() == '1'
    assert not list(workspace.glob('hermes-publish-*'))


@pytest.mark.platforms('macos')
def test_push_failure_is_unknown_and_never_retried(fake_publication, tmp_path, monkeypatch):
    from agent.transports import kanban_worker_publish as publisher
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, task, _, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('publish candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    monkeypatch.setattr(publisher, '_github_url', lambda _: (tmp_path/'missing.git').as_uri())
    assert 'UNKNOWN' in json.loads(publication_intent(**args, attempt=True))['error']
    prior_calls = (tmp_path/'api-calls').read_text()
    assert 'error' in json.loads(publication_intent(**args, attempt=True))
    assert (tmp_path/'api-calls').read_text() == prior_calls
    assert not count.exists()
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_publication_attempt'",
                            (task.id,)).fetchone()[0] == 0



@pytest.mark.platforms('macos')
def test_lost_push_response_recovers_in_later_run_without_repeating_push(fake_publication, tmp_path, monkeypatch):
    from agent.transports import kanban_worker_publish as publisher
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, task, remote, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    original = publisher._push_exact

    def push_then_timeout(*positional, **keywords):
        original(*positional, **keywords)
        raise subprocess.TimeoutExpired('fixture push', 1)

    monkeypatch.setattr(publisher, '_push_exact', push_then_timeout)
    assert 'UNKNOWN' in json.loads(publication_intent(**args, attempt=True))['error']
    assert git(remote, 'rev-parse', 'refs/heads/fixture/worker') == args['head']
    prior_calls = (tmp_path/'api-calls').read_text()
    assert 'error' in json.loads(publication_intent(**args, attempt=True))
    assert (tmp_path/'api-calls').read_text() == prior_calls and not count.exists()
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_publication_attempt'",
                            (task.id,)).fetchone()[0] == 0


    # A later Run may read back the exact pushed ref, but must never repeat the push.
    with kbc.connect_closing() as conn:
        conn.execute('UPDATE tasks SET claim_expires=1 WHERE id=?', (task.id,))
        conn.commit()
        assert kb.release_stale_claims(conn) == 1
        recovery = kb.claim_task(conn, task.id, claimer='developer:recovery')
        assert kbw.resolve_workspace(recovery, conn=conn) == workspace
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(recovery.current_run_id))
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', recovery.claim_lock)
    monkeypatch.setattr(publisher, '_push_exact', lambda *args: pytest.fail('recovery repeated push'))
    git(remote, 'update-ref', 'refs/heads/fixture/worker', git(workspace, 'rev-parse', 'HEAD^'))
    assert 'UNKNOWN' in json.loads(publication_intent(**args, attempt=True))['error']
    assert not count.exists()
    git(remote, 'update-ref', 'refs/heads/fixture/worker', args['head'])
    published = json.loads(publication_intent(**args, attempt=True))
    assert published['status'] == 'PUBLISHED' and published['head_sha'] == args['head']
    assert count.read_text() == '1'
    assert 'error' in json.loads(publication_intent(**args, attempt=True))
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_publication_attempt'",
                            (task.id,)).fetchone()[0] == 1

@pytest.mark.platforms('macos')
def test_push_never_force_updates_an_unrelated_remote_head(fake_publication, tmp_path):
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, task, remote, _, count, _ = fake_publication
    other = tmp_path/'other'; other.mkdir()
    subprocess.run(['git', 'init', '-q', '-b', 'main', str(other)], check=True)
    git(other, 'commit', '--allow-empty', '-qm', 'unrelated')
    old_head = git(other, 'rev-parse', 'HEAD')
    git(other, 'push', remote.as_uri(), 'HEAD:refs/heads/fixture/worker')
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    assert 'UNKNOWN' in json.loads(publication_intent(**args, attempt=True))['error']
    assert git(remote, 'rev-parse', 'refs/heads/fixture/worker') == old_head
    assert not count.exists()
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 1


@pytest.mark.platforms('macos')
@pytest.mark.parametrize('drift', ['claim', 'workspace'])
def test_drift_after_push_prevents_pr_creation(fake_publication, monkeypatch, drift):
    from agent.transports import kanban_worker_publish as publisher
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, task, _, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    original = publisher._push_exact

    def push_then_drift(*positional, **keywords):
        original(*positional, **keywords)
        if drift == 'workspace':
            (workspace/'file.txt').write_text('changed after push\n')
        else:
            with kbc.connect_closing() as conn:
                conn.execute("UPDATE tasks SET claim_lock='replaced' WHERE id=?", (task.id,))
                conn.commit()

    monkeypatch.setattr(publisher, '_push_exact', push_then_drift)
    assert 'UNKNOWN' in json.loads(publication_intent(**args, attempt=True))['error']
    assert not count.exists()
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_publication_attempt'",
                            (task.id,)).fetchone()[0] == 0


def test_hidden_git_index_state_blocks_publication(fake_publication):
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, task, _, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('committed candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    git(workspace, 'update-index', '--assume-unchanged', 'file.txt')
    (workspace/'file.txt').write_text('hidden modification\n')
    assert 'UNKNOWN' in json.loads(publication_intent(**args, attempt=True))['error']
    assert not count.exists()
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 0


def test_changed_profile_credential_path_blocks_publication(fake_publication, tmp_path):
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, task, _, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    (tmp_path/'home'/'.env').write_text('GH_TOKEN=fixture-token-only\nGH_CONFIG_DIR=' + str(tmp_path/'new-gh') + '\n')
    assert 'UNKNOWN' in json.loads(publication_intent(**args, attempt=True))['error']
    assert not count.exists() and not (tmp_path/'api-calls').exists()
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 0


@pytest.mark.platforms('linux')
def test_publication_refuses_unqualified_linux_credentials(fake_publication, tmp_path):
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, task, _, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    assert 'not qualified' in json.loads(publication_intent(**args, attempt=True))['error']
    assert not count.exists() and not (tmp_path/'api-calls').exists()
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                            (task.id,)).fetchone()[0] == 0


@pytest.mark.platforms('macos')
def test_wrong_base_repository_after_create_is_unknown(fake_publication, tmp_path):
    from agent.transports.kanban_publication_mcp import publication_intent

    workspace, _, _, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('candidate\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    assert json.loads(publication_intent(**args))['status'] == 'INTENT_RECORDED'
    (tmp_path/'bad-base').touch()
    assert 'UNKNOWN' in json.loads(publication_intent(**args, attempt=True))['error']
    assert count.read_text() == '1'
    assert 'error' in json.loads(publication_intent(**args, attempt=True))
    assert count.read_text() == '1'


@pytest.mark.platforms('macos')
def test_model_selected_mcp_publishes_and_hands_off(fake_publication, monkeypatch, tmp_path):
    import psutil
    from agent.transports.codex_app_server_session import CodexAppServerSession
    from hermes_cli.profiles import create_profile
    from tests.fakes.providers import catalog_fake
    from tests.fakes.providers.catalog_fake import CatalogFake

    codex = shutil.which('codex')
    if not codex:
        pytest.skip('real Codex app-server is unavailable')
    workspace, task, remote, _, count, _ = fake_publication
    (workspace/'file.txt').write_text('published via MCP\n')
    assert call(['file.txt'])['status'] == 'COMMITTED'
    args = _publication_args(workspace)
    real_git = shutil.which('git')
    wrapper = tmp_path/'bin'/'git'
    wrapper.write_text('#!/usr/bin/python3\nimport os,sys\n'
        + f'real={real_git!r}; local={remote.as_uri()!r}\n'
        + 'assert not any("://" in a and a!="https://github.com/fixture/repo.git" for a in sys.argv[1:])\n'
        + 'args=[local if a=="https://github.com/fixture/repo.git" else a for a in sys.argv[1:]]\n'
        + 'os.execv(real,[real,*args])\n')
    wrapper.chmod(0o700)
    config = tmp_path/'codex'; config.mkdir()
    original_events = catalog_fake._responses_events

    def namespaced_events(provider, text, call_id):
        events = original_events(provider, text, call_id)
        for event in events:
            item = event.get('item') or {}
            if item.get('type') == 'function_call':
                item['namespace'] = 'mcp__hermes_tools'
        return events

    monkeypatch.setattr(catalog_fake, '_responses_events', namespaced_events)
    with CatalogFake(tool_name='kanban_publication_intent', tool_args={**args, 'attempt':True},
                     routes={'/v1/responses':'responses'}) as fake:
        for key, value in fake.proxy_env().items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv('FIXTURE_API_KEY', 'local-test-only')
        (config/'config.toml').write_text(
            'model_provider="fixture"\nmodel="fixture"\napproval_policy="never"\n'
            '[model_providers.fixture]\nname="fixture"\nbase_url="'+fake.origin+'/v1"\n'
            'wire_api="responses"\nenv_key="FIXTURE_API_KEY"\n')
        session = CodexAppServerSession(cwd=str(workspace), codex_bin=codex, codex_home=str(config),
                                        model='fixture', model_provider='fixture')
        observed = []
        try:
            thread = session.ensure_started()
            response = session._client.request('mcpServer/tool/call', {'threadId':thread, 'server':'hermes-tools',
                'tool':'kanban_publication_intent', 'arguments':args}, timeout=30)
            assert 'INTENT_RECORDED' in json.dumps(response), response
            result = session.run_turn('Publish the committed candidate.', turn_timeout=60)
            assert result.error is None and result.final_text == 'CATALOG-TURN-COMPLETE', result
            outputs = [item.get('output', '') for request in fake.inference()
                       for item in request.body.get('input', []) if item.get('type') == 'function_call_output']
            assert any('PUBLISHED' in str(output) for output in outputs), outputs
            assert all('fixture-token-only' not in str(output) for output in outputs)
            assert count.read_text() == '1'
            assert git(remote, 'rev-parse', 'refs/heads/fixture/worker') == args['head']
            root = psutil.Process(session._client._proc.pid)
            observed = [root, *root.children(recursive=True)]
            assert len(observed) >= 2
        finally:
            session.close()
        _, alive = psutil.wait_procs(observed, timeout=5)
        assert not alive
    create_profile('reviewer', no_alias=True)
    with kbc.connect_closing() as conn:
        assert kb.request_review(conn, task.id, summary='ready', reviewer='reviewer',
            expected_run_id=task.current_run_id, expected_claim_lock=task.claim_lock,
            metadata={'published_pr':'https://github.com/fixture/repo/pull/1', 'head_sha':args['head']})
        assert kb.get_task(conn, task.id).status == 'review'


@pytest.mark.platforms('posix')
def test_model_selected_mcp_commits_linked_worktree(claimed_worktree, monkeypatch, tmp_path):
    from agent.transports.codex_app_server_session import CodexAppServerSession
    from tests.fakes.providers import catalog_fake
    from tests.fakes.providers.catalog_fake import CatalogFake

    codex = shutil.which('codex')
    if not codex:
        pytest.skip('real Codex app-server is unavailable')
    workspace, _ = claimed_worktree
    (workspace/'file.txt').write_text('model-selected change\n')
    config = tmp_path/'codex'; config.mkdir()
    original_events = catalog_fake._responses_events

    def namespaced_events(provider, text, call_id):
        events = original_events(provider, text, call_id)
        for event in events:
            item = event.get('item') or {}
            if item.get('type') == 'function_call':
                item['namespace'] = 'mcp__hermes_tools'
        return events

    monkeypatch.setattr(catalog_fake, '_responses_events', namespaced_events)
    args = {'paths':['file.txt'], 'message':'fixture commit', 'author_name':'Fixture',
            'author_email':'fixture@example.invalid'}
    with CatalogFake(tool_name='kanban_commit', tool_args=args, routes={'/v1/responses':'responses'}) as fake:
        for key, value in fake.proxy_env().items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv('FIXTURE_API_KEY', 'local-test-only')
        (config/'config.toml').write_text(
            'model_provider="fixture"\nmodel="fixture"\napproval_policy="never"\n'
            '[model_providers.fixture]\nname="fixture"\nbase_url="'+fake.origin+'/v1"\n'
            'wire_api="responses"\nenv_key="FIXTURE_API_KEY"\n')
        session = CodexAppServerSession(cwd=str(workspace), codex_bin=codex, codex_home=str(config),
                                        model='fixture', model_provider='fixture')
        try:
            result = session.run_turn('Commit the selected workspace file.', turn_timeout=30)
            assert result.error is None and result.final_text == 'CATALOG-TURN-COMPLETE', result
            outputs = [item.get('output', '') for request in fake.inference()
                       for item in request.body.get('input', []) if item.get('type') == 'function_call_output']
            assert any('COMMITTED' in str(output) for output in outputs), outputs
            assert git(workspace, 'show', 'HEAD:file.txt') == 'model-selected change'
        finally:
            session.close()
