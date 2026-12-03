"""Owner-initiated managed-worker teardown reaps the worker's process group (N55).

The worker leads its own process group (WORKER_POPEN start_new_session). When the owner ends it
(Stop not acknowledged, lost/cancelled worker, gateway shutdown), close() signalled the worker PID
only; the worker died before it could see stdin EOF, so _die_with_owner's group kill never ran and
its tool children were orphaned outside every group the gateway's supervisors reach.
Real processes and the real close().
"""
import os
import socket
import subprocess
import sys
import time

import psutil
import pytest

from gateway.session_managed_worker import (
    WORKER_POPEN, ManagedExecutionUnknown, ManagedWorker, _GuardianPopen, _spawn_guardian,
)
from tests.waiting import wait_until

_WORKER = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "print(child.pid, flush=True)\n"
    "time.sleep(120)\n")


def _fixture_guardian(program):
    owner, child = socket.socketpair()
    nonce = os.urandom(32)
    command = ("import os,sys,psutil; from agent.managed_worker import guardian; "
               "sys.exit(guardian(os.getppid(), psutil.Process(os.getppid()).create_time(), "
               "[sys.executable, '-c', sys.argv[1]], int(sys.argv[2])))")
    try:
        program = program.replace('__WITNESS_FD__', str(child.fileno()))
        process = _GuardianPopen([sys.executable, '-c', command, program, str(child.fileno())],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 pass_fds=(child.fileno(),), **WORKER_POPEN)
        process._hermes_guardian = True
        process._guardian_witness = owner
        process._guardian_nonce = nonce
        owner.sendall(nonce)
        from gateway.session_managed_worker import _guardian_read
        owner.settimeout(5)
        assert _guardian_read(owner, 33) == b'R' + nonce
        owner.sendall(b'G' + nonce)
        return process
    except BaseException:
        owner.close()
        raise
    finally:
        child.close()


def _gone(pid):
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


@pytest.mark.platforms("linux", "macos")
@pytest.mark.live_system_guard_bypass  # cleanup may kill our own grandchild after init adopted it (pre-fix)
def test_close_reaps_the_workers_tool_children():
    process = subprocess.Popen([sys.executable, '-c', _WORKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, **WORKER_POPEN)
    grandchild = int(process.stdout.readline())
    try:
        assert os.getpgid(grandchild) == process.pid
        ManagedWorker(process).close()
        assert process.poll() is not None
        deadline = time.monotonic() + 5
        while not _gone(grandchild) and time.monotonic() < deadline:
            time.sleep(.05)
        assert _gone(grandchild), "the worker's tool child outlived the owner's close()"
    finally:
        if not _gone(grandchild):  # an orphan (pre-fix) is reparented out of the test's subtree
            os.kill(grandchild, 9)
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_guardian_pins_exited_leader_until_children_retired():
    # The fake worker creates an inert grandchild; no Hermes worker is started.
    program = ("import subprocess, sys, time\n"
               "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
               "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
               "print(str(__import__('os').getpid()) + ' ' + str(p.pid), flush=True)\n"
               "time.sleep(120)\n")

    process = _fixture_guardian(program)
    supervisor = ManagedWorker(process)
    worker, child = map(int, process.stdout.readline().split())
    try:
        assert os.getpgid(worker) == worker
        assert os.getpgid(child) == worker
        assert psutil.Process(worker).ppid() == process.pid
        os.kill(worker, 9)
        wait_until(lambda: _gone(worker), timeout=5, what='fake worker exit')
        assert process.poll() is None
        supervisor.close()
        assert supervisor.group_retirement == 'GROUP_CLEAN'
        wait_until(lambda: _gone(child), timeout=5, what='child exit after the worker stopped')
        assert process.poll() is not None
        supervisor.close()
    finally:
        if not _gone(child):
            os.kill(child, 9)
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_guardian_escalates_for_term_resistant_child_without_touching_other_session():
    program = ("import subprocess, sys, time, os\n"
               "code = 'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(1,flush=True); time.sleep(120)'\n"
               "p = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE)\n"
               "p.stdout.readline()\n"
               "print(str(os.getpid()) + ' ' + str(p.pid), flush=True)\n"
               "time.sleep(120)\n")

    other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    process = _fixture_guardian(program)
    supervisor = ManagedWorker(process)
    worker, child = map(int, process.stdout.readline().split())
    try:
        started = time.monotonic()
        supervisor.close()
        assert time.monotonic() - started < 10
        wait_until(lambda: _gone(worker) and _gone(child), timeout=5, what='group exit')
        assert other.poll() is None
    finally:
        for pid in (worker, child):
            if not _gone(pid):
                os.kill(pid, 9)
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        other.kill()
        other.wait(timeout=5)


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_supervisor_cleans_worker_group_after_owner_dies(tmp_path):
    import json
    result = tmp_path / 'processes.json'
    worker = ("import json,os,pathlib,subprocess,sys,time\n"
              "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'], "
              "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
              "pathlib.Path(sys.argv[1]).write_text(json.dumps([os.getpid(),p.pid]))\n"
              "time.sleep(120)\n")
    guardian = ("import os,sys,psutil; from agent.managed_worker import guardian; "
                "sys.exit(guardian(os.getppid(), psutil.Process(os.getppid()).create_time(), "
                "[sys.executable, '-c', sys.argv[1], sys.argv[2]], int(sys.argv[3])))")
    owner = ("import os,socket,subprocess,sys,time\n"
             "a,b=socket.socketpair()\n"
             "p=subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3],str(b.fileno())], "
             "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL, "
             "start_new_session=True,pass_fds=(b.fileno(),))\n"
             "b.close(); n=os.urandom(32); a.sendall(n); assert a.recv(33)==b'R'+n; a.sendall(b'G'+n)\n"
             "print(p.pid,flush=True)\n"
             "time.sleep(120)\n")
    process = subprocess.Popen([sys.executable, '-c', owner, guardian, worker, str(result)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    guardian_pid = int(process.stdout.readline())
    worker_pid = child_pid = None
    try:
        wait_until(result.is_file, timeout=10, what='fake worker start')
        worker_pid, child_pid = json.loads(result.read_text())
        assert os.getpgid(worker_pid) == worker_pid == os.getpgid(child_pid)
        assert psutil.Process(worker_pid).ppid() == guardian_pid
        process.kill()
        process.wait(timeout=5)
        wait_until(lambda: all(_gone(pid) for pid in (guardian_pid, worker_pid, child_pid)),
                   timeout=10, what='guardian group exit after owner death')
    finally:
        for pid in (guardian_pid, worker_pid, child_pid):
            if pid is not None and not _gone(pid):
                os.kill(pid, 9)
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        process.stdout.close()


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_guardian_does_not_signal_tool_in_a_new_session():
    # The historical tree-clean expectation failed; this is a group-only negative control.
    program = ("import subprocess,sys,time\n"
               "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'], "
               "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL, "
               "start_new_session=True)\n"
               "print(p.pid,flush=True)\n"
               "time.sleep(120)\n")

    process = _fixture_guardian(program)
    supervisor = ManagedWorker(process)
    child = int(process.stdout.readline())
    identity = psutil.Process(child).create_time()
    try:
        assert os.getsid(child) != process.pid
        supervisor.close()
        assert not _gone(child)  # boundary negative: a different session is not this group
    finally:
        if not _gone(child):
            candidate = psutil.Process(child)
            if candidate.create_time() == identity:
                candidate.kill()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_dead_guardian_returns_unknown_without_signalling_its_old_group():
    program = ("import os,time\nprint(os.getpid(),flush=True)\ntime.sleep(120)\n")

    process = _fixture_guardian(program)
    supervisor = ManagedWorker(process)
    child = int(process.stdout.readline())
    identity = psutil.Process(child).create_time()
    try:
        process.kill()
        wait_until(lambda: process.poll() is not None, timeout=5, what='guardian exit observed')
        with pytest.raises((ManagedExecutionUnknown, OSError)):
            supervisor.close()
        assert supervisor.group_retirement == 'UNKNOWN'
        with pytest.raises((ManagedExecutionUnknown, OSError)):
            supervisor.close()
        assert not _gone(child)
    finally:
        if not _gone(child):
            candidate = psutil.Process(child)
            if candidate.create_time() == identity:
                candidate.kill()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def test_guardian_rejects_changed_group_without_signalling(monkeypatch):
    from types import SimpleNamespace
    from agent.managed_worker import _guardian_members
    from gateway import session_managed_worker as smw
    monkeypatch.setattr(smw, '_guardian_group_snapshot', lambda _pid: frozenset({123, 124}))
    monkeypatch.setattr(smw, '_darwin_proc_info', lambda pid: SimpleNamespace(pgid=123 if pid == 123 else 999))
    monkeypatch.setattr(os, 'kill', lambda *_a: pytest.fail('unverified identity signalled'))
    with pytest.raises(RuntimeError, match='guardian_group_unknown'):
        _guardian_members(123)


def test_supervisor_never_reaps_before_complete_snapshot(monkeypatch):
    from types import SimpleNamespace
    from agent import managed_worker as mw
    seen = []
    child = SimpleNamespace(pid=123, wait=lambda **_kw: seen.append('reap'))
    def snapshot(_pid):
        seen.append('snapshot')
        return frozenset({123}), set()
    monkeypatch.setattr(mw, '_guardian_members', snapshot)
    assert mw._guardian_retire(child)
    assert seen == ['snapshot', 'snapshot', 'snapshot', 'reap']


def test_truncated_group_snapshot_fails_closed(monkeypatch):
    from gateway import session_managed_worker as smw
    class Lib:
        def proc_listpids(self, _type, _pid, _buffer, size):
            return size
    monkeypatch.setattr(smw.ctypes, 'CDLL', lambda *_a, **_kw: Lib())
    with pytest.raises(ManagedExecutionUnknown, match='snapshot_truncated'):
        smw._guardian_group_snapshot(12345)


def test_wrong_witness_cannot_produce_group_clean():
    from types import SimpleNamespace
    class Witness:
        def recv(self, _size):
            return b'C' + b'x' * 32
        def sendall(self, _value):
            pytest.fail('ACK for wrong nonce')
    process = SimpleNamespace(pid=12345, _hermes_guardian=True, _guardian_witness=Witness(),
                              _guardian_nonce=b'y' * 32)
    worker = ManagedWorker(process)
    with pytest.raises(ManagedExecutionUnknown, match='group_unknown'):
        worker._prove_guardian_cleanup()
    assert worker.group_retirement == 'UNKNOWN'


def test_missing_worker_leader_cannot_produce_group_clean(monkeypatch):
    from agent.managed_worker import _guardian_members
    from gateway import session_managed_worker as smw
    monkeypatch.setattr(smw, '_guardian_group_snapshot', lambda _pid: frozenset())
    monkeypatch.setattr(smw, '_darwin_proc_info', lambda _pid: pytest.fail('missing pinned leader'))
    with pytest.raises(RuntimeError, match='guardian_group_unknown'):
        _guardian_members(12345)


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_witness_descriptor_is_not_inherited_by_fake_worker():
    program = ("import os\n"
               "try: os.fstat(__WITNESS_FD__)\n"
               "except OSError: print('closed',flush=True)\n"
               "else: print('open',flush=True)\n")
    process = _fixture_guardian(program)
    supervisor = ManagedWorker(process)
    try:
        assert process.stdout.readline().strip() == b'closed'
        supervisor.close()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_supervisor_stays_alive_until_group_proof():
    process = _fixture_guardian("print('finished',flush=True)")
    supervisor = ManagedWorker(process)
    try:
        assert process.stdout.readline().strip() == b'finished'
        assert process.poll() is None
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=0)
        supervisor.close()
        assert process.wait(timeout=1) == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_cancelled_acquisition_retires_late_guardian():
    import asyncio
    import threading
    from gateway.session_worker_spawn import acquire_process
    started, release = threading.Event(), threading.Event()
    process = _fixture_guardian("import time; print('ready',flush=True); time.sleep(120)")
    assert process.stdout.readline().strip() == b'ready'
    def spawn():
        started.set()
        assert release.wait(5)
        return process
    async def run():
        task = asyncio.create_task(acquire_process(spawn))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(asyncio.to_thread(wait_until, lambda: process.poll() is not None,
                                                10, .01, 'late guardian cleanup'), 12)
    try:
        asyncio.run(run())
        assert process.wait(timeout=1) == 0
    finally:
        release.set()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_guardian_killed_during_shutdown_is_not_claimed_clean():
    program = "import os,time; print(os.getpid(),flush=True); time.sleep(120)"

    process = _fixture_guardian(program)
    supervisor = ManagedWorker(process)
    child = int(process.stdout.readline())
    identity = psutil.Process(child).create_time()
    try:
        def interrupted_shutdown():
            # The guardian dies before it receives an opportunity to signal the group.
            process.kill()
        supervisor._request_guardian_shutdown = interrupted_shutdown
        with pytest.raises(ManagedExecutionUnknown):
            supervisor.close()
        assert supervisor.group_retirement == 'UNKNOWN'
    finally:
        if not _gone(child):
            candidate = psutil.Process(child)
            if candidate.create_time() == identity:
                candidate.kill()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_guardian_killed_before_proof_with_live_group_is_unknown():
    # A supervisor that dies without a completed proof cannot produce GROUP_CLEAN.
    process = _fixture_guardian("import os,time; print(os.getpid(),flush=True); time.sleep(120)")
    supervisor = ManagedWorker(process)
    child = int(process.stdout.readline())
    identity = psutil.Process(child).create_time()
    try:
        supervisor._request_guardian_shutdown = process.kill
        with pytest.raises((ManagedExecutionUnknown, OSError)):
            supervisor.close()
        assert supervisor.group_retirement == 'UNKNOWN' and not _gone(child)
    finally:
        if not _gone(child):
            candidate = psutil.Process(child)
            if candidate.create_time() == identity:
                candidate.kill()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def test_non_darwin_spawn_keeps_existing_fallback(monkeypatch):
    from gateway import session_managed_worker as smw
    calls = []
    expected = object()
    monkeypatch.setattr(smw.subprocess, 'Popen', lambda *a, **kw: calls.append((a, kw)) or expected)
    monkeypatch.setattr(smw, '_spawn_guardian', lambda *_a, **_kw: pytest.fail('guardian on Windows'))
    assert smw._spawn_managed_process(['worker'], platform='win32', close_fds=True) is expected
    assert calls == [((['worker'],), {'close_fds': True})]


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_guardian_without_waitid_can_start_and_close_safely(monkeypatch, tmp_path):
    from gateway import session_managed_worker as smw
    monkeypatch.delattr(smw.os, 'waitid', raising=False)
    marker = tmp_path / 'started'
    process = _spawn_guardian(_production_fixture_command(marker), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **WORKER_POPEN)
    worker = ManagedWorker(process)
    try:
        worker.close()
        assert worker.group_retirement == 'GROUP_CLEAN'
        assert not marker.exists()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def _production_fixture_command(marker):
    program = ("import pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text('started'); time.sleep(120)")
    guardian = ("import os,sys,psutil; from agent.managed_worker import guardian; "
                "sys.exit(guardian(os.getppid(),psutil.Process(os.getppid()).create_time(), "
                "[sys.executable,'-c',sys.argv[1],sys.argv[2]],int(sys.argv[3])))")
    return [sys.executable, '-c', guardian, program, str(marker)]


@pytest.mark.platforms('macos')
@pytest.mark.live_system_guard_bypass
def test_production_guardian_acquisition_waits_for_owner_adoption(tmp_path):
    marker = tmp_path / 'started'
    process = _spawn_guardian(_production_fixture_command(marker), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **WORKER_POPEN)
    worker = ManagedWorker(process)
    try:
        assert not marker.exists()
        worker.close()
        assert worker.group_retirement == 'GROUP_CLEAN'
        assert not marker.exists()
        assert process.returncode == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@pytest.mark.platforms('macos')
@pytest.mark.live_system_guard_bypass
@pytest.mark.parametrize('boundary', ['pre_ready', 'ready'])
def test_production_guardian_cancel_before_handoff_never_starts_worker(tmp_path, monkeypatch, boundary):
    import asyncio
    import threading
    from gateway import session_managed_worker as smw
    from gateway.session_worker_spawn import acquire_process
    marker = tmp_path / 'started'
    entered, release = threading.Event(), threading.Event()
    saved_read, saved_info = smw._guardian_read, smw._darwin_proc_info
    holder = []
    def read(*args):
        if boundary == 'pre_ready':
            entered.set()
            assert release.wait(5)
        value = saved_read(*args)
        if boundary == 'ready':
            entered.set()
            assert release.wait(5)
        return value
    def info(*args):
        value = saved_info(*args)
        return value
    monkeypatch.setattr(smw, '_guardian_read', read)
    monkeypatch.setattr(smw, '_darwin_proc_info', info)
    def spawn():
        command = _production_fixture_command(marker)
        if boundary == 'pre_ready':
            gate = tmp_path / 'ready-gate'
            command[2] = (f"import pathlib,time; gate=pathlib.Path({str(gate)!r})\n"
                          "while not gate.exists(): time.sleep(.01)\n" + command[2])
        process = _spawn_guardian(command, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **WORKER_POPEN)
        holder.append(process)
        return process
    async def run():
        task = asyncio.create_task(acquire_process(spawn))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        if boundary == 'pre_ready':
            (tmp_path / 'ready-gate').touch()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.to_thread(wait_until, lambda: holder and holder[0].poll() is not None,
                                12, .02, 'cancelled ready guardian reaped')
    try:
        asyncio.run(run())
        assert not marker.exists()
        assert holder[0].returncode == 0
    finally:
        release.set()
        if holder and holder[0].poll() is None:
            holder[0].kill()
            holder[0].wait(timeout=5)


@pytest.mark.platforms('macos')
@pytest.mark.live_system_guard_bypass
def test_production_guardian_partial_startup_is_reaped(monkeypatch):
    from gateway import session_managed_worker as smw
    saved = smw._GuardianPopen
    processes = []
    def record(*args, **kwargs):
        process = saved(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(smw, '_GuardianPopen', record)
    with pytest.raises((ManagedExecutionUnknown, OSError)):
        _spawn_guardian([sys.executable, '-c', 'pass'], stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **WORKER_POPEN)
    assert len(processes) == 1 and processes[0].returncode is not None
    with pytest.raises(FileNotFoundError):
        _spawn_guardian(['/definitely-not-a-real-guardian-executable'], stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **WORKER_POPEN)


@pytest.mark.platforms('macos')
@pytest.mark.live_system_guard_bypass
def test_production_guardian_normal_payload_and_external_death(tmp_path):
    marker = tmp_path / 'started'
    process = _spawn_guardian(_production_fixture_command(marker), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **WORKER_POPEN)
    worker = ManagedWorker(process)
    child = None
    try:
        process._guardian_witness.sendall(b'G' + process._guardian_nonce)
        wait_until(marker.exists, timeout=5, what='fake payload starts')
        children = psutil.Process(process.pid).children()
        assert len(children) == 1
        child = children[0]
        process.kill()
        wait_until(lambda: process.poll() is not None, timeout=5, what='guardian death')
        with pytest.raises(ManagedExecutionUnknown):
            worker.close()
        assert worker.group_retirement == 'UNKNOWN'
        assert process.returncode == -9  # supervisor was externally killed
        assert child.is_running()
    finally:
        if child is not None:
            from contextlib import suppress
            with suppress(psutil.Error):
                child.kill()
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@pytest.mark.platforms('macos')
@pytest.mark.live_system_guard_bypass
def test_production_guardian_bad_witness_reaps_without_claiming_clean(tmp_path):
    marker = tmp_path / 'started'
    process = _spawn_guardian(_production_fixture_command(marker), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **WORKER_POPEN)
    worker = ManagedWorker(process)
    try:
        process._guardian_witness.sendall(b'G' + process._guardian_nonce)
        wait_until(marker.exists, timeout=5, what='fake payload starts')
        process._guardian_nonce = b'x' * 32
        with pytest.raises(ManagedExecutionUnknown, match='group_unknown'):
            worker.close()
        assert worker.group_retirement == 'UNKNOWN'
        assert process.returncode == 0
        assert worker.group_retirement == 'UNKNOWN'
        with pytest.raises(ManagedExecutionUnknown, match='group_unknown'):
            worker.close()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def test_pipe_teardown_continues_after_stdin_close_failure():
    from types import SimpleNamespace
    events = []
    class Broken:
        def close(self):
            events.append('stdin')
            raise OSError('fixture')
    process = SimpleNamespace(stdin=Broken(), stdout=SimpleNamespace(close=lambda: events.append('stdout')),
                              stderr=SimpleNamespace(close=lambda: events.append('stderr')))
    worker = ManagedWorker(process)
    with pytest.raises(OSError, match='fixture'):
        worker._close_pipes()
    assert events == ['stdin', 'stdout', 'stderr']


def test_unknown_snapshot_never_reaps_worker(monkeypatch):
    from types import SimpleNamespace
    from agent import managed_worker as mw
    child = SimpleNamespace(pid=123, wait=lambda **_kw: pytest.fail('reap after unknown snapshot'))
    monkeypatch.setattr(mw, '_guardian_members',
                        lambda _pid: (_ for _ in ()).throw(RuntimeError('guardian_group_unknown')))
    with pytest.raises(RuntimeError, match='guardian_group_unknown'):
        mw._guardian_retire(child)


@pytest.mark.platforms('macos')
@pytest.mark.live_system_guard_bypass
def test_production_guardian_normal_payload_exit_and_exact_reap(tmp_path):
    marker = tmp_path / 'done'
    command = _production_fixture_command(marker)
    command[3] = "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('done')"
    process = _spawn_guardian(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, **WORKER_POPEN)
    worker = ManagedWorker(process)
    try:
        process._guardian_witness.sendall(b'G' + process._guardian_nonce)
        wait_until(marker.exists, timeout=5, what='fake payload completes')
        wait_until(lambda: any(_gone(p.pid) for p in psutil.Process(process.pid).children()),
                   timeout=5, what='payload remains pinned')
        assert process.poll() is None
        started = time.monotonic()
        worker.close()
        assert time.monotonic() - started < 1.5  # no fixed TERM grace for an empty group
        assert worker.group_retirement == 'GROUP_CLEAN' and process.returncode == 0
        worker.close()
        assert process.wait(timeout=1) == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@pytest.mark.platforms('macos')
@pytest.mark.live_system_guard_bypass
def test_production_guardian_rejects_forged_readiness_and_reaps(monkeypatch):
    from gateway import session_managed_worker as smw
    saved = smw._GuardianPopen
    processes = []
    def record(*args, **kwargs):
        process = saved(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(smw, '_GuardianPopen', record)
    program = ("import socket,sys; s=socket.socket(fileno=int(sys.argv[1])); "
               "s.recv(32); s.sendall(b'R'+b'x'*32); s.recv(1)")
    try:
        with pytest.raises(ManagedExecutionUnknown, match='handshake_unknown'):
            _spawn_guardian([sys.executable, '-c', program], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **WORKER_POPEN)
        assert processes[0].returncode is not None
    finally:
        if processes:
            process = processes[0]
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            witness = getattr(process, '_guardian_witness', None)
            if witness is not None:
                witness.close()


@pytest.mark.platforms('macos')
@pytest.mark.live_system_guard_bypass
def test_gateway_broad_reaper_cannot_reap_supervisor_worker():
    # Isolate waitpid(-1) in a disposable owner so it cannot reap the test runner's children.
    program = """
import os, psutil, subprocess, sys, threading, time
from gateway.session_managed_worker import _spawn_guardian, ManagedWorker, WORKER_POPEN
from hermes_cli.kanban_db_dispatch import reap_worker_zombies
guardian = ("import os,sys,psutil; from agent.managed_worker import guardian; "
            "sys.exit(guardian(os.getppid(),psutil.Process(os.getppid()).create_time(),"
            "[sys.executable,'-c',sys.argv[1]],int(sys.argv[2])))")
payload = "import os; print(os.getpid(),flush=True)"
process = _spawn_guardian([sys.executable,'-c',guardian,payload], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,**WORKER_POPEN)
worker = ManagedWorker(process)
done = threading.Event()
reaped = []
ticks = []
def sweep():
    while not done.wait(.001):
        ticks.append(1)
        reaped.extend(reap_worker_zombies())
thread = threading.Thread(target=sweep)
thread.start()
try:
    process._guardian_witness.sendall(b'G'+process._guardian_nonce)
    pid = int(process.stdout.readline())
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
        try:
            if psutil.Process(pid).status()==psutil.STATUS_ZOMBIE:
                break
        except psutil.NoSuchProcess:
            raise AssertionError('worker reaped before proof')
        time.sleep(.01)
    else:
        raise AssertionError('worker not observed as zombie')
    assert psutil.Process(pid).ppid()==process.pid
    assert ticks and pid not in reaped
    before = len(ticks)
    worker.close()
    assert worker.group_retirement=='GROUP_CLEAN'
    assert len(ticks)>before and pid not in reaped
finally:
    done.set(); thread.join(timeout=3)
    if process.poll() is None:
        process.kill()
    process.wait(timeout=3)
"""
    completed = subprocess.run([sys.executable, '-c', program], capture_output=True, text=True, timeout=20, check=False)
    assert completed.returncode == 0, completed.stderr


def test_guardian_alone_skips_term_grace(monkeypatch):
    import signal
    from types import SimpleNamespace
    from agent import managed_worker as mw
    snapshots = iter([(frozenset({123}), {123}), (frozenset({123}), set()), (frozenset({123}), set())])
    signals, sleeps = [], []
    child = SimpleNamespace(pid=123, wait=lambda **_kw: 0)
    monkeypatch.setattr(mw, '_guardian_members', lambda _pid: next(snapshots))
    monkeypatch.setattr(os, 'killpg', lambda *args: signals.append(args))
    monkeypatch.setattr(time, 'sleep', lambda seconds: sleeps.append(seconds))
    assert mw._guardian_retire(child)
    assert signals == [(123, signal.SIGKILL)]
    assert 2 not in sleeps
