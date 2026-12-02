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

from gateway.session_managed_worker import WORKER_POPEN, ManagedExecutionUnknown, ManagedWorker, _GuardianPopen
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
def test_close_after_reaped_leader_reaps_its_remaining_child():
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
        assert os.getpgid(worker) == process.pid
        assert os.getpgid(child) == process.pid
        os.kill(worker, 9)
        wait_until(lambda: _gone(worker), timeout=5, what='fake worker exit')
        assert process.poll() is None
        supervisor.close()
        assert supervisor.group_retirement == 'GROUP_CLEAN'
        wait_until(lambda: _gone(child), timeout=5, what='child exit after the leader was reaped')
        assert process.poll() is not None
        supervisor.close()
    finally:
        if not _gone(child):
            os.kill(child, 9)
        if process.poll() is None:
            process.kill()
        process._guardian_proved = True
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
        process._guardian_proved = True
        process.wait(timeout=5)
        other.kill()
        other.wait(timeout=5)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.live_system_guard_bypass
def test_guardian_cleans_its_group_after_owner_dies(tmp_path):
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
             "b.close(); a.sendall(os.urandom(32))\n"
             "print(p.pid,flush=True)\n"
             "time.sleep(120)\n")
    process = subprocess.Popen([sys.executable, '-c', owner, guardian, worker, str(result)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    guardian_pid = int(process.stdout.readline())
    worker_pid = child_pid = None
    try:
        wait_until(result.is_file, timeout=10, what='fake worker start')
        worker_pid, child_pid = json.loads(result.read_text())
        assert os.getpgid(worker_pid) == guardian_pid == os.getpgid(child_pid)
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
        process._guardian_proved = True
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
        process._guardian_proved = True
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
        assert process._internal_poll() is None
        assert os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT).si_pid == process.pid
        with pytest.raises(ManagedExecutionUnknown, match='managed_guardian_identity_unknown'):
            supervisor.close()
        assert supervisor.group_retirement == 'UNKNOWN'
        with pytest.raises(ManagedExecutionUnknown, match='managed_guardian_identity_unknown'):
            supervisor.close()
        assert not _gone(child)
    finally:
        if not _gone(child):
            candidate = psutil.Process(child)
            if candidate.create_time() == identity:
                candidate.kill()
        if process.poll() is None:
            process.kill()
        process._guardian_proved = True
        process.wait(timeout=5)


def test_guardian_birth_mismatch_never_signals_group(monkeypatch):
    from types import SimpleNamespace
    from gateway import session_managed_worker as smw

    signals = []
    process = SimpleNamespace(pid=12345, _hermes_guardian=True, poll=lambda: None)
    monkeypatch.setattr(smw, '_darwin_proc_info', lambda _pid: SimpleNamespace(
        pid=12345, pgid=12345, sec=10, usec=0, status=2))
    supervisor = ManagedWorker(process)
    supervisor.guardian_identity = (12345, 12345, 9, 0)
    monkeypatch.setattr(smw, '_guardian_waitid', lambda _pid: None)
    monkeypatch.setattr(os, 'getsid', lambda pid: pid)
    monkeypatch.setattr(os, 'kill', lambda *args: signals.append(args))
    with pytest.raises(ManagedExecutionUnknown, match='managed_guardian_identity_unknown'):
        supervisor._request_guardian_shutdown()
    assert signals == []


def test_stopped_child_wait_observation_does_not_reap_exit(monkeypatch):
    from types import SimpleNamespace
    from gateway import session_managed_worker as smw
    calls = []
    def waitid(_kind, _pid, flags):
        calls.append(flags)
        return SimpleNamespace(si_code=os.CLD_STOPPED) if len(calls) == 1 else None
    monkeypatch.setattr(os, 'waitid', waitid)
    assert smw._guardian_waitid(12345) is None
    assert calls == [os.WEXITED | os.WNOHANG | os.WNOWAIT, os.WSTOPPED | os.WNOHANG,
                     os.WEXITED | os.WNOHANG | os.WNOWAIT]


def test_truncated_group_snapshot_fails_closed(monkeypatch):
    from gateway import session_managed_worker as smw
    class Lib:
        def proc_listpids(self, _type, _pid, _buffer, size):
            return size
    monkeypatch.setattr(smw.ctypes, 'CDLL', lambda *_a, **_kw: Lib())
    with pytest.raises(ManagedExecutionUnknown, match='snapshot_truncated'):
        smw._guardian_group_snapshot(12345)


def test_wrong_witness_cannot_produce_group_clean(monkeypatch):
    from types import SimpleNamespace
    from gateway import session_managed_worker as smw
    class Witness:
        def settimeout(self, _timeout):
            pass
        def recv(self, _size):
            return b'x' * 32
    process = SimpleNamespace(pid=12345, _hermes_guardian=True, _guardian_witness=Witness(),
                              _guardian_nonce=b'y' * 32)
    monkeypatch.setattr(smw, '_darwin_proc_info', lambda pid: SimpleNamespace(
        pid=pid, pgid=pid, sec=1, usec=2, status=2))
    monkeypatch.setattr(smw, '_guardian_waitid', lambda pid: SimpleNamespace(
        si_pid=pid, si_code=os.CLD_KILLED, si_status=9))
    monkeypatch.setattr(smw, '_guardian_group_snapshot', lambda _pid: pytest.fail('unverified witness'))
    with pytest.raises(ManagedExecutionUnknown, match='witness_unknown'):
        ManagedWorker(process)._prove_guardian_cleanup()


def test_missing_guardian_in_snapshot_cannot_produce_group_clean(monkeypatch):
    from types import SimpleNamespace
    from gateway import session_managed_worker as smw
    class Witness:
        def settimeout(self, _timeout):
            pass
        def recv(self, _size):
            return b'x' * 32
    process = SimpleNamespace(pid=12345, _hermes_guardian=True, _guardian_witness=Witness(),
                              _guardian_nonce=b'x' * 32, wait=lambda **_kw: -9)
    monkeypatch.setattr(smw, '_darwin_proc_info', lambda pid: SimpleNamespace(
        pid=pid, pgid=pid, sec=1, usec=2, status=2))
    monkeypatch.setattr(smw, '_guardian_waitid', lambda pid: SimpleNamespace(
        si_pid=pid, si_code=os.CLD_KILLED, si_status=9))
    monkeypatch.setattr(smw, '_guardian_group_snapshot', lambda _pid: frozenset())
    with pytest.raises(ManagedExecutionUnknown, match='snapshot_unknown'):
        ManagedWorker(process)._prove_guardian_cleanup()
    assert not getattr(process, '_guardian_proved', False)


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
        process._guardian_proved = True
        process.wait(timeout=5)


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_guardian_handle_refuses_reap_until_group_proof():
    process = _fixture_guardian("print('finished',flush=True)")
    supervisor = ManagedWorker(process)
    try:
        assert process.stdout.readline().strip() == b'finished'
        assert process.poll() is None
        with pytest.raises(ManagedExecutionUnknown, match='reap_before_proof'):
            process.wait(timeout=0)
        supervisor.close()
        assert process.wait(timeout=1) == -9
    finally:
        if process.poll() is None:
            process.kill()
        process._guardian_proved = True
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
        await asyncio.wait_for(asyncio.to_thread(wait_until, lambda: getattr(process, '_guardian_proved', False),
                                                10, .01, 'late guardian cleanup'), 12)
    try:
        asyncio.run(run())
        assert process.wait(timeout=1) == -9
    finally:
        release.set()
        if process.poll() is None:
            process.kill()
        process._guardian_proved = True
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
        process._guardian_proved = True
        process.wait(timeout=5)


@pytest.mark.platforms("macos")
@pytest.mark.live_system_guard_bypass
def test_killed_after_witness_with_live_group_is_unknown():
    owner, child_socket = socket.socketpair()
    nonce = os.urandom(32)
    program = ("import socket,subprocess,sys,time\n"
               "s=socket.socket(fileno=int(sys.argv[1])); n=s.recv(32)\n"
               "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'],"
               "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
               "s.sendall(n); print(p.pid,flush=True); time.sleep(120)\n")
    process = _GuardianPopen([sys.executable, '-c', program, str(child_socket.fileno())],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             pass_fds=(child_socket.fileno(),), **WORKER_POPEN)
    process._hermes_guardian = True
    process._guardian_witness = owner
    process._guardian_nonce = nonce
    child_socket.close()
    owner.sendall(nonce)
    supervisor = ManagedWorker(process)
    child = int(process.stdout.readline())
    identity = psutil.Process(child).create_time()
    try:
        supervisor._request_guardian_shutdown = process.kill
        with pytest.raises(ManagedExecutionUnknown, match='group_unknown'):
            supervisor.close()
        assert supervisor.group_retirement == 'UNKNOWN' and not _gone(child)
    finally:
        if not _gone(child):
            candidate = psutil.Process(child)
            if candidate.create_time() == identity:
                candidate.kill()
        if process.poll() is None:
            process.kill()
        process._guardian_proved = True
        process.wait(timeout=5)
