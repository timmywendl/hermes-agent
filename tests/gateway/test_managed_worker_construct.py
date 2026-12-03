"""Managed execution gets the same owner-resolved agent-construction inputs as the in-process
turn (``construct_v1``): the configured fallback chain (andrexibiza N3) and the configured
instruction + prefill examples (andrexibiza N4).

One ordinary daemon, two sessions: in-process and ``gateway.managed_workers``. The loopback
primary refuses with 429 ``insufficient_quota``; a healthy loopback backup is configured in
``fallback_providers``. Both turns must reach the backup and complete.
"""
import asyncio
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env, daemon, rpc, websocket
from tests.waiting import async_wait_until


@pytest.mark.parametrize('model_free', [True, False])
def test_validated_external_review_executes_without_model_agent(tmp_path, monkeypatch, model_free):
    from contextlib import nullcontext
    from agent import managed_worker as mw, runtime_session_store, title_generator
    from gateway import session_kanban, session_policy
    from gateway import session_worker_construct
    from tools import approval, approval_context, process_registry

    class Store:
        def __init__(self, *args):
            self.finished = False
            stores.append(self)

        def get_messages_as_conversation(self, _session):
            return []

        def flush_token_counts(self):
            events.append('flush')

        def finish(self):
            self.finished = True
            events.append('finish')

        def close(self):
            events.append('close')

    class Controls:
        def __init__(self, *_args):
            self.stopped = threading.Event()
            self.finish = threading.Event()
            self.finish.set()

        def approval(self, _data):
            pytest.fail('review requested approval')

        def clarify(self, *_args):
            pytest.fail('unexpected clarification')

    stores, events = [], []
    monkeypatch.setattr(mw, 'bind_worker_policy', lambda _frame: None)
    monkeypatch.setattr(runtime_session_store, 'WorkerRPC', lambda _home: lambda *_a, **_kw: {'owner_epoch': 1})
    monkeypatch.setattr(runtime_session_store, 'RuntimeSessionStore', Store)
    monkeypatch.setattr(session_kanban, 'bind_worker_context', lambda _frame: model_free)
    monkeypatch.setattr(process_registry.process_registry, 'recover_from_checkpoint', lambda: None)
    policy = SimpleNamespace(model='fixture', provider='fixture', base_url=None, skills_prompt='', toolsets=(),
                             max_turns=1, reasoning_config=None, platform='cli', source='kanban',
                             ignore_rules=False, pass_session_id=False, config=dict)
    monkeypatch.setattr(session_policy, 'restore_policy', lambda _policy: policy)
    monkeypatch.setattr(session_policy, 'register_worker_hooks', lambda _policy: None)
    monkeypatch.setattr(session_policy, 'policy_scope', lambda _policy: nullcontext())
    monkeypatch.setattr(mw, 'WorkerControls', Controls)
    agent = SimpleNamespace(session_prompt_tokens=0, session_completion_tokens=0)
    def discover(*_args):
        assert not model_free
        events.append('mcp')
    def construct(*_args, **_kwargs):
        assert not model_free
        events.append('construct')
        return agent
    def route(*_args):
        assert not model_free
        return {'provider': 'fixture'}
    monkeypatch.setattr(mw, 'discover_profile_mcp', discover)
    monkeypatch.setattr(mw, '_construct_agent', construct)
    monkeypatch.setattr(mw, '_agent_runtime_route', route)
    monkeypatch.setattr(mw, 'retire_agent', lambda _agent: events.append('retire'))
    monkeypatch.setitem(sys.modules, 'run_agent', SimpleNamespace(AIAgent=object))
    monkeypatch.setattr(session_worker_construct, 'construct_kwargs', lambda *_: {})
    monkeypatch.setattr(session_worker_construct, 'checkpoint_agent_kwargs', lambda *_: {})
    monkeypatch.setattr(session_worker_construct, 'routing_agent_kwargs', lambda *_: {})
    monkeypatch.setattr(approval, 'register_gateway_notify', lambda *_: None)
    monkeypatch.setattr(approval, 'unregister_gateway_notify', lambda *_: None)
    monkeypatch.setattr(approval_context, 'set_current_session_key', lambda *_: None)
    monkeypatch.setattr(title_generator, 'wait_for_title_upgrades', lambda: None)

    def review(turn_agent, _frame, history, **_kwargs):
        assert turn_agent is (None if model_free else agent) and history == []
        events.append('review')
        return {'final_response': 'reviewed'}

    monkeypatch.setattr(session_kanban, 'run_worker_turns', review)
    scope = {'profile_id': str(tmp_path), 'session_id': 'session', 'execution_id': 'execution',
             'generation': 1, 'pid': os.getpid(), 'birth': 1, 'secret': 'fixture', 'epoch': 1}
    frame = {'home': str(tmp_path), 'scope': scope, 'policy': {}, 'route': 'fixture', 'text': 'review',
             'api_key': None, 'user_id': 'fixture', 'chat_id': 'fixture'}
    channel = SimpleNamespace(send=lambda kind, **_payload: events.append(kind))
    mw.execute(frame, channel)
    prefix = [] if model_free else ['mcp', 'construct']
    middle = [] if model_free else ['retire']
    assert events == prefix + ['ready', 'review'] + middle + ['flush', 'result', 'finish', 'finished', 'close']
    assert stores[0].finished


def _reply(handler, body, text):
    choice = {'index': 0, 'delta': {'role': 'assistant', 'content': text}, 'finish_reason': 'stop'}
    frame = {'id': 'c', 'model': body.get('model'), 'choices': [choice],
             'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}}
    if body.get('stream'):
        payload, kind = ('data: ' + json.dumps(frame) + '\n\ndata: [DONE]\n\n').encode(), 'text/event-stream'
    else:
        choice['message'] = choice.pop('delta')
        payload, kind = json.dumps(frame).encode(), 'application/json'
    handler.send_response(200)
    handler.send_header('Content-Type', kind)
    handler.send_header('Content-Length', str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


class Primary(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if not body.get('messages'):
            return _reply(self, body, 'meta')
        self.server.requests.append(body)
        if self.server.refuse:
            data = json.dumps({'error': {'message': 'You exceeded your current quota', 'type': 'insufficient_quota',
                                         'code': 'insufficient_quota'}}).encode()
            self.send_response(429)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        _reply(self, body, 'PRIMARY_OK')


class Backup(Primary):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if body.get('messages'):
            self.server.requests.append(body)
        _reply(self, body, 'BACKUP_OK')


def _serve(cls):
    server = ThreadingHTTPServer(('127.0.0.1', 0), cls)
    server.requests, server.refuse = [], False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def run_pair(tmp_path, extra_config, turn, **create_params):
    """Boot one ordinary daemon; create an in-process and a managed session from the same config;
    run ``turn(ws, sid, name, settle, servers)`` for each and return its results by session."""
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / 'state', tmp_path / 'user'
    home.mkdir(mode=0o700)
    user.mkdir()
    primary, backup = _serve(Primary), _serve(Backup)
    purl, burl = (f'http://127.0.0.1:{s.server_port}/v1' for s in (primary, backup))
    config = {'gateway': {'multiplex_profiles': False, 'managed_workers': False},
              'model': {'provider': 'custom', 'default': 'primary-model', 'base_url': purl},
              'auxiliary': {'title_generation': {'enabled': False}}, 'platform_toolsets': {'cli': []},
              'fallback_providers': [{'provider': 'custom', 'model': 'backup-model', 'base_url': burl,
                                      'api_key': 'loopback-only'}], **extra_config(home)}
    (home / 'config.yaml').write_text(json.dumps(config))
    env = {**child_env(), **{k: os.environ[k] for k in ('TIRITH_ENABLED',) if k in os.environ}}
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
               OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=purl)

    def query(sql, args=()):
        with closing(sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True)) as db:
            return db.execute(sql, args).fetchall()

    async def settle(ws, sid, request_id, text):
        submitted = await rpc(ws, 'prompt.submit', session_id=sid, input_id=request_id, text=text)
        assert 'result' in submitted, submitted
        await async_wait_until(
            lambda: query('SELECT status FROM session_admissions WHERE request_id=?', (request_id,)) == [('terminal',)],
            timeout=120, interval=.05, what=f'admission {request_id} terminal')
        [(admission,)] = query('SELECT admission_id FROM session_admissions WHERE request_id=?', (request_id,))
        receipt = await rpc(ws, 'prompt.receipt', session_id=sid, admission_id=admission, include_result=True)
        return receipt['result']['result']

    results = {}

    async def exercise(desc):
        async with websocket(home, desc) as ws:
            for name in ('inproc', 'managed'):
                if name == 'managed':
                    edited = json.loads((home / 'config.yaml').read_text())
                    edited['gateway']['managed_workers'] = True
                    (home / 'config.yaml').write_text(json.dumps(edited))
                created = await rpc(ws, 'session.create', request_id=name, source='cli', cwd=str(home),
                                    model='primary-model', provider='custom', base_url=purl,
                                    api_key='loopback-only', toolsets=[], **create_params)
                assert 'result' in created, created
                sid = created['result']['session_id']
                results[name] = await turn(ws, sid, name, settle, SimpleNamespace(primary=primary, backup=backup, query=query))
                results[name]['workers'] = query('SELECT COUNT(*) FROM worker_executions WHERE session_id=?', (sid,))[0][0]
    try:
        with daemon(root, home, env, barrier=False) as (_owner, desc):
            asyncio.run(exercise(desc))
    finally:
        for server in (primary, backup):
            server.shutdown()
            server.server_close()
    return results


@pytest.mark.platforms("linux")
def test_managed_turn_falls_back_like_the_in_process_turn(tmp_path):
    async def turn(ws, sid, name, settle, servers):
        servers.primary.refuse = True
        start = len(servers.backup.requests)
        result = await settle(ws, sid, name + '-refused', 'NEED_FALLBACK')
        return {'result': {k: result.get(k) for k in ('final_response', 'failed', 'completed', 'model')},
                'backup_models': {r.get('model') for r in servers.backup.requests[start:]}}
    results = run_pair(tmp_path, lambda home: {}, turn)
    expected = {'final_response': 'BACKUP_OK', 'failed': False, 'completed': True, 'model': 'backup-model'}
    for name in ('inproc', 'managed'):
        assert results[name]['result'] == expected, (name, results)
        assert results[name]['backup_models'] == {'backup-model'}, results
    assert (results['inproc']['workers'], results['managed']['workers']) == (0, 1), results


@pytest.mark.platforms("linux")
def test_managed_turn_sends_configured_instruction_and_prefill(tmp_path):
    """``agent.system_prompt`` and ``prefill_messages_file`` reach the managed model request in
    the same places as in process, and stay out of the persisted system prompt."""
    def extra(home):
        (home / 'prefill.json').write_text(json.dumps([{'role': 'user', 'content': 'PREFILL_Q_MARK'},
                                                       {'role': 'assistant', 'content': 'PREFILL_A_MARK'}]))
        return {'agent': {'system_prompt': 'SYS_PROMPT_MARK'}, 'prefill_messages_file': str(home / 'prefill.json')}

    async def turn(ws, sid, name, settle, servers):
        start = len(servers.primary.requests)
        assert (await settle(ws, sid, name + '-plain', 'PLAIN_TURN'))['final_response'] == 'PRIMARY_OK'
        [request] = servers.primary.requests[start:]
        system = [m['content'] for m in request['messages'] if m['role'] == 'system']
        prefill = [m['content'] for m in request['messages'] if 'PREFILL_' in str(m.get('content'))]
        [(stored,)] = servers.query('SELECT p.prompt FROM sessions s JOIN system_prompts p '
                                    'ON p.hash = s.system_prompt_hash WHERE s.id=?', (sid,))
        return {'system_mark': [('SYS_PROMPT_MARK' in s) for s in system], 'prefill': prefill,
                'stored': 'SYS_PROMPT_MARK' in stored}
    results = run_pair(tmp_path, extra, turn)
    for name in ('inproc', 'managed'):
        found = {k: results[name][k] for k in ('system_mark', 'prefill', 'stored')}
        assert found == {'system_mark': [True], 'prefill': ['PREFILL_Q_MARK', 'PREFILL_A_MARK'], 'stored': False}, (name, results)


def test_construct_inputs_follow_the_session_mode(tmp_path, monkeypatch):
    """Ordinary: the owner's per-turn profile refresh, configured prompt and prefill; config-only:
    the frozen snapshot's chain and launch skills only, never the profile; safe mode: nothing.
    The child accepts only the closed shape."""
    from gateway.session_local import _bypass_policy
    from gateway.session_policy import build_policy
    from gateway.session_worker_construct import construct_inputs, construct_kwargs
    chain = [{'provider': 'custom', 'model': 'b', 'base_url': 'http://127.0.0.1:9/v1'}]
    profile_reads = []
    runner = SimpleNamespace(config=None, _prefill_messages=[{'role': 'user', 'content': 'P'}],
                             _refresh_fallback_model=lambda: profile_reads.append('fallback') or chain,
                             _get_system_prompt_for_channel=lambda *a: profile_reads.append('prompt') or 'SYS')
    authority = SimpleNamespace(runner=runner, profile_id=str(tmp_path))
    launch = {'cwd': str(tmp_path), 'model': 'm', 'provider': 'custom', 'base_url': 'http://127.0.0.1:9/v1'}
    ordinary = build_policy(launch, {})
    config_only = _bypass_policy({**launch, 'ignore_user_config': True}, private_secrets={})
    safe = _bypass_policy({**launch, 'safe_mode': True}, private_secrets={})
    assert construct_inputs(authority, ordinary, 'c') == {
        'fallback_model': chain, 'ephemeral_system_prompt': 'SYS', 'prefill_messages': runner._prefill_messages}
    assert profile_reads == ['fallback', 'prompt']
    empty = {'fallback_model': None, 'ephemeral_system_prompt': None, 'prefill_messages': None}
    assert construct_inputs(authority, config_only, 'c') == empty
    assert construct_inputs(authority, safe, 'c') == empty and profile_reads == ['fallback', 'prompt']
    frame = {'policy': {'request_json': json.dumps({'construct_v1': construct_inputs(authority, ordinary, 'c')})}}
    assert construct_kwargs(frame)['fallback_model'] == chain
    assert construct_kwargs({'policy': {'request_json': '{}'}}) == {}
    for bad in ({**empty, 'fallback_model': 'x'}, {**empty, 'extra': 1}, {**empty, 'ephemeral_system_prompt': 1},
                {**empty, 'prefill_messages': ['x']}, []):
        with pytest.raises(ValueError):
            construct_kwargs({'policy': {'request_json': json.dumps({'construct_v1': bad})}})


@pytest.mark.parametrize('finished', [False, True])
def test_cleanup_unknown_preserves_only_durable_finished_result_and_unregisters(monkeypatch, finished):
    from types import SimpleNamespace
    from gateway import (session_context_refs, session_kanban, session_managed_worker as smw,
                         session_managed_worker_log, session_runtime_workers,
                         session_worker_spawn)
    from gateway import run_turn_progress
    from hermes_state_runtime import RuntimeStoreError

    events = []
    class Controls:
        def snapshot(self, *args):
            events.append(('snapshot', args))
    class FakeWorker:
        guardian = False
        def __init__(self, _process):
            self.stop = asyncio.Event()
            self.worker = None
            self.secrets = []
            self.writer = SimpleNamespace(start=lambda: None)
            self.frames = iter([{'type': 'hello'}, {'type': 'result', 'result': {'final_response': 'accepted'}},
                                {'type': 'finished'}] if finished else
                               [{'type': 'hello'}, {'type': 'result', 'result': {'final_response': 'accepted'}}])
        async def next_frame(self, *_a, **_kw):
            try:
                return next(self.frames)
            except StopIteration:
                raise RuntimeStoreError('managed_worker_lost') from None
        def send(self, frame):
            events.append(('send', frame))
        def close(self):
            events.append(('close', None))
            raise smw.ManagedExecutionUnknown('fixture_cleanup_unknown')
    live = SimpleNamespace(event_stream=SimpleNamespace(lock=threading.RLock(), publish=lambda *_a, **_kw: None),
                           controls=Controls())
    authority = SimpleNamespace(profile_id='fixture', sessions={'s': live}, executing={'s': 3},
                                pending_results={}, adopted={}, waiters={}, _publish_pending=lambda *_a: None)
    def adopt(session_id, generation, worker):
        authority.adopted[session_id] = (generation, worker)
    authority.adopt_agent = adopt
    row = {'admission_id': 'a', 'generation': 3, 'principal_id': 'p', 'payload': {'text': 'fixture'}}
    ref = SimpleNamespace(session_id='s')
    scope = {'pid': 42, 'birth': 1, 'secret': 'fixture'}
    async def text(*_a):
        return 'fixture', None
    async def acquire(*_a, **_kw):
        return SimpleNamespace(wait=lambda *_a, **_kw: 0)
    async def tracked(_authority, write, **_kw):
        if write.func.__name__ == 'reserve_admission_worker':
            return scope
        if write.func.__name__ == 'lose_admission_worker':
            events.append(('lost', None))
            return None
        raise AssertionError('unexpected tracked write')
    monkeypatch.setattr(session_kanban, 'check_board_execution', lambda *_a, **_kw: None)
    monkeypatch.setattr(session_context_refs, 'managed_turn_text', text)
    monkeypatch.setattr(session_worker_spawn, 'acquire_process', acquire)
    monkeypatch.setattr(session_managed_worker_log, 'worker_log_path', lambda *_a: None)
    monkeypatch.setattr(session_runtime_workers, 'tracked_write', tracked)
    monkeypatch.setattr(run_turn_progress, 'publish_worker_tool_event', lambda *_a: False)
    monkeypatch.setattr(smw, 'ManagedWorker', FakeWorker)
    monkeypatch.setattr(smw, '_worker_env', lambda *_a: None)
    monkeypatch.setattr(smw, '_bootstrap', lambda *_a: {'api_key': None})
    if finished:
        assert asyncio.run(smw.execute_managed(authority, ref, row, object())) == 'accepted'
        assert authority.pending_results['a']['result']['final_response'] == 'accepted'
        assert ('lost', None) not in events
    else:
        with pytest.raises(smw.ManagedExecutionUnknown):
            asyncio.run(smw.execute_managed(authority, ref, row, object()))
        assert 'a' not in authority.pending_results
        assert events.count(('lost', None)) == 1
    assert ('send', {'type': 'finish'}) in events
    assert ('close', None) in events
    assert not authority._managed_workers and not authority.adopted


@pytest.mark.asyncio
async def test_pre_reservation_failure_settles_and_next_admission_runs(owner, monkeypatch):
    from gateway import session_finite, session_kanban, session_managed_worker as smw, session_worker_spawn
    from gateway.config import Platform
    from gateway.session import SessionSource
    from gateway.session_authority import LiveSession
    from gateway.session_contract import SessionRef
    from hermes_state_runtime import admit_session_input, get_session_admission

    owner.db.create_session('s', source='telegram')
    owner.sessions['s'] = LiveSession(SessionSource(Platform.TELEGRAM, 'fixture'), 'route')
    ref = SessionRef(owner.profile_id, 's')
    rows = [admit_session_input(owner.db, epoch=owner.epoch, principal_id='human', session_id='s',
            request_id=name, payload={'text': name}) for name in ('first', 'second')]
    async def acquire(*_a, **_kw):
        raise smw.ManagedExecutionUnknown('fixture_handshake_unknown')
    async def execute(authority, current, row):
        if row['admission_id'] == rows[0]['admission_id']:
            return await smw.execute_managed(authority, current, row, object())
        return 'second completed'
    monkeypatch.setattr(session_kanban, 'check_board_execution', lambda *_a, **_kw: None)
    monkeypatch.setattr(smw, '_worker_env', lambda *_a: None)
    monkeypatch.setattr(session_worker_spawn, 'acquire_process', acquire)
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    await owner._drain(ref)
    first, second = [get_session_admission(owner.db, admission_id=row['admission_id']) for row in rows]
    assert first['status'] == 'terminal' and first['outcome'] == 'failed'
    assert second['status'] == 'terminal' and second['outcome'] == 'completed'


@pytest.mark.platforms('macos')
@pytest.mark.live_system_guard_bypass
def test_execute_managed_production_guardian_argv_with_fake_payload(tmp_path, monkeypatch):
    from gateway import session_kanban, session_managed_worker as smw, session_managed_worker_log
    from gateway import session_runtime_workers
    from gateway.session_worker_reservation import verify_worker_identity
    site = tmp_path / 'sitecustomize.py'
    site.write_text("""
import json, os, runpy, sys
original = runpy._run_module_as_main
def run(name, alter_argv=True):
    if name == 'agent.managed_worker' and '--guardian' not in sys.argv:
        import psutil
        proc = psutil.Process()
        def send(**v):
            sys.stdout.write(json.dumps(v) + '\\n'); sys.stdout.flush()
        send(type='hello', pid=os.getpid(), birth=proc.create_time(), ancestors=[p.pid for p in proc.parents()[:3]])
        json.loads(sys.stdin.readline())
        send(type='ready', pid=os.getpid())
        send(type='result', result={'final_response': 'fake completed'})
        assert json.loads(sys.stdin.readline()) == {'type': 'finish'}
        send(type='finished')
        return
    return original(name, alter_argv)
runpy._run_module_as_main = run
""")
    events = []
    live = SimpleNamespace(event_stream=SimpleNamespace(lock=threading.RLock()),
                           controls=SimpleNamespace(snapshot=lambda *_a: None))
    authority = SimpleNamespace(profile_id='fixture', sessions={'s': live}, executing={'s': 3},
                                pending_results={}, adopted={})
    authority.adopt_agent = lambda sid, gen, worker: authority.adopted.update({sid: (gen, worker)})
    row = {'admission_id': 'a', 'generation': 3, 'principal_id': 'p', 'payload': {'text': 'fixture'}}
    ref = SimpleNamespace(session_id='s')
    env = os.environ.copy()
    env['PYTHONPATH'] = str(tmp_path) + os.pathsep + str(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(smw, '_worker_env', lambda *_a: env)
    monkeypatch.setattr(smw, '_bootstrap', lambda *_a: {'api_key': None})
    monkeypatch.setattr(session_kanban, 'check_board_execution', lambda *_a, **_kw: None)
    monkeypatch.setattr(session_managed_worker_log, 'worker_log_path', lambda *_a: None)
    async def reserve(_authority, write):
        process, hello = write.keywords['process'], write.keywords['hello']
        pid, birth = verify_worker_identity(process, hello)
        events.append(('reserved', process.args, pid))
        return {'pid': pid, 'birth': birth, 'secret': 'fixture'}
    monkeypatch.setattr(session_runtime_workers, 'tracked_write', reserve)
    assert asyncio.run(smw.execute_managed(authority, ref, row, object())) == 'fake completed'
    assert authority.pending_results['a']['result']['final_response'] == 'fake completed'
    assert events and events[0][1][1:4] == ['-m', 'agent.managed_worker', '--guardian']
    assert authority.adopted == {} and authority._managed_workers == {}
