"""SIMULATED external CLI boundaries for the Wave 2 real-process fixture."""
import asyncio
import json
import os
from pathlib import Path
import signal
import time
import uuid

import psutil


def install_simulated_clis(home):
    folder = home / 'bin'
    folder.mkdir()
    (home / 'claude-config').mkdir()
    os.environ['PATH'] = str(folder) + ':/usr/bin:/bin:/usr/sbin:/sbin'
    gh = folder / 'gh'
    gh.write_text('''#!/usr/bin/python3
import json, pathlib, sys
root = pathlib.Path(__file__).resolve().parent.parent
state = json.loads((root/'simulated-gh.json').read_text())
head, base = state['head'], state['base']
repo = 'DesignLibro/petlibro-cloud-test-platform'
branch = 'codex/feeding-plan-absence-bool-id'
assert len(sys.argv) >= 3 and sys.argv[1] == 'api'
endpoint = sys.argv[2]
with (root/'simulated-gh-calls.log').open('a') as log: log.write('SIMULATED ' + endpoint + '\\n')
if endpoint == 'graphql':
    value = {'data': {'repository': {'pullRequest': {'headRefOid': head, 'baseRefName': 'main',
        'state': 'OPEN', 'baseRef': {'branchProtectionRule': {'requiredStatusChecks': [
        {'context': 'foundation', 'app': {'databaseId': 7}}]}}}}}}
elif '/rules/branches/' in endpoint or '/statuses?' in endpoint:
    value = [[]]
elif '/check-runs?' in endpoint:
    value = [{'total_count': 1, 'check_runs': [{'id': 4, 'name': 'foundation', 'head_sha': head,
        'app': {'id': 7}, 'status': 'completed', 'conclusion': 'success'}]}]
elif endpoint == 'repos/' + repo + '/pulls/1':
    value = {'state': 'open', 'draft': True,
        'head': {'sha': head, 'ref': branch, 'repo': {'full_name': repo}},
        'base': {'sha': base, 'ref': 'main', 'repo': {'full_name': repo}}}
else:
    raise SystemExit('SIMULATED gh rejected unexpected endpoint: ' + endpoint)
print(json.dumps(value))
''')
    gh.chmod(0o700)
    header = """import sys
from pathlib import Path
from types import SimpleNamespace
if not __debug__:
    raise SystemExit(1)
sys.path.insert(0, 'src')
from cloud_test.domains.feeding_plan_resources import confirm_feeding_plan_absent
assert Path(confirm_feeding_plan_absent.__code__.co_filename).resolve() == Path('src/cloud_test/domains/feeding_plan_resources.py').resolve()
"""
    cases = [(200, {'code': 0, 'data': [{'id': True}]}, False),
             (200, {'code': 0, 'data': [{'id': False}]}, False),
             (200, {'code': 0, 'data': [{'id': 8}]}, True),
             (200, {'code': 0, 'data': [{'id': 7}]}, False),
             (200, {'code': 0, 'data': []}, True), (500, {'code': 0, 'data': []}, False),
             (200, {'code': 1, 'data': []}, False), (200, {'code': False, 'data': []}, False),
             (200, {'code': 0, 'data': {}}, False), (200, {'code': 0, 'data': [{'id': 'bad'}]}, False),
             (200, {'code': 0, 'data': [{}]}, False)]
    for status, body, result in cases:
        header += ('assert confirm_feeding_plan_absent(SimpleNamespace(status_code='
                   f'{status!r}, json=lambda: {body!r}), 7) is {result!r}\n')
    command = "python3 - <<'HERMES_REVIEW'\n" + header + 'HERMES_REVIEW'
    claude = folder / 'fake-claude'
    claude.write_text('''#!/usr/bin/python3
import json, os, pathlib, subprocess, sys, time
root = pathlib.Path(__file__).resolve().parent.parent
if '--version' in sys.argv:
    print('2.1.323 (Claude Code)'); sys.exit(0)
assert '--output-format' in sys.argv and 'stream-json' in sys.argv
assert os.environ['CLAUDE_CONFIG_DIR'] == str(root/'claude-config')
sys.stdin.read()
(root/'simulated-claude-pid').write_text(str(os.getpid()))
deadline = time.monotonic() + 40
while not (root/'release-review').exists():
    if time.monotonic() > deadline: raise SystemExit('fixture timeout')
    time.sleep(.05)
command = COMMAND
run = subprocess.run(command, shell=True, capture_output=True, text=True,
                     env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'), check=False)
(root/'simulated-check.json').write_text(json.dumps({'exit_code': run.returncode,
    'stdout': run.stdout, 'stderr': run.stderr, 'assertions': 11, 'simulated': True}))
assert run.returncode == 0, run.stderr
use = {'type':'tool_use', 'name':'Bash', 'id':'fixture-check', 'input':{'command':command}}
print(json.dumps({'type':'assistant', 'message':{'content':[use]}}))
result = {'type':'tool_result', 'tool_use_id':'fixture-check', 'is_error':False, 'content':run.stdout}
print(json.dumps({'type':'user', 'message':{'content':[result]}, 'tool_use_result':
                  {'stdout':run.stdout, 'stderr':run.stderr, 'interrupted':False}}))
print(json.dumps({'type':'result','subtype':'success','is_error':False,
                  'structured_output':{'verdict':'approved','reason':'SIMULATED offline review'}}))
'''.replace('COMMAND', repr(command)))
    claude.chmod(0o700)


def run_reviewer(home, reviewer, task, ref, old_owner_pid, old_owner_birth):
    from gateway.status import get_process_start_time
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch
    from hermes_cli.gateway_runtime import discover_gateway_endpoint, ensure_no_cron_gateway
    from hermes_cli.kanban_owner_recovery import read_owner_finish
    from hermes_cli.kanban_pr_acceptance_store import wave2_review_claim
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override

    assert get_process_start_time(old_owner_pid) != old_owner_birth
    owner_pid = owner_birth = worker_pid = worker_birth = managed_pid = managed_birth = cli_pid = cli_birth = None
    try:
        launch = uuid.uuid4().hex
        owner = ensure_no_cron_gateway(reviewer, launch, timeout=45)
        assert owner.state == 'ready', repr(owner)
        assert Path(owner.endpoint.profile_id).resolve() == reviewer.resolve()
        assert {'no-cron-v1', 'session-authority-v1'} <= owner.endpoint.capabilities
        info = json.loads((reviewer/'gateway.pid').read_text())
        owner_pid, owner_birth = info['pid'], info['start_time']
        print('REVIEW_OWNER', json.dumps({'pid': owner_pid, 'birth': owner_birth, 'launch': launch,
            'instance': owner.endpoint.instance_id, 'epoch': owner.endpoint.authority_epoch,
            'profile': owner.endpoint.profile_id, 'sha': owner.endpoint.code_sha}), flush=True)
        with kbc.connect_closing() as conn:
            result = dispatch.dispatch_once(conn, target_task_id=task, execution_grant=ref,
                                            failure_limit=1, reconcile_orphans=False, max_spawn=1)
            assert len(result.spawned) == 1, repr(result)
            row = conn.execute('select id,profile,claim_lock,worker_pid,worker_started_at from task_runs '
                               'where task_id=? order by id desc', (task,)).fetchone()
            run_id, profile, lock, worker_pid, worker_birth = tuple(row)
            assert profile == 'fixture-reviewer'
            deadline = time.monotonic() + 60
            while not (home/'simulated-claude-pid').exists():
                if time.monotonic() >= deadline:
                    raise AssertionError(('simulated CLI was not launched', kb.get_task(conn, task)))
                time.sleep(.1)
            cli_pid = int((home/'simulated-claude-pid').read_text())
            cli_birth = psutil.Process(cli_pid).create_time()
            state = wave2_review_claim(conn, task, run_id, lock)
            assert state is not None, 'native Wave 2 claim and Owner binding missing'
            events = conn.execute('select kind,payload from task_events where task_id=? and run_id=? order by id',
                                  (task, run_id)).fetchall()
            bound = next(json.loads(x['payload']) for x in events if x['kind'] == 'owner_admission_bound')
            marker = next(json.loads(x['payload']) for x in events if x['kind'] == 'owner_admitted')
            managed = next(json.loads(x['payload']) for x in events if x['kind'] == 'worker_bound')
            managed_pid, managed_birth = managed['pid'], managed['started_at']
            assert marker['pid'] == owner_pid and marker['instance_id'] == owner.endpoint.instance_id
            print('REVIEW_RUNNING', json.dumps({'run': run_id, 'profile': profile, 'worker_pid': worker_pid,
                'worker_birth': worker_birth, 'managed_pid': managed_pid, 'managed_birth': managed_birth,
                'cli_pid': cli_pid, 'cli_birth': cli_birth, 'marker': marker, 'binding': bound}), flush=True)
            (home/'release-review').write_text('release')
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                row = conn.execute('select status,outcome from task_runs where id=?', (run_id,)).fetchone()
                if row['status'] != 'running': break
                time.sleep(.1)
            print('REVIEW_RESULT', json.dumps(dict(row)), flush=True)
            assert row['outcome'] == 'completed' and kb.get_task(conn, task).status == 'done'
            check = json.loads((home/'simulated-check.json').read_text())
            assert check['exit_code'] == 0 and check['assertions'] == 11
            token = set_hermes_home_override(str(reviewer))
            try:
                deadline = time.monotonic() + 12
                while True:
                    recovery = asyncio.run(read_owner_finish(conn, task, run_id, profile_home=reviewer))
                    if recovery['receipt'] == recovery['ack'] == 'RECORDED': break
                    if time.monotonic() >= deadline: raise AssertionError(('recovery', recovery))
                    time.sleep(.1)
            finally:
                reset_hermes_home_override(token)
            print('REVIEW_RECOVERY', json.dumps(recovery), flush=True)
            rows = [(x['kind'], x['payload']) for x in conn.execute(
                'select kind,payload from task_events where task_id=? and run_id=? order by id', (task, run_id))]
            print('REVIEW_EVENTS', json.dumps(rows), flush=True)
            assert any(k == 'task_execution_grant_terminal' and json.loads(v)['outcome'] == 'completed' for k,v in rows)
            assert kb.get_task(conn, task).claim_lock is None
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and get_process_start_time(owner_pid) == owner_birth:
            try: os.waitpid(owner_pid, os.WNOHANG)
            except ChildProcessError: pass
            time.sleep(.1)
        assert get_process_start_time(owner_pid) != owner_birth
        for pid, birth in ((worker_pid, worker_birth), (managed_pid, managed_birth)):
            assert not dispatch._worker_alive(pid, birth), (pid, birth)
        assert not psutil.pid_exists(cli_pid) or psutil.Process(cli_pid).create_time() != cli_birth
        assert discover_gateway_endpoint(reviewer).state == 'absent'
        with kbc.connect_closing() as conn:
            token = set_hermes_home_override(str(reviewer))
            try:
                absent = asyncio.run(read_owner_finish(conn, task, run_id, profile_home=reviewer))
            finally:
                reset_hermes_home_override(token)
        assert absent['board_terminal'] == 'RECORDED' and absent['receipt'] == absent['ack'] == 'UNKNOWN'
        assert discover_gateway_endpoint(reviewer).state == 'absent'
        print('REVIEW_AFTER_EXIT', json.dumps(absent), flush=True)
        print('REVIEW_EXIT', json.dumps({'owner_pid': owner_pid, 'owner_birth': owner_birth,
            'worker_pid': worker_pid, 'worker_birth': worker_birth, 'managed_pid': managed_pid,
            'managed_birth': managed_birth, 'simulated_cli_pid': cli_pid, 'simulated_cli_birth': cli_birth}), flush=True)
        print('PASS WAVE2 REVIEW AND RECOVERY', flush=True)
    finally:
        (home/'release-review').touch()
        for pid, birth in ((worker_pid, worker_birth), (managed_pid, managed_birth)):
            if pid and birth and dispatch._worker_alive(pid, birth): os.kill(pid, signal.SIGTERM)
        if owner_pid and get_process_start_time(owner_pid) == owner_birth: os.kill(owner_pid, signal.SIGTERM)
