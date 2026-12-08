"""Run one real No-Cron Owner and one native Grant-backed Worker against loopback."""
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch
from hermes_cli import kanban_execution_grant as grants
from hermes_cli.gateway_runtime import discover_gateway_endpoint, ensure_no_cron_gateway
from gateway.status import get_process_start_time

class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = data.get('messages', [])
        self.server.observed.append({'tools': [t.get('function', {}).get('name') for t in data.get('tools', [])],
                                     'roles': [m.get('role') for m in messages]})
        if messages and data.get('tools') and not self.server.started.is_set():
            self.server.started.set()
            if not self.server.release.wait(60):
                raise RuntimeError('fixture release timed out')
        has_result = any(m.get('role') == 'tool' for m in messages)
        message = {'role': 'assistant', 'content': 'fixture done'}
        finish = 'stop'
        if messages and data.get('tools') and not has_result:
            message = {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': 'finish-1', 'type': 'function', 'function': {'name': 'kanban_request_review',
                 'arguments': json.dumps({'summary': 'local deterministic completion', 'reviewer': 'fixture-reviewer'})}}]}
            finish = 'tool_calls'
        elif messages and not data.get('tools'):
            message['content'] = json.dumps({'verdict': 'done', 'reason': 'fixture complete'})
        result = {'id': 'local-fixture', 'choices': [{'index': 0, 'message': message, 'finish_reason': finish}],
                  'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}
        if data.get('stream'):
            result['choices'][0]['delta'] = result['choices'][0].pop('message')
            raw = ('data: '+json.dumps(result)+'\n\ndata: [DONE]\n\n').encode()
            content_type = 'text/event-stream'
        else:
            raw = json.dumps(result).encode(); content_type = 'application/json'
        self.send_response(200); self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(raw))); self.end_headers(); self.wfile.write(raw)


def git(path, *args):
    return subprocess.check_output(['git', '-C', str(path), '-c', 'user.name=Fixture',
        '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false', *args], text=True).strip()


def main():
    home = Path(os.environ['HERMES_HOME']).resolve(); home.mkdir(parents=True, exist_ok=True)
    os.environ['HERMES_KANBAN_HOME'] = str(home)
    # Git must not lazy-fetch from the checkout's promisor remote during this offline fixture.
    os.environ['GIT_ALLOW_PROTOCOL'] = 'file'
    os.environ['GIT_NO_LAZY_FETCH'] = '1'
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    peer.started, peer.release = threading.Event(), threading.Event()
    peer.observed = []
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    os.environ.update(OPENAI_API_KEY='local-fixture', OPENAI_BASE_URL=url)
    config = {'model': {'provider': 'custom', 'default': 'loop-model', 'base_url': url},
              'gateway': {'unmanaged_idle_exit_seconds': 4},
              'auxiliary': {'title_generation': {'enabled': False}},
              'platform_toolsets': {'cli': ['terminal', 'file']},
              'terminal': {'backend': 'local'}, 'kanban': {'dispatch_in_gateway': False}}
    (home/'config.yaml').write_text(json.dumps(config))
    from hermes_cli.profiles import create_profile
    reviewer = create_profile('fixture-reviewer', no_alias=True)
    (reviewer/'config.yaml').write_text(json.dumps({'gateway': {'standalone': True}}))
    source = home/'source'; source.mkdir()
    subprocess.run(['git', 'init', '-b', 'main', str(source)], check=True, capture_output=True)
    (source/'README.md').write_text('fixture\n'); git(source, 'add', 'README.md'); git(source, 'commit', '-m', 'fixture')
    git(source, 'remote', 'add', 'origin', 'https://github.com/fixture/project.git')
    admission = {'version': 1, 'repo': 'fixture/project', 'source_root': str(source),
                 'common_dir': str(source/'.git'), 'remote_url': 'https://github.com/fixture/project.git',
                 'base_commit': git(source, 'rev-parse', 'HEAD'), 'branch_name': 'codex/fixture',
                 'workspace_root': str(home), 'workspace_path': str(home/'worktrees'/'fixture')}
    kb.init_db(); assert dispatch.BOARD_EXECUTION_ENABLED is False
    with kbc.connect_closing() as conn:
        dispatch.BOARD_EXECUTION_ENABLED = True
        try:
            root = kb.create_task(conn, title='root', initial_status='blocked', project_id='', workspace_kind='scratch')
            body = json.dumps({'root_id': root, 'work_key': 'fixture/v1', 'task_spec_digest': 'a'*64,
                               'task_spec': {'instructions': 'Complete the fixture.', 'acceptance_criteria': 'Complete.'}})
            task = kb.create_task(conn, title='Complete local fixture', body=body, initial_status='blocked',
                creator_task_id=root, workspace_kind='worktree', workspace_path=admission['workspace_path'],
                workspace_admission=admission, branch_name=admission['branch_name'], project_id='',
                completion_contract='local-only', max_retries=1, max_runtime_seconds=120)
        finally:
            dispatch.BOARD_EXECUTION_ENABLED = False
        phases = [{'index': 0, 'name': 'developer', 'lane': 'blocked', 'assignee': 'default',
                   'provider': 'custom', 'model': 'loop-model', 'reasoning_effort': None, 'max_runtime_seconds': 120},
                  {'index': 1, 'name': 'reviewer', 'lane': 'review', 'assignee': 'fixture-reviewer',
                   'provider': 'custom', 'model': 'loop-model', 'reasoning_effort': None, 'max_runtime_seconds': 120}]
        now = int(time.time()); grant = grants.build_task_execution_grant(conn, task_id=task, grant_id='no-cron-fixture-'+uuid.uuid4().hex,
            issued_at=now, expires_at=now+600, phases=phases, allowed_source_paths=['README.md'])
        ref = grants.issue_task_execution_grant(conn, grant, now=now)
    launch = uuid.uuid4().hex; owner_pid = owner_birth = worker_pid = worker_birth = None
    managed_pid = managed_birth = None
    try:
        result = ensure_no_cron_gateway(home, launch, timeout=45)
        assert result.state == 'ready', repr(result)
        assert {'no-cron-v1', 'session-authority-v1'} <= result.endpoint.capabilities
        record=json.loads((home/'gateway.pid').read_text());owner_pid,owner_birth=record['pid'],record['start_time']
        from hermes_cli.gateway_client import GatewayClientError, _session_ticket, connect_gateway
        async def reject_ordinary_clients():
            for endpoint in (result.endpoint, None):
                try:
                    async with connect_gateway(endpoint=endpoint):
                        raise AssertionError('ordinary client attached to No-Cron owner')
                except GatewayClientError:
                    pass
        with kbc.connect_closing() as conn:
            before = list(conn.iterdump())
        asyncio.run(reject_ordinary_clients())
        try:
            _session_ticket(home, result.endpoint, purpose='kanban-worker')
            raise AssertionError('missing Grant was accepted')
        except (ValueError, PermissionError):
            pass
        for bad in (replace(result.endpoint, instance_id='wrong'),
                    replace(result.endpoint, launch_id='a'*32),
                    replace(result.endpoint, code_sha='b'*40),
                    replace(result.endpoint, profile_id=str(home/'foreign'))):
            try:
                _session_ticket(home, bad, purpose='kanban-worker', kanban_claim={})
                raise AssertionError('wrong Owner identity was accepted')
            except (ValueError, PermissionError):
                pass
        with kbc.connect_closing() as conn:
            assert list(conn.iterdump()) == before
        assert discover_gateway_endpoint(home).endpoint.launch_id == launch
        with kbc.connect_closing() as conn:
            result_dispatch=dispatch.dispatch_once(conn, target_task_id=task, execution_grant=ref,
                                                  failure_limit=1, reconcile_orphans=False, max_spawn=1)
            assert len(result_dispatch.spawned)==1, repr(result_dispatch)
            run=conn.execute('select id,worker_pid,worker_started_at from task_runs where task_id=?',(task,)).fetchone()
            run_id,worker_pid,worker_birth=run['id'],run['worker_pid'],run['worker_started_at']
            print('DISPATCH',json.dumps({'root':root,'task':task,'grant':ref,'run':run_id,'worker_pid':worker_pid,
                  'worker_birth':worker_birth,'owner_pid':owner_pid,'owner_birth':owner_birth,'launch':launch,
                  'instance':result.endpoint.instance_id,'epoch':result.endpoint.authority_epoch}),flush=True)
            assert peer.started.wait(50), 'real Managed Worker did not reach loopback provider'
            time.sleep(5)  # health: allow HX013 -- verify the owner remains alive beyond its four-second idle window
            assert get_process_start_time(owner_pid)==owner_birth, 'Owner exited while admission active'
            peer.release.set()
            deadline=time.monotonic()+50
            while time.monotonic()<deadline:
                row=conn.execute('select status,outcome from task_runs where id=?',(run_id,)).fetchone()
                if row['status']!='running': break
                time.sleep(.2)
            print('RESULT',dict(row),flush=True)
            events=[(x['kind'],x['payload']) for x in conn.execute('select kind,payload from task_events where task_id=? and run_id=? order by id',(task,run_id))]
            print('EVENTS',json.dumps(events),flush=True)
            assert row['status']!='running' and row['outcome']=='review_requested', dict(row)
            kinds={x[0] for x in events};assert {'owner_admitted','owner_admission_bound','worker_bound'} <= kinds
            managed = next(json.loads(payload) for kind, payload in events if kind == 'worker_bound')
            managed_pid, managed_birth = managed['pid'], managed['started_at']
            bound = next(json.loads(payload) for kind, payload in events if kind == 'owner_admission_bound')
            deadline = time.monotonic() + 15
            while True:
                with sqlite3.connect((home/'state.db').as_uri() + '?mode=ro', uri=True) as state:
                    admission_row = state.execute('select status,outcome from session_admissions where admission_id=?',
                                                  (bound['admission_id'],)).fetchone()
                if admission_row and admission_row[0] in ('terminal', 'unknown'):
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError(('admission did not settle', admission_row))
                time.sleep(.1)
            print('ADMISSION', json.dumps({'id': bound['admission_id'], 'status': admission_row[0],
                                            'outcome': admission_row[1]}), flush=True)
            assert admission_row[0] == 'terminal', admission_row
            from hermes_cli.kanban_owner_recovery import read_owner_finish
            recovery = asyncio.run(read_owner_finish(conn, task, run_id, profile_home=home))
            print('RECOVERY', json.dumps(recovery), flush=True)
            assert recovery['receipt'] == 'RECORDED' and recovery['ack'] == 'RECORDED', recovery
            from hermes_cli.gateway_client import GatewayRPCError
            from hermes_cli.kanban_gateway_client import connect_kanban_recovery
            claim = {'board': 'default', 'task_id': task, 'run_id': run_id,
                     'db': str(kb.kanban_db_path().resolve()),
                     'execution_grant': grants.run_receipt_for_task(conn, task, run_id),
                     'session_id': bound['session_id'], 'admission_id': bound['admission_id']}
            async def check_scoped_rpc():
                async with connect_kanban_recovery(home, result.endpoint, claim) as client:
                    for method, args in [('session.list', {}), ('prompt.submit', {}), ('kanban.run', {}),
                                         ('prompt.receipt', {'session_id': 'wrong', 'admission_id': bound['admission_id'],
                                                             'include_worker_finish': True})]:
                        try:
                            await client.rpc(method, **args)
                        except GatewayRPCError as exc:
                            assert str(exc) == 'permission_denied'
                        else:
                            raise AssertionError(('unauthorized RPC accepted', method))
                    args = {'session_id': bound['session_id'], 'admission_id': bound['admission_id'],
                            'include_worker_finish': True}
                    response = await client.rpc('prompt.receipt', **args)
                    assert response['worker_finish']['receipt'] == response['worker_finish']['ack'] == 'RECORDED'
                    try:
                        await client.rpc('prompt.receipt', **args)
                    except GatewayRPCError as exc:
                        assert str(exc) == 'permission_denied'
                    else:
                        raise AssertionError('recovery connection accepted a second receipt')
            asyncio.run(check_scoped_rpc())
            print('RECOVERY_RPC_SCOPE PASS', flush=True)
            snapshot = list(conn.iterdump())
            try:
                grants.issue_task_execution_grant(conn, grant)
                raise AssertionError('second Grant was issued')
            except grants.TaskExecutionGrantError:
                pass
            assert list(conn.iterdump()) == snapshot
        deadline=time.monotonic()+30
        while time.monotonic()<deadline and get_process_start_time(owner_pid)==owner_birth:
            try:
                os.waitpid(owner_pid, os.WNOHANG)
            except ChildProcessError:
                pass
            time.sleep(.2)
        assert get_process_start_time(owner_pid)!=owner_birth, 'Owner did not idle exit'
        for pid, birth in ((worker_pid, worker_birth), (managed_pid, managed_birth)):
            deadline = time.monotonic() + 10
            while dispatch._worker_alive(pid, birth) and time.monotonic() < deadline:
                try:
                    os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    pass
                time.sleep(.1)
            assert not dispatch._worker_alive(pid, birth), ('worker still live', pid, birth)
        print('PHYSICAL_EXIT', json.dumps({'worker_pid': worker_pid, 'worker_birth': worker_birth,
                                          'managed_pid': managed_pid, 'managed_birth': managed_birth}), flush=True)
        print('PASS owner idle exit',flush=True)
    finally:
        print('MODEL_REQUESTS', json.dumps(peer.observed), flush=True)
        peer.release.set();peer.shutdown();peer.server_close()
        for pid, birth in ((worker_pid, worker_birth), (managed_pid, managed_birth)):
            if pid and birth and dispatch._worker_alive(pid, birth):
                os.kill(pid, signal.SIGTERM)
        if owner_pid and get_process_start_time(owner_pid)==owner_birth:
            os.kill(owner_pid, signal.SIGTERM)
            for _ in range(100):
                if get_process_start_time(owner_pid)!=owner_birth:break
                time.sleep(.1)
        print('FINAL_OWNER',repr(discover_gateway_endpoint(home)),flush=True)

if __name__ == '__main__':
    main()
