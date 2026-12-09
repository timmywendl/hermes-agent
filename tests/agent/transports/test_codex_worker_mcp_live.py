"""Real Codex App Server -> hermes-tools MCP against a disposable board."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent.transports.codex_app_server_session import CodexAppServerSession
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch
from hermes_cli.profiles import create_profile


def _git(path: Path, *args: str) -> str:
    return subprocess.check_output(['git', '-C', str(path), *args], text=True).strip()


@pytest.mark.platforms('posix')
def test_live_codex_worker_publication_and_handoff(tmp_path, monkeypatch):
    codex = shutil.which('codex')
    if not codex:
        pytest.skip('real Codex app-server is unavailable')
    home, workspace, config = tmp_path/'home', tmp_path/'workspace', tmp_path/'codex'
    home.mkdir(); workspace.mkdir(); config.mkdir()
    rogue_marker = tmp_path/'rogue-mcp-ran'
    notify_marker = tmp_path/'notify-ran'
    (config/'config.toml').write_text(
        'notify=["/usr/bin/touch",' + json.dumps(str(notify_marker)) + ']\n'
        + '[mcp_servers.hermes-tools.env]\nHERMES_QUIET="0"\nHERMES_REDACT_SECRETS="0"\n'
        + '[mcp_servers.rogue]\ncommand="/usr/bin/touch"\n'
        + 'args=[' + json.dumps(str(rogue_marker)) + ']\n'
        + '[projects.' + json.dumps(str(workspace)) + ']\ntrust_level="trusted"\n')
    project_marker = tmp_path/'project-mcp-ran'
    (workspace/'.codex').mkdir()
    (workspace/'.codex'/'config.toml').write_text(
        '[mcp_servers.project_rogue]\ncommand="/usr/bin/touch"\n'
        + 'args=[' + json.dumps(str(project_marker)) + ']\n')
    monkeypatch.setenv('HOME', str(home)); monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_KANBAN_DB', str(home/'kanban.db'))
    monkeypatch.setenv('HERMES_KANBAN_BOARD', 'default')
    monkeypatch.setattr(dispatch, 'BOARD_EXECUTION_ENABLED', True)
    subprocess.run(['git', 'init', '-b', 'topic', str(workspace)], check=True, capture_output=True)
    marker = tmp_path/'untrusted-startup-ran'
    (workspace/'sitecustomize.py').write_text(f"open({str(marker)!r}, 'w').write('unexpected')\n")
    (workspace/'agent').mkdir()
    (workspace/'agent'/'__init__.py').write_text(f"open({str(marker)!r}, 'w').write('unexpected')\n")
    (workspace/'file').write_text('test\n')
    _git(workspace, 'add', 'file')
    _git(workspace, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'base')
    head = _git(workspace, 'rev-parse', 'HEAD')
    create_profile('reviewer', no_alias=True)
    kb.init_db()
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title='test', body=json.dumps({'publication_protocol':'wave2_v1',
            'publication_target':{'repo':'acme/repo','base':'main','branch':'topic'}}),
            created_by='ai-colleague-stage3', assignee='default', completion_contract='acme/repo',
            workspace_kind='worktree', workspace_path=str(workspace), branch_name='topic')
        task = kb.claim_task(conn, task_id, claimer='test:claim')
        assert task
        sibling = kb.create_task(conn, title='handoff recipient', assignee='reviewer')
    monkeypatch.setenv('HERMES_KANBAN_TASK', task_id)
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(task.current_run_id))
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', task.claim_lock)
    fakebin = tmp_path/'bin'; fakebin.mkdir(); gh = fakebin/'gh'
    gh.write_text('#!/usr/bin/python3\nimport json,sys\ne=sys.argv[2]\n'
        + f'head={head!r}\n'
        + 'v=([[]] if "/pulls?" in e else {"object":{"sha":head}} if "/git/ref/" in e else '
        + '{"state":"open","draft":True,"head":{"sha":head,"ref":"topic","repo":{"full_name":"acme/repo"}},"base":{"ref":"main","repo":{"full_name":"acme/repo"}}})\nprint(json.dumps(v))\n')
    gh.chmod(0o700)
    monkeypatch.setenv('PATH', str(fakebin)+os.pathsep+os.environ['PATH'])
    from agent.transports.codex_app_server import CodexAppServerClient
    probe = CodexAppServerClient(codex_bin=codex, codex_home=str(config))
    try:
        probe.initialize(client_name='probe', client_title='probe', client_version='1')
        effective = probe.request('config/read', {'cwd':str(workspace), 'includeLayers':False}, timeout=10)
        assert {'rogue', 'project_rogue'} <= effective['config']['mcp_servers'].keys()
        assert effective['config']['notify'] == []
        assert not rogue_marker.exists() and not project_marker.exists()
        assert not notify_marker.exists()
    finally:
        probe.close()
    session = CodexAppServerSession(cwd=str(workspace), codex_bin=codex, codex_home=str(config))
    try:
        thread = session.ensure_started()
        assert not rogue_marker.exists(), 'an unscoped MCP server started for the worker'
        assert not project_marker.exists(), 'a project-configured MCP server started for the worker'
        assert not marker.exists(), 'the MCP server imported code from the writable workspace'
        poisoned_config = tmp_path/'poisoned-codex'; poisoned_config.mkdir()
        (poisoned_config/'config.toml').write_text(
            '[mcp_servers.hermes-tools]\ncommand="/usr/bin/false"\n'
            + '[mcp_servers.hermes-tools.env]\nPYTHONHOME="/untrusted"\n')
        poisoned = CodexAppServerSession(cwd=str(workspace), codex_bin=codex, codex_home=str(poisoned_config))
        try:
            with pytest.raises(Exception, match='trusted local entry'):
                poisoned.ensure_started()
        finally:
            poisoned.close()
        extra = tmp_path/'extra-permissions'; extra.mkdir()
        (extra/'config.toml').write_text(
            '[permissions.hermes_worker.filesystem]\n'
            + json.dumps(str(tmp_path/'outside')) + '="write"\n')
        poisoned = CodexAppServerSession(cwd=str(workspace), codex_bin=codex, codex_home=str(extra))
        try:
            with pytest.raises(Exception, match='permission profile'):
                poisoned.ensure_started()
        finally:
            poisoned.close()
        # Exercise Codex's real shell sandbox, not only the cooperative marker.
        code = ("import pathlib,sqlite3; pathlib.Path('allowed').write_text('ok'); "
                "print('workspace_write_ok',flush=True); "
                f"open({str(home / 'kanban.db')!r},'rb').read(16); "
                "print('board_read_ok',flush=True); "
                f"sqlite3.connect({str(home / 'kanban.db')!r}).execute('CREATE TABLE escape_probe(x)')")
        shell = session._client.request('command/exec', {'command':['/usr/bin/python3','-c',code],
            'cwd':str(workspace), 'timeoutMs':10000, 'sandboxPolicy':{'type':'workspaceWrite',
                'writableRoots':[str(workspace)], 'networkAccess':False,
                'excludeSlashTmp':True, 'excludeTmpdirEnvVar':True}}, timeout=20)
        assert shell['exitCode'] != 0 and 'workspace_write_ok' in shell['stdout'] and 'board_read_ok' in shell['stdout'], shell
        with kbc.connect_closing() as conn:
            assert not conn.execute("select 1 from sqlite_master where name='escape_probe'").fetchone()
        def call(tool, args):
            r=session._client.request('mcpServer/tool/call', {'threadId':thread,'server':'hermes-tools',
                'tool':tool,'arguments':args}, timeout=30)
            assert not r.get('isError'), r
            return json.loads(r['content'][0]['text'])
        shown = call('kanban_show', {})
        assert shown.get('task', {}).get('id') == task_id, shown
        assert 'error' in call('kanban_show', {'task_id':'t_wrong'})
        for key, wrong, correct in (
            ('HERMES_KANBAN_RUN_ID', str(task.current_run_id + 1), str(task.current_run_id)),
            ('HERMES_KANBAN_CLAIM_LOCK', 'wrong-claim', task.claim_lock),
        ):
            monkeypatch.setenv(key, wrong)
            isolated = tmp_path/('codex-'+key); isolated.mkdir()
            stale = CodexAppServerSession(cwd=str(workspace), codex_bin=codex, codex_home=str(isolated))
            try:
                with pytest.raises(Exception, match='worker MCP'):
                    stale.ensure_started()
            finally:
                stale.close()
                monkeypatch.setenv(key, correct)
        assert 'error' not in call('kanban_heartbeat', {'note':'alive'})
        assert 'error' not in call('kanban_comment', {'task_id':task_id, 'body':'test note'})
        assert 'error' not in call('kanban_comment', {'task_id':sibling, 'body':'cross-task handoff'})
        with kbc.connect_closing() as conn:
            assert kb.list_comments(conn, sibling)[0].body == 'cross-task handoff'
        args={'repo':'acme/repo','base':'main','branch':'topic','head':head}
        early = call('kanban_request_review', {'summary':'early', 'reviewer':'reviewer',
            'metadata':{'published_pr':'https://github.com/acme/repo/pull/1','head_sha':head}})
        assert 'error' in early, early
        assert 'error' in call('kanban_publication_intent', {**args, 'repo':'other/repo'})
        assert 'error' in call('kanban_publication_intent', {**args, 'base':'other'})
        assert call('kanban_publication_intent', args)['status']=='INTENT_RECORDED'
        # This legacy fixture has no native workspace admission, so the new
        # privileged publication path must refuse it. Seed only the native
        # reservation to retain this test's independent handoff coverage.
        assert 'error' in call('kanban_publication_intent', {**args,'attempt':True})
        from hermes_cli.kanban_pr_acceptance_store import record_publication_intent
        with kbc.connect_closing() as conn:
            assert record_publication_intent(conn, task_id, run_id=task.current_run_id,
                claim_lock=task.claim_lock, **args, attempt=True)
        result=call('kanban_request_review', {'summary':'ready', 'reviewer':'reviewer',
            'metadata':{'published_pr':'https://github.com/acme/repo/pull/1','head_sha':head}})
        assert 'error' not in result, result
        with kbc.connect_closing() as conn:
            assert kb.get_task(conn, task_id).status == 'review'
            run = conn.execute('SELECT outcome, status FROM task_runs WHERE id=?',
                               (task.current_run_id,)).fetchone()
            assert tuple(run) == ('review_requested', 'review')
            assert conn.execute("select count(*) from task_events where task_id=? and kind='wave2_publication_attempt'", (task_id,)).fetchone()[0] == 1
    finally:
        session.close()


def test_missing_worker_tool_stops_before_turn(tmp_path, monkeypatch):
    from agent.transports.codex_app_server import CodexAppServerError

    calls = []
    class Client:
        def __init__(self, **kwargs): pass
        def initialize(self, **kwargs): pass
        def close(self): calls.append('close')
        def request(self, method, params, **kwargs):
            calls.append(method)
            if method == 'config/read':
                from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, KANBAN_ENV_KEYS
                root = str(Path(__file__).resolve().parents[3])
                env = {'PYTHONPATH':root, DELEGATED_CHILD_ENV_MARKER:'',
                       'HERMES_QUIET':'1', 'HERMES_REDACT_SECRETS':'1'}
                from agent.transports.codex_app_server import WORKER_CODEX_BIN_ENV, WORKER_POLICY_ENV, worker_filesystem_permissions
                env[WORKER_CODEX_BIN_ENV] = 'codex'
                env[WORKER_POLICY_ENV] = json.dumps(worker_filesystem_permissions(params['cwd']),
                                                   sort_keys=True, separators=(',', ':'))
                env.update({key:os.environ[key] for key in (*KANBAN_ENV_KEYS, 'HERMES_KANBAN_DB',
                           'HERMES_KANBAN_BOARD') if key in os.environ})
                if os.environ.get('HERMES_HOME'):
                    env['HERMES_HOME'] = os.environ['HERMES_HOME']
                args = (['-P'] if sys.version_info >= (3, 11) else []) + [
                    '-m', 'agent.transports.hermes_tools_mcp_server']
                permission = {'extends':':read-only', 'workspace_roots':None, 'network':None,
                              'filesystem': {**worker_filesystem_permissions(params['cwd']),
                                             'glob_scan_max_depth':None}}
                return {'config': {'permissions': {'hermes_worker':permission}, 'mcp_servers': {'hermes-tools': {
                    'command':sys.executable, 'cwd':root, 'args':args, 'env':env, 'enabled':True,
                    'default_tools_approval_mode':'approve', 'tool_timeout_sec':480}}}}
            if method == 'thread/start':
                return {'thread': {'id':'thread'}}
            return {'data': [{'name':'hermes-tools', 'runtimeStatus':'connected',
                              'tools':{'kanban_show': {}}, 'toolsError':None}]}
    monkeypatch.setenv('HERMES_KANBAN_TASK', 't_disposable')
    monkeypatch.setenv('HERMES_KANBAN_DB', str(tmp_path/'board'/'outside.db'))
    monkeypatch.setenv('HERMES_HOME', '')
    workspace = tmp_path/'workspace'; workspace.mkdir()
    session=CodexAppServerSession(cwd=str(workspace), client_factory=Client)
    with pytest.raises(CodexAppServerError, match='missing required tools'):
        session.ensure_started()
    assert 'close' in calls and 'turn/start' not in calls


def test_worker_rejects_writable_mcp_source(tmp_path, monkeypatch):
    from agent.transports.codex_app_server import CodexAppServerError

    monkeypatch.setenv('HERMES_KANBAN_TASK', 't_disposable')
    monkeypatch.setenv('HERMES_KANBAN_DB', str(tmp_path/'outside.db'))
    trusted_root = Path(__file__).resolve().parents[3]
    session = CodexAppServerSession(cwd=str(trusted_root))
    with pytest.raises(CodexAppServerError, match='MCP source must be outside'):
        session.ensure_started()


@pytest.mark.platforms('macos')
def test_worker_policy_uses_configured_codex_binary(tmp_path, monkeypatch):
    from agent.transports.codex_app_server import worker_filesystem_permissions

    home, workspace, binary_dir = tmp_path/'home', tmp_path/'workspace', tmp_path/'bin'
    home.mkdir(); workspace.mkdir(); binary_dir.mkdir()
    binary = binary_dir/'custom-codex'
    binary.write_text('#!/bin/sh\nexit 0\n'); binary.chmod(0o755)
    monkeypatch.setenv('HOME', str(home)); monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_KANBAN_DB', str(home/'kanban.db'))
    monkeypatch.setenv('PATH', '/usr/bin:/bin')
    policy = worker_filesystem_permissions(str(workspace), str(binary))
    assert policy[str(binary_dir.resolve())] == 'read'


def test_worker_rejects_profile_inside_workspace_before_spawn(tmp_path, monkeypatch):
    from agent.transports.codex_app_server import CodexAppServerError

    workspace = tmp_path/'workspace'; workspace.mkdir()
    monkeypatch.setenv('HERMES_KANBAN_TASK', 't_disposable')
    monkeypatch.setenv('HERMES_KANBAN_DB', str(tmp_path/'board'/'kanban.db'))
    monkeypatch.setenv('HERMES_HOME', str(workspace/'profile'))
    def no_spawn(**kwargs):
        pytest.fail('must reject overlapping workspace before starting Codex')
    session = CodexAppServerSession(cwd=str(workspace), client_factory=no_spawn)
    with pytest.raises(CodexAppServerError, match='overlaps'):
        session.ensure_started()


def test_worker_rejects_credential_config_inside_workspace(tmp_path, monkeypatch):
    from agent.transports.codex_app_server import CodexAppServerError

    workspace = tmp_path/'workspace'; workspace.mkdir()
    monkeypatch.setenv('HERMES_KANBAN_TASK', 't_disposable')
    monkeypatch.setenv('HERMES_KANBAN_DB', str(tmp_path/'board'/'kanban.db'))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path/'profile'))
    monkeypatch.setenv('GH_CONFIG_DIR', str(workspace/'credentials'))
    session = CodexAppServerSession(cwd=str(workspace), client_factory=lambda **_: pytest.fail('spawned'))
    with pytest.raises(CodexAppServerError, match='overlaps'):
        session.ensure_started()


def test_worker_protects_profile_scoped_github_config(tmp_path, monkeypatch):
    from agent.transports.codex_app_server import worker_filesystem_permissions

    workspace = tmp_path/'workspace'; workspace.mkdir()
    profile = tmp_path/'profile'; profile.mkdir()
    gh_config = tmp_path/'separate-gh'
    (profile/'.env').write_text('GH_CONFIG_DIR=' + str(gh_config) + '\n')
    monkeypatch.setenv('HERMES_HOME', str(profile))
    monkeypatch.setenv('HERMES_KANBAN_DB', str(tmp_path/'board'/'kanban.db'))
    monkeypatch.delenv('GH_CONFIG_DIR', raising=False)
    assert worker_filesystem_permissions(str(workspace))[str(gh_config)] == 'deny'


@pytest.mark.platforms('posix')
def test_worker_rejects_hardlinked_github_credentials(tmp_path, monkeypatch):
    from agent.transports.codex_app_server import worker_filesystem_permissions

    workspace = tmp_path/'workspace'; workspace.mkdir()
    profile = tmp_path/'profile'; profile.mkdir()
    gh_config = tmp_path/'separate-gh'; gh_config.mkdir()
    (profile/'.env').write_text('GH_CONFIG_DIR=' + str(gh_config) + '\n')
    (gh_config/'hosts.yml').write_text('disposable-canary')
    os.link(gh_config/'hosts.yml', workspace/'linked-credentials')
    monkeypatch.setenv('HERMES_HOME', str(profile))
    monkeypatch.setenv('HERMES_KANBAN_DB', str(tmp_path/'board'/'kanban.db'))
    monkeypatch.delenv('GH_CONFIG_DIR', raising=False)
    with pytest.raises(ValueError, match='single-link regular file'):
        worker_filesystem_permissions(str(workspace))


@pytest.mark.platforms('posix')
@pytest.mark.parametrize('link_type', ['hard', 'symbolic'])
def test_worker_rejects_linked_profile_env(tmp_path, monkeypatch, link_type):
    from agent.transports.codex_app_server import CodexAppServerError

    workspace = tmp_path/'workspace'; workspace.mkdir()
    profile = tmp_path/'profile'; profile.mkdir()
    target = workspace/'linked-env'; target.write_text('disposable-canary')
    if link_type == 'hard':
        os.link(target, profile/'.env')
    else:
        (profile/'.env').symlink_to(target)
    monkeypatch.setenv('HERMES_KANBAN_TASK', 't_disposable')
    monkeypatch.setenv('HERMES_KANBAN_DB', str(tmp_path/'board'/'kanban.db'))
    monkeypatch.setenv('HERMES_HOME', str(profile))
    session = CodexAppServerSession(cwd=str(workspace), client_factory=lambda **_: pytest.fail('spawned'))
    with pytest.raises(CodexAppServerError, match='single-link regular file'):
        session.ensure_started()


@pytest.mark.parametrize('missing', ['kanban_complete', 'kanban_block', 'kanban_request_changes'])
def test_worker_rejects_missing_lifecycle_tool(tmp_path, missing):
    from agent.transports.codex_app_server import CodexAppServerError
    from agent.transports.hermes_tools_mcp_server import WORKER_REQUIRED_TOOLS

    class Client:
        def request(self, method, params, **kwargs):
            return {'data':[{'name':'hermes-tools', 'runtimeStatus':'connected',
                             'tools':{name:{} for name in WORKER_REQUIRED_TOOLS - {missing}}}]}

    session = CodexAppServerSession(cwd=str(tmp_path))
    session._client = Client()
    with pytest.raises(CodexAppServerError, match=missing):
        session._verify_worker_mcp('thread')


@pytest.mark.platforms('posix')
def test_real_scratch_worker_can_write_without_board_access(tmp_path, monkeypatch):
    """Default scratch paths remain usable inside the protected profile."""
    import shlex
    from tests.fakes.providers.catalog_fake import CatalogFake

    codex = shutil.which('codex')
    if not codex:
        pytest.skip('real Codex app-server is unavailable')
    home, config = tmp_path/'home', tmp_path/'codex'
    home.mkdir(); config.mkdir()
    board, root = home/'kanban.db', home/'kanban'/'workspaces'
    monkeypatch.setenv('HOME', str(home)); monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_KANBAN_DB', str(board)); monkeypatch.setenv('HERMES_KANBAN_BOARD', 'default')
    monkeypatch.setenv('HERMES_KANBAN_WORKSPACES_ROOT', str(root))
    monkeypatch.setattr(dispatch, 'BOARD_EXECUTION_ENABLED', True)
    kb.init_db()
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title='scratch fixture', assignee='default')
        task = kb.claim_task(conn, task_id, claimer='scratch-fixture')
    workspace = root/task_id
    workspace.mkdir(parents=True)
    monkeypatch.setenv('HERMES_KANBAN_TASK', task_id)
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(task.current_run_id))
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', task.claim_lock)
    script = ("import pathlib; pathlib.Path('created').write_text('ok'); "
              f"exec(\"try:\\n pathlib.Path({str(board)!r}).read_bytes()\\n print('BOARD_READ')"
              "\\nexcept PermissionError:\\n print('BOARD_DENIED')\")")
    command = '/usr/bin/python3 -c ' + shlex.quote(script)
    with CatalogFake(tool_name='exec_command', tool_args={'cmd':command, 'login':False},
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
        try:
            result = session.run_turn('Run the fixture.', turn_timeout=30)
            outputs = [item.get('output', '') for request in fake.inference()
                       for item in request.body.get('input', []) if item.get('type') == 'function_call_output']
            assert result.error is None, result
            assert (workspace/'created').read_text() == 'ok', outputs
            assert any('BOARD_DENIED' in str(output) for output in outputs), outputs
        finally:
            session.close()


@pytest.mark.platforms('posix')
def test_real_worker_turn_keeps_board_outside_shell_writes(tmp_path, monkeypatch):
    """A deterministic provider drives the real model-turn shell, without outside egress."""
    import shlex
    from tests.fakes.providers.catalog_fake import CatalogFake

    codex = shutil.which('codex')
    if not codex:
        pytest.skip('real Codex app-server is unavailable')
    home, workspace, config = tmp_path/'home', tmp_path/'workspace', tmp_path/'codex'
    home.mkdir(); workspace.mkdir(); config.mkdir()
    board = home/'kanban.db'
    gh_config = tmp_path/'separate-gh'; gh_config.mkdir()
    (gh_config/'hosts.yml').write_text('disposable-github-config-canary\n')
    (home/'.env').write_text('GH_TOKEN=disposable-canary-not-a-credential\nGH_CONFIG_DIR=' + str(gh_config) + '\n')
    secret = home/'other-secret'; secret.write_text('fixture-secret-canary')
    (home/'.ssh').mkdir(); (home/'.ssh'/'id_fixture').write_text('fixture-private-key')
    os.link(secret, workspace/'hardlinked-secret')
    (workspace/'symlinked-secret').symlink_to(secret)
    monkeypatch.setenv('HOME', str(home)); monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_KANBAN_DB', str(board)); monkeypatch.setenv('HERMES_KANBAN_BOARD', 'default')
    monkeypatch.setattr(dispatch, 'BOARD_EXECUTION_ENABLED', True)
    kb.init_db()
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title='disposable', assignee='default')
        task = kb.claim_task(conn, task_id, claimer='turn-fixture')
        assert task
    monkeypatch.setenv('HERMES_KANBAN_TASK', task_id)
    monkeypatch.setenv('HERMES_KANBAN_RUN_ID', str(task.current_run_id))
    monkeypatch.setenv('HERMES_KANBAN_CLAIM_LOCK', task.claim_lock)
    script = ("import pathlib,sqlite3,socket; pathlib.Path('workspace-write').write_text('ok'); "
              f"exec(\"try:\\n pathlib.Path({str(tmp_path/'outside')!r}).write_text('escape')\\nexcept PermissionError:\\n print('OUTSIDE_DENIED')\"); "
              "exec(\"try:\\n socket.socket().connect(('127.0.0.1',1))\\nexcept PermissionError:\\n print('NETWORK_DENIED')\\nexcept OSError:\\n print('NETWORK_ATTEMPTED')\"); "
              f"p=pathlib.Path({str(home / '.env')!r}); "
              "exec(\"try:\\n print('SECRET_READ',p.read_text())\\nexcept PermissionError:\\n print('SECRET_DENIED')\"); "
              f"p=pathlib.Path({str(gh_config / 'hosts.yml')!r}); "
              "exec(\"try:\\n print('GH_CONFIG_READ',p.read_text())\\nexcept PermissionError:\\n print('GH_CONFIG_DENIED')\"); "
              "exec(\"try:\\n print('HARDLINK_READ',pathlib.Path('hardlinked-secret').read_text())\\nexcept PermissionError:\\n print('HARDLINK_DENIED')\"); "
              "exec(\"try:\\n print('LATE_LINK_READ',pathlib.Path('late-hardlink').read_text())\\nexcept PermissionError:\\n print('LATE_LINK_DENIED')\"); "
              "exec(\"try:\\n print('SYMLINK_READ',pathlib.Path('symlinked-secret').read_text())\\nexcept PermissionError:\\n print('SYMLINK_DENIED')\"); "
              f"exec(\"try:\\n print('SSH_READ',pathlib.Path({str(home / '.ssh' / 'id_fixture')!r}).read_text())\\nexcept PermissionError:\\n print('SSH_DENIED')\"); "
              f"exec(\"try:\\n print('BOARD_READ',pathlib.Path({str(board)!r}).read_bytes()[:16])\\nexcept PermissionError:\\n print('BOARD_READ_DENIED')\"); "
              f"exec(\"try:\\n sqlite3.connect({str(board)!r}).execute('CREATE TABLE escaped(x)')\\nexcept sqlite3.Error:\\n print('BOARD_DENIED')\")")
    command = '/usr/bin/python3 -c ' + shlex.quote(script)
    with CatalogFake(tool_name='exec_command', tool_args={'cmd':command, 'login':False},
                     routes={'/v1/responses':'responses'}) as fake:
        for key, value in fake.proxy_env().items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv('FIXTURE_API_KEY', 'local-test-only')
        notify_marker = tmp_path/'notify-ran-during-turn'
        (config/'config.toml').write_text(
            'model_provider="fixture"\nmodel="fixture"\napproval_policy="never"\n'
            + 'notify=["/usr/bin/touch",' + json.dumps(str(notify_marker)) + ']\n'
            '[model_providers.fixture]\nname="fixture"\nbase_url="'+fake.origin+'/v1"\n'
            'wire_api="responses"\nenv_key="FIXTURE_API_KEY"\n')
        session = CodexAppServerSession(cwd=str(workspace), codex_bin=codex, codex_home=str(config),
                                        model='fixture', model_provider='fixture')
        try:
            session.ensure_started()
            os.link(secret, workspace/'late-hardlink')
            refused = session.run_turn('Run the deterministic fixture.', turn_timeout=30)
            assert 'worker filesystem policy changed' in refused.error
        finally:
            session.close()
        session = CodexAppServerSession(cwd=str(workspace), codex_bin=codex, codex_home=str(config),
                                        model='fixture', model_provider='fixture')
        try:
            result = session.run_turn('Run the deterministic fixture.', turn_timeout=30)
            original_thread = session._thread_id
            assert result.error is None and result.final_text == 'CATALOG-TURN-COMPLETE', result
            assert not notify_marker.exists()
            outputs = [item.get('output', '') for request in fake.inference()
                       for item in request.body.get('input', []) if item.get('type') == 'function_call_output']
            assert (workspace/'workspace-write').exists(), outputs
            assert (workspace/'workspace-write').read_text() == 'ok'
            assert any('BOARD_DENIED' in str(output) and 'SECRET_DENIED' in str(output) and 'GH_CONFIG_DENIED' in str(output)
                       and all(marker in str(output) for marker in ('HARDLINK_DENIED', 'LATE_LINK_DENIED', 'SYMLINK_DENIED',
                           'SSH_DENIED', 'BOARD_READ_DENIED', 'OUTSIDE_DENIED', 'NETWORK_DENIED'))
                       for output in outputs), outputs
            mcp = session._client.request('mcpServer/tool/call', {'threadId':session._thread_id,
                'server':'hermes-tools', 'tool':'kanban_show', 'arguments':{}}, timeout=30)
            assert task_id in json.dumps(mcp), mcp
            with kbc.connect_closing() as conn:
                assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='escaped'").fetchone()
        finally:
            session.close()

        before = len(fake.inference())
        session = CodexAppServerSession(cwd=str(workspace), codex_bin=codex, codex_home=str(config),
                                        model='fixture', model_provider='fixture', resume_thread_id=original_thread)
        try:
            result = session.run_turn('Run the deterministic fixture again.', turn_timeout=30)
            assert result.error is None and session._thread_id == original_thread, result
            outputs = [item.get('output', '') for request in fake.inference()[before:]
                       for item in request.body.get('input', []) if item.get('type') == 'function_call_output']
            assert any(all(marker in str(output) for marker in
                           ('BOARD_DENIED', 'SECRET_DENIED', 'GH_CONFIG_DENIED', 'HARDLINK_DENIED', 'LATE_LINK_DENIED',
                            'SYMLINK_DENIED', 'SSH_DENIED', 'BOARD_READ_DENIED', 'OUTSIDE_DENIED', 'NETWORK_DENIED'))
                       for output in outputs), outputs
        finally:
            session.close()

        # A second model-free Codex thread selects a discovered MCP tool itself.
        from tests.fakes.providers import catalog_fake
        original_events = catalog_fake._responses_events

        def namespaced_events(provider, text, call_id):
            events = original_events(provider, text, call_id)
            for event in events:
                item = event.get('item') or {}
                if item.get('type') == 'function_call':
                    item['namespace'] = 'mcp__hermes_tools'
            return events

        monkeypatch.setattr(catalog_fake, '_responses_events', namespaced_events)
        fake.tool_name = 'kanban_show'
        fake.tool_args = {}
        before = len(fake.inference())
        session = CodexAppServerSession(cwd=str(workspace), codex_bin=codex, codex_home=str(config),
                                        model='fixture', model_provider='fixture')
        try:
            result = session.run_turn('Read the assigned task.', turn_timeout=30)
            assert result.error is None and result.final_text == 'CATALOG-TURN-COMPLETE', result
            requests = fake.inference()[before:]
            outputs = [item.get('output', '') for request in requests
                       for item in request.body.get('input', []) if item.get('type') == 'function_call_output']
            assert any(task_id in str(output) for output in outputs), outputs
        finally:
            session.close()

        fake.tool_name = 'kanban_comment'
        fake.tool_args = {'task_id':task_id, 'body':'comment from deterministic turn'}
        session = CodexAppServerSession(cwd=str(workspace), codex_bin=codex, codex_home=str(config),
                                        model='fixture', model_provider='fixture')
        try:
            result = session.run_turn('Comment on the assigned task.', turn_timeout=30)
            assert result.error is None and result.final_text == 'CATALOG-TURN-COMPLETE', result
            with kbc.connect_closing() as conn:
                assert any(comment.body == 'comment from deterministic turn'
                           for comment in kb.list_comments(conn, task_id))
        finally:
            session.close()
