"""Admission-owned production exec; observers never own the worker lifetime."""
import asyncio
import ctypes
import errno
from contextlib import contextmanager, suppress
from collections import deque
from dataclasses import asdict, replace
from functools import partial
import json
import os
import queue
import signal
import socket
import threading
from types import SimpleNamespace
from pathlib import Path
import subprocess
import sys
import time

from agent.managed_worker import accept_result, encode_frame, read_frame
from gateway.session_worker_reservation import reserve_admission_worker
from hermes_state_runtime import RuntimeStoreError

# The interpreter only imports psutil before it introduces itself; a child silent this long
# is wedged (loader/stdio stall), not slow.
HELLO_SECONDS = 60
# After Stop the child interrupts its agent and emits its result; the owner terminates a
# child that has not acknowledged within this window instead of waiting on the pipe forever.
STOP_ACK_SECONDS = 30
# Own session (POSIX): a worker whose owner died kills its whole group (managed_worker
# _die_with_owner); on Windows it exits itself.
WORKER_POPEN = {'start_new_session': True, 'close_fds': True}


class ManagedExecutionUnknown(RuntimeError):
    """The committed unknown verdict stops the FIFO without forging failed settlement."""


class _DarwinBSDInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint32) for name in (
        'flags', 'status', 'xstatus', 'pid', 'ppid', 'uid', 'gid', 'ruid', 'rgid', 'svuid', 'svgid', 'reserved')]
    _fields_ += [('comm', ctypes.c_char * 16), ('name', ctypes.c_char * 32)]
    _fields_ += [(name, ctypes.c_uint32) for name in ('nfiles', 'pgid', 'pjobc', 'tdev', 'tpgid')]
    _fields_ += [('nice', ctypes.c_int32), ('sec', ctypes.c_uint64), ('usec', ctypes.c_uint64)]


def _darwin_proc_info(pid):
    lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    info = _DarwinBSDInfo()
    ctypes.set_errno(0)
    size = lib.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))
    if size != ctypes.sizeof(info):
        raise OSError(ctypes.get_errno() or errno.EIO, 'proc_pidinfo failed')
    if info.pid != pid:
        raise OSError(errno.EIO, 'proc_pidinfo identity mismatch')
    return info


def _guardian_waitid(pid):
    """Observe a child without reaping; Darwin may report a stopped child first."""
    if not all(hasattr(os, name) for name in ('waitid', 'P_PID', 'WEXITED', 'WNOHANG', 'WNOWAIT')):
        raise ManagedExecutionUnknown('managed_guardian_wait_unsupported')
    for _ in range(4):
        try:
            result = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if result is None or result.si_code != os.CLD_STOPPED:
                return result
            os.waitid(os.P_PID, pid, os.WSTOPPED | os.WNOHANG)
        except OSError as exc:
            raise ManagedExecutionUnknown('managed_guardian_wait_unknown') from exc
    raise ManagedExecutionUnknown('managed_guardian_wait_unknown')


def _guardian_group_snapshot(pgid):
    try:
        lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    except OSError as exc:
        raise ManagedExecutionUnknown('managed_guardian_snapshot_unknown') from exc
    capacity = 128
    for _ in range(6):
        pids = (ctypes.c_int * capacity)()
        ctypes.set_errno(0)
        size = lib.proc_listpids(2, pgid, pids, ctypes.sizeof(pids))
        if size <= 0 or size % ctypes.sizeof(ctypes.c_int):
            raise ManagedExecutionUnknown('managed_guardian_snapshot_unknown')
        if size < ctypes.sizeof(pids):
            return frozenset(pid for pid in pids[:size // ctypes.sizeof(ctypes.c_int)] if pid)
        capacity *= 2
    raise ManagedExecutionUnknown('managed_guardian_snapshot_truncated')


class _GuardianPopen(subprocess.Popen):
    """Existing reservation code may poll; observe the guardian without reaping it."""
    def _internal_poll(self, *args, **kwargs):
        # Popen's finalizer and subprocess._cleanup bypass poll(). Keep an UNKNOWN child
        # pinned in subprocess's existing active list rather than silently reaping it.
        if getattr(self, '_hermes_guardian', False) and not getattr(self, '_guardian_reap_allowed', False):
            return None
        return super()._internal_poll(*args, **kwargs)

    def poll(self):
        if not getattr(self, '_hermes_guardian', False) or getattr(self, '_guardian_reap_allowed', False):
            return super().poll()
        result = _guardian_waitid(self.pid)
        if result is None:
            return None
        return -result.si_status if result.si_code == os.CLD_KILLED else result.si_status

    def wait(self, timeout=None):
        if getattr(self, '_hermes_guardian', False) and not getattr(self, '_guardian_reap_allowed', False):
            raise ManagedExecutionUnknown('managed_guardian_reap_before_proof')
        return super().wait(timeout=timeout)


def _guardian_read(witness, length):
    value = b''
    while len(value) < length:
        part = witness.recv(length - len(value))
        if not part:
            raise ManagedExecutionUnknown('managed_guardian_handshake_unknown')
        value += part
    return value


def _reap_observed_guardian(process, result):
    """Reap exactly the child observed by WNOWAIT; this does not establish GROUP_CLEAN."""
    if (result is None or result.si_pid != process.pid
            or result.si_code not in (os.CLD_EXITED, os.CLD_KILLED, os.CLD_DUMPED)):
        raise ManagedExecutionUnknown('managed_guardian_reap_unknown')
    process._guardian_reap_allowed = True
    try:
        return process.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ManagedExecutionUnknown('managed_guardian_reap_unknown') from exc


def _spawn_guardian(*args, **kwargs):
    """Acquire a ready guardian, with its worker held until the owner adopts it."""
    if not all(hasattr(os, name) for name in ('waitid', 'P_PID', 'WEXITED', 'WNOHANG', 'WNOWAIT')):
        raise ManagedExecutionUnknown('managed_guardian_wait_unsupported')
    owner, child = socket.socketpair()
    nonce = os.urandom(32)
    process = None
    try:
        process = _GuardianPopen([*args[0], str(child.fileno())], **kwargs, pass_fds=(child.fileno(),))
        process._hermes_guardian = True
        process._guardian_witness = owner
        process._guardian_nonce = nonce
        owner.settimeout(5)
        owner.sendall(nonce)
        if _guardian_read(owner, 33) != b'R' + nonce:
            raise ManagedExecutionUnknown('managed_guardian_handshake_unknown')
        info = _darwin_proc_info(process.pid)
        if (info.pid != process.pid or info.pgid != process.pid or info.status not in (2, 3)
                or os.getsid(process.pid) != process.pid or _guardian_waitid(process.pid) is not None):
            raise ManagedExecutionUnknown('managed_guardian_identity_unknown')
        process._guardian_identity = (info.pid, info.pgid, info.sec, info.usec)
        owner.settimeout(None)
        return process
    except BaseException:
        # No GO was sent, so no worker can exist. The unreaped direct-child PID
        # pins the target while the partial guardian is killed and observed.
        try:
            if process is not None:
                if _guardian_waitid(process.pid) is None:
                    process.kill()
                deadline = time.monotonic() + 5
                result = _guardian_waitid(process.pid)
                while result is None and time.monotonic() < deadline:
                    time.sleep(.02)
                    result = _guardian_waitid(process.pid)
                _reap_observed_guardian(process, result)
        finally:
            if process is not None:
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
            owner.close()
        raise
    finally:
        child.close()


def _spawn_managed_process(*args, **kwargs):
    if sys.platform == 'darwin':
        return _spawn_guardian(*args, **kwargs)
    return subprocess.Popen(*args, **kwargs)


def managed_policy(authority, ref):
    """Bypass (safe / config-only) sessions always execute out of process; other local
    sessions only under the explicit custom-provider opt-in.

    The frozen creation snapshot, not current profile config, chooses execution.
    """
    from gateway.session_kanban import check_board_execution
    check_board_execution(authority, ref)
    from gateway.session_policy import policy_for_source
    policy = policy_for_source(authority.runner, authority.sessions[ref.session_id].source)
    if policy is None:
        return None
    check_board_execution(authority, ref, policy=policy)
    if policy.ignore_user_config or policy.kanban_json is not None:
        return policy
    if policy.config().get('gateway', {}).get('managed_workers') is not True:
        return None
    request = json.loads(policy.request_json)
    if policy.platform != 'cli' or request.get('provider') != 'custom' or not request.get('base_url'):
        raise RuntimeStoreError('unsupported_managed_policy')
    return policy


def _bootstrap(authority, ref, row, policy, scope, text=None):
    from gateway.session_ingress import row_turn_author
    from gateway.session_policy import launch_key
    from gateway.session_policy_credentials import recover_config_secrets
    terminal = json.loads(policy.terminal_json)
    if policy.config_secret_ref:
        for path, value in recover_config_secrets(authority, policy).items():
            if path[0] is None:
                terminal[path[1]] = value
    live = authority.sessions[ref.session_id]
    # This turn's facts ride the per-turn hydrated request (the bootstrap field set is closed):
    # the admission's one-shot flags, the route's YOLO as of now (never the frozen launch flag) and
    # the committed surface (HUD / live voice / voice turn) when admission recorded one.
    request = dict(json.loads(policy.request_json), turn_v1={
        'finite': row['payload'].get('finite', False), 'unattended': row['payload'].get('unattended') is True,
        'yolo': _session_yolo(authority, live.route, policy),
        **({'surface_v1': row['payload']['surface_v1']} if row['payload'].get('surface_v1') else {}),
        **({'display_v1': row['payload']['display_v1']} if row['payload'].get('display_v1') else {})})
    from gateway.session_worker_construct import construct_inputs
    request['construct_v1'] = construct_inputs(authority, policy, live.source.chat_id)
    hydrated = replace(policy, config_json=json.dumps(_worker_config(authority, policy)), request_json=json.dumps(request),
                       terminal_json=json.dumps(terminal), credential_ref=None, config_secret_ref=None)
    return {'version': 1, 'home': authority.profile_id, 'scope': scope,
            'policy': asdict(hydrated), 'api_key': launch_key(authority, policy),
            'text': row['payload']['text'] if text is None else text, 'route': live.route,
            **({'attachments_v1': row['payload']['attachments_v1']} if 'attachments_v1' in row['payload'] else {}),
            'user_id': live.source.user_id, 'chat_id': live.source.chat_id,
            'turn_author': row_turn_author(policy, row),
            'safe_mode': policy.safe_mode, 'ignore_user_config': policy.ignore_user_config}


def _worker_config(authority, policy):
    """The frozen session config the child binds as its only config (``bind_worker_policy``).
    ``command_allowlist`` is approval state rather than launch policy: an ``always`` grant an
    earlier worker of an ordinary session persisted, or one the operator removed by hand, comes
    from the live profile file, as it did before the child's config was frozen. Bypass sessions
    never read the profile."""
    config = policy.config(authority)
    home = Path(str(authority.profile_id))
    if policy.ignore_user_config or not home.is_absolute():
        return config
    from gateway.run import _load_gateway_config
    live = _load_gateway_config(home / 'config.yaml')
    config.pop('command_allowlist', None)
    if live.get('command_allowlist') is not None:
        config['command_allowlist'] = live['command_allowlist']
    return config


def _session_yolo(authority, route, policy):
    """The route's bypass as the in-process turn arms it on the owner, the one place a revocation
    is recorded: a ``--yolo`` launch seeded once per boundary, then the persisted ``/yolo`` copy."""
    from tools.approval import is_session_yolo_enabled
    from tools.approval_yolo import restore_gateway_yolo
    store = getattr(authority.runner, 'session_store', None)
    entry = store.lookup_by_session_key(route) if store is not None else None
    restore_gateway_yolo(route, getattr(entry, 'yolo', None), launch=bool(policy.yolo))
    return is_session_yolo_enabled(route)


@contextmanager
def worker_turn_scope(frame):
    """Child side of ``turn_v1``: bind what the in-process turn binds on the owner
    (execute_finite_admission, the route's YOLO, the committed surface), so ``chat -q``/``-z``
    never park a prompt, the session's current YOLO governs this child and a HUD / live-voice /
    voice turn reaches the model as it does in process. Frames without it bind nothing."""
    from gateway.session_finite import finite_turn_scope
    from gateway.session_display import display_turn_scope, restore_display
    from gateway.session_surface import restore_surface, surface_turn_scope
    turn = json.loads(frame['policy'].get('request_json') or '{}').get('turn_v1')
    if turn is None:
        yield
        return
    flags = {k: v for k, v in turn.items() if k not in ('surface_v1', 'display_v1')} if isinstance(turn, dict) else None
    if (flags is None or set(flags) != {'finite', 'unattended', 'yolo'}
            or any(type(v) is not bool for v in flags.values()) or (turn['unattended'] and not turn['finite'])):
        raise ValueError('invalid_managed_worker_bootstrap')
    try:
        surface = restore_surface(turn['surface_v1']) if 'surface_v1' in turn else None
        display = restore_display(turn['display_v1']) if 'display_v1' in turn else None
    except RuntimeStoreError as exc:
        raise ValueError('invalid_managed_worker_bootstrap') from exc
    if turn['yolo']:
        from tools.approval import enable_session_yolo
        enable_session_yolo(frame['route'])
    with finite_turn_scope(turn['finite'], turn['unattended']), surface_turn_scope(surface), \
            display_turn_scope(frame['scope']['execution_id'], display):
        yield


class ManagedWorker:
    def __init__(self, process):
        self.process = process
        self.guardian = bool(getattr(process, '_hermes_guardian', False))
        self.guardian_identity = getattr(process, '_guardian_identity', None)
        self.group_retirement = 'UNKNOWN'
        if self.guardian and self.guardian_identity is None:
            try:
                info = _darwin_proc_info(process.pid)
                if info.pgid == process.pid and info.status in (2, 3):
                    self.guardian_identity = (info.pid, info.pgid, info.sec, info.usec)
            except OSError:
                pass
        self._close_lock = threading.Lock()
        self._closed_once = False
        self._close_error = None
        # Verified interpreter behind the handle (a launcher trampoline may sit between).
        self.worker = None
        self.write_lock = threading.Lock()
        self.commands = queue.Queue(maxsize=16)
        self.closed = threading.Event()
        # Latched the moment Stop is admitted, before any pipe write: the owner's read loop
        # supervises it even while the child has not yet said hello or read its bootstrap.
        self.stop = asyncio.Event()
        # Monotonic instant of the FIRST Stop: one acknowledgment budget runs from here, never
        # renewed by the child's later output or by a repeated Stop.
        self.stopped_at = None
        self.writer = threading.Thread(target=self._write_controls, name='managed-control-writer', daemon=True)
        # One dedicated reader thread per worker (never the loop's shared default executor, which
        # parked pipe reads would exhaust). It reads one frame per demand, so the pipe keeps its
        # backpressure, and posts it here; a cancelled next_frame leaves the frame for the next.
        self.reader = None
        self._demand = threading.Semaphore(0)
        self._requested = False
        self._frames = deque()
        self._arrived = None
        self.stderr_drain = None
        # Exact secrets this worker was handed; the stderr sink scrubs them besides the patterns.
        self.secrets = []

    def _write_controls(self):
        try:
            while not self.closed.is_set():
                try:
                    frame = self.commands.get(timeout=.5)
                except queue.Empty:
                    continue
                self.send(frame)
        except (OSError, ValueError):
            self.closed.set()

    def _read_frames(self, loop):
        """Reader thread body. It owns ``stdout``: no other thread closes it under a blocked read."""
        try:
            while self._demand.acquire() and not self.closed.is_set():
                try:
                    item = read_frame(self.process.stdout)
                except (EOFError, ValueError, OSError, RecursionError) as exc:
                    item = exc  # EOF / invalid or oversized frame / closed pipe: the owner raises it
                try:
                    loop.call_soon_threadsafe(self._deliver, item)
                except RuntimeError:
                    return  # the owner loop has closed; nobody is left to read for
                if isinstance(item, Exception):
                    return
        finally:
            self.process.stdout.close()

    def _deliver(self, item):
        self._frames.append(item)
        self._arrived.set()

    def _take(self):
        item = self._frames[0]
        if isinstance(item, Exception):
            raise item  # stays queued: the reader has exited, every later read fails the same way
        self._frames.popleft()
        self._requested = False
        if not self._frames:
            self._arrived.clear()
        return item

    def drain_stderr(self, path):
        """Route the child's stderr (its tracebacks and redirected prints) into the profile's
        bounded, redacted, private log instead of discarding it."""
        from agent.memory_provider import spawn_context_thread
        from gateway.session_managed_worker_log import drain_worker_stderr
        self.stderr_drain = spawn_context_thread(drain_worker_stderr, name='managed-stderr-drain',
                                                 args=(self.process.stderr, path, self.process.pid, lambda: self.secrets))
        self.stderr_drain.start()

    def control(self, frame):
        if self.closed.is_set():
            raise RuntimeStoreError('managed_worker_lost')
        if frame == {'type': 'stop'}:
            if self.stopped_at is None:
                self.stopped_at = time.monotonic()
            self.stop.set()
        try:
            self.commands.put_nowait(frame)
        except queue.Full as exc:
            raise RuntimeStoreError('worker_control_backpressure') from exc

    def _stop_budget(self, ack):
        """Seconds left of the ``ack`` window that opened at the first Stop. Pure: only
        ``control`` stamps ``stopped_at``, so a read before any Stop (the hello) never starts
        the window a later Stop must receive in full."""
        return self.stopped_at + ack - time.monotonic()

    async def next_frame(self, timeout, ack):
        """Read one frame. A requested Stop bounds supervision to ``ack`` seconds TOTAL from the
        first Stop: a child that keeps emitting valid frames is escalated on the same deadline as a
        silent one, instead of leaving the turn started behind it."""
        if self.reader is None:
            self._arrived = asyncio.Event()
            from agent.memory_provider import spawn_context_thread
            self.reader = spawn_context_thread(self._read_frames, name='managed-frame-reader',
                                               args=(asyncio.get_running_loop(),))
            self.reader.start()
        if not self._frames and not self._requested:
            self._requested = True
            self._demand.release()
        arrived = asyncio.ensure_future(self._arrived.wait())
        stopper = asyncio.ensure_future(self.stop.wait())
        try:
            if not self._frames and not self.stop.is_set():
                await asyncio.wait({arrived, stopper}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not self._frames and not self.stop.is_set():
                    raise RuntimeStoreError('managed_worker_hello_timeout')
            if not self._frames:
                # Only a latched Stop gets here; its window runs from the first Stop.
                remaining = self._stop_budget(ack)
                if remaining > 0:
                    await asyncio.wait({arrived}, timeout=remaining)
            if not self._frames:
                raise RuntimeStoreError('managed_worker_stopped')
            return self._take()
        finally:
            stopper.cancel()
            arrived.cancel()

    def interrupt(self):
        self.control({'type': 'stop'})

    def respond(self, kind, prompt_id, value):
        self.control({'type': kind, 'prompt_id': prompt_id, 'value': value})

    def send(self, frame):
        with self.write_lock:
            self.process.stdin.write(encode_frame(frame))
            self.process.stdin.flush()

    def _signal_worker(self, kill):
        """Signal the verified interpreter, not only the handle: a launcher that exec-chained
        or exited leaves the real worker outside the Popen's reach."""
        import psutil
        if self.worker is None or self.worker[0] == self.process.pid:
            return
        try:
            proc = psutil.Process(self.worker[0])
            if proc.create_time() == self.worker[1]:
                (proc.kill if kill else proc.terminate)()
        except psutil.Error:
            pass

    def _signal_group(self, kill):
        """POSIX: signal the worker's whole process group (it leads one, WORKER_POPEN), so the tool
        children a killed worker never reaps with _die_with_owner go too. Only while the leader is
        unreaped and still leads its group; otherwise (Windows, gone) the handle alone."""
        if self.guardian:
            raise ManagedExecutionUnknown('managed_guardian_owner_group_signal_refused')
        if os.name != 'nt' and self.process.poll() is None:
            import signal
            try:
                if os.getpgid(self.process.pid) == self.process.pid:
                    os.killpg(self.process.pid, signal.SIGKILL if kill else signal.SIGTERM)  # windows-footgun: ok — POSIX only
                    return
            except (ProcessLookupError, PermissionError):
                pass
        (self.process.kill if kill else self.process.terminate)()

    def _request_guardian_shutdown(self):
        """Signal the owned guardian, which alone signals its own live process group."""
        try:
            info = _darwin_proc_info(self.process.pid)
            if (self.guardian_identity is None or _guardian_waitid(self.process.pid) is not None
                    or (info.pid, info.pgid, info.sec, info.usec) != self.guardian_identity
                    or info.status not in (2, 3)
                    or os.getsid(self.process.pid) != self.process.pid):
                raise ManagedExecutionUnknown('managed_guardian_identity_unknown')
            os.kill(self.process.pid, signal.SIGUSR1)  # windows-footgun: ok — guardian is Darwin-only
        except (OSError, ChildProcessError) as exc:
            raise ManagedExecutionUnknown('managed_guardian_identity_unknown') from exc

    def _prove_guardian_cleanup(self):
        deadline = time.monotonic() + 8
        result = None
        while time.monotonic() < deadline:
            result = _guardian_waitid(self.process.pid)
            if result is not None:
                break
            time.sleep(.02)
        if (result is None or result.si_pid != self.process.pid or result.si_code != os.CLD_KILLED
                or result.si_status != signal.SIGKILL):  # windows-footgun: ok — guardian is Darwin-only
            raise ManagedExecutionUnknown('managed_guardian_exit_unknown')
        witness = getattr(self.process, '_guardian_witness', None)
        nonce = getattr(self.process, '_guardian_nonce', None)
        if witness is None or not isinstance(nonce, bytes) or len(nonce) != 32:
            raise ManagedExecutionUnknown('managed_guardian_witness_unknown')
        try:
            witness.settimeout(1)
            value = b''
            while len(value) < len(nonce):
                part = witness.recv(len(nonce) - len(value))
                if not part:
                    break
                value += part
        except (OSError, ValueError, AttributeError) as exc:
            raise ManagedExecutionUnknown('managed_guardian_witness_unknown') from exc
        if value != nonce:
            raise ManagedExecutionUnknown('managed_guardian_witness_unknown')
        previous = None
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            members = _guardian_group_snapshot(self.process.pid)
            if self.process.pid not in members:
                raise ManagedExecutionUnknown('managed_guardian_snapshot_unknown')
            live = False
            for pid in members - {self.process.pid}:
                try:
                    info = _darwin_proc_info(pid)
                except OSError as exc:
                    if exc.errno == errno.ESRCH:
                        continue
                    raise ManagedExecutionUnknown('managed_guardian_snapshot_unknown') from exc
                if info.pgid != self.process.pid:
                    previous = None
                    live = True
                    break
                live = True
            if not live and previous == members:
                status = _reap_observed_guardian(self.process, result)
                if status != -signal.SIGKILL:  # windows-footgun: ok — guardian is Darwin-only
                    raise ManagedExecutionUnknown('managed_guardian_reap_unknown')
                self.process._guardian_proved = True
                self.group_retirement = 'GROUP_CLEAN'
                return
            previous = members
            time.sleep(.02)
        raise ManagedExecutionUnknown('managed_guardian_group_unknown')

    def close(self):
        with self._close_lock:
            if self._closed_once:
                if self._close_error is not None:
                    raise self._close_error
                return
            self._closed_once = True
            try:
                return self._close()
            except Exception as exc:
                self._close_error = exc
                raise

    def _close(self):
        self.closed.set()
        self._demand.release()  # a reader parked between frames exits; one mid-read ends at EOF
        if self.guardian:
            try:
                self._request_guardian_shutdown()
                self._prove_guardian_cleanup()
            finally:
                try:
                    # A dead guardian can be reaped even if physical group proof failed.
                    # WNOWAIT first pins the direct child; UNKNOWN remains UNKNOWN.
                    if not getattr(self.process, '_guardian_reap_allowed', False):
                        result = _guardian_waitid(self.process.pid)
                        if result is not None:
                            _reap_observed_guardian(self.process, result)
                finally:
                    try:
                        witness = getattr(self.process, '_guardian_witness', None)
                        if witness is not None:
                            witness.close()
                    finally:
                        try:
                            self._close_pipes()
                        except (OSError, ValueError) as exc:
                            raise ManagedExecutionUnknown('managed_guardian_pipe_unknown') from exc
            return
        if self.process.poll() is None:
            self._signal_worker(kill=False)
            self._signal_group(kill=False)
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._signal_worker(kill=True)
            self._signal_group(kill=True)
            # Still unreaped after SIGKILL (a launcher's handle): the teardown below must still run.
            with suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=5)
        else:
            self._signal_worker(kill=True)
        self._close_pipes()

    def _close_pipes(self):
        try:
            if self.writer.ident is not None:
                self.writer.join(timeout=5)
        finally:
            try:
                self.process.stdin.close()
            finally:
                try:
                    if self.reader is None:
                        self.process.stdout.close()
                    else:
                        self.reader.join(timeout=5)
                finally:
                    if self.stderr_drain is not None:
                        self.stderr_drain.join(timeout=5)
                    elif self.process.stderr is not None:
                        self.process.stderr.close()


def interrupt_managed(authority, actor, ref, generation):
    worker = getattr(authority, '_managed_workers', {}).get(ref.session_id)
    if worker is None:
        return False
    authority.authorize(actor, ref, 'session:control')
    authority.check_approval_generation(ref.session_id, generation)
    worker.control({'type': 'stop'})
    return True


def _prompt_frame(authority, ref, row, worker, frame):
    live = authority.sessions[ref.session_id]
    controls = live.controls
    kind = frame.get('type')
    if kind == 'prompt_settled' and set(frame) == {'type', 'prompt_id'}:
        prompt_id = frame['prompt_id']
        controls.remote_responders.pop(prompt_id, None)
        saved = controls.pending.pop(prompt_id, None)
        if saved:
            live.event_stream.publish(ref.session_id, {'prompt_id': prompt_id,
                'execution_generation': row['generation']}, event_type=saved[1]['kind'] + '.settled')
        return True
    if kind not in {'approval', 'clarify'}:
        return False
    if len(controls.remote_responders) >= 16:
        raise RuntimeStoreError('worker_control_backpressure')
    if kind == 'approval':
        fields = {'request_id', 'command', 'description', 'allow_session', 'allow_permanent', 'smart_denied', 'edit'}
        data = frame.get('data')
        if set(frame) != {'type', 'data'} or not isinstance(data, dict) or set(data) - fields:
            raise RuntimeStoreError('invalid_worker_frame')
        prompt_id = data.get('request_id')
    else:
        if (set(frame) != {'type', 'prompt_id', 'question', 'choices', 'multi_select'}
                or not isinstance(frame['question'], str) or not isinstance(frame['choices'], list)
                or any(not isinstance(c, str) for c in frame['choices']) or type(frame['multi_select']) is not bool):
            raise RuntimeStoreError('invalid_worker_frame')
        prompt_id = frame['prompt_id']
    if not isinstance(prompt_id, str) or not prompt_id or prompt_id in controls.pending:
        raise RuntimeStoreError('invalid_worker_frame')
    controls.remote_responders[prompt_id] = worker.respond
    if kind == 'approval':
        authority.register_approval(ref.session_id, row['generation'], live.route, data)
    else:
        entry = SimpleNamespace(clarify_id=prompt_id, question=frame['question'], choices=frame['choices'],
                                multi_select=frame['multi_select'], event=threading.Event())
        authority.register_clarify(ref.session_id, row['generation'], entry)
    return True


def _worker_env(authority):
    """Child env for the OWNING profile under multiplex: its HERMES_HOME plus its ``.env``
    secrets over a scrubbed base, never the launch profile's process environment (the same
    rule MCP stdio children and shell hooks follow) — except for the launch profile's own
    worker, whose scope legitimately includes its frozen launch env. Single-profile gateways
    inherit the process env byte-for-byte, exactly as before."""
    from pathlib import Path
    from agent.secret_scope import is_multiplex_active
    from tools.environments.local import _is_routed_home
    home = Path(str(authority.profile_id))
    if not home.is_absolute():
        return None
    # Keyed on the worker's OWNING profile, not only the process-wide multiplex flag: a worker for
    # another profile must never inherit the launch environ even when that flag reads False.
    routed = _is_routed_home(home)
    if not routed and not is_multiplex_active():
        return None
    from agent.secret_scope import build_profile_secret_scope
    from tools.environments.local import _scrub_credentials, build_subprocess_env, strip_launch_profile_env
    # The scrub removes credentials, not settings: the launch profile's TERMINAL_* policy and
    # its ``.env`` settings would otherwise reach the secondary's worker (cron/kanban rule).
    # Strip the RAW environ before the constructor injects this turn's own session/bridge context:
    # a launch ``.env`` name (HERMES_SESSION_ID...) must not erase a value derived for this turn.
    env = build_subprocess_env(base=strip_launch_profile_env(os.environ.copy(), home), scrub_secrets=True)
    secrets = build_profile_secret_scope(home)
    if routed:
        # Same rule as served_profile_child_env: env_passthrough / first-party carve-outs must not
        # forward launch-process provider credentials that no .env or source snapshot recorded.
        _scrub_credentials(env, inherit_credentials=False)
    else:
        secrets = {**_launch_env_only_credentials(home, env), **secrets}
    env.update({k: v for k, v in secrets.items() if v is not None})
    env['HERMES_HOME'] = str(home)
    from hermes_constants import apply_subprocess_home_env
    apply_subprocess_home_env(env)
    return env


def _launch_env_only_credentials(home, env):
    """Credentials the LAUNCH profile's owner resolves from its frozen launch env
    (``launch_secret_scope``: systemd ``Environment=`` / ``op run`` keys with no ``.env`` line) that
    the scrub removed from *env* — the same mapping the owner's own ``get_secret`` reads for this
    profile. Credential names only: non-credential names the constructor removed on purpose
    (unbound session context, venv markers) stay removed, and Hermes-internal secrets
    (``AUXILIARY_*_API_KEY``, relay auth) never reach a child. Only the launch home's worker calls
    this; a routed home's worker sees its own files only."""
    from tools.environments.local import _scrub_credentials
    from tools.environments.local_env_policy import _is_hermes_internal_secret
    from tui_gateway.launch_profile_policy import launch_secret_scope
    missing = {k: v for k, v in launch_secret_scope(home).items()
               if k not in env and not _is_hermes_internal_secret(k)}
    plain = _scrub_credentials(dict(missing), inherit_credentials=False)
    return {k: v for k, v in missing.items() if k not in plain}


def _interrupted_before_bootstrap(authority, row):
    authority.pending_results[row['admission_id']] = {
        'result': {'final_response': '', 'interrupted': True}, 'usage': {}}
    return ''


async def execute_managed(authority, ref, row, policy):
    from gateway.session_kanban import check_board_execution
    check_board_execution(authority, ref, policy=policy)
    from gateway.run_turn_progress import publish_worker_tool_event
    # This route never passes the inbound prepare step, so the worker would read ``@`` tokens as typed.
    from gateway.session_context_refs import managed_turn_text, refused_turn_result
    text, refusal = await managed_turn_text(authority, row, policy)
    if refusal is not None:
        authority.pending_results[row['admission_id']] = {'result': refused_turn_result(row, refusal), 'usage': {}}
        return refusal
    try:
        env = await asyncio.to_thread(_worker_env, authority)
        cwd = (await asyncio.to_thread(Path(__file__).resolve)).parents[1]
        from gateway.session_worker_spawn import acquire_process
        from gateway.session_managed_worker_log import worker_log_path
        log_path = worker_log_path(authority.profile_id)
        def spawn(*args, **kwargs):
            # This callback runs in the acquisition thread, after all asynchronous preparation.
            check_board_execution(authority, ref, policy=policy)
            return _spawn_managed_process(*args, **kwargs)
        command = [sys.executable, '-m', 'agent.managed_worker']
        if sys.platform == 'darwin':
            import psutil
            command += ['--guardian', str(os.getpid()), str(psutil.Process().create_time())]
        process = await acquire_process(spawn, command,
            cwd=cwd, stdin=subprocess.PIPE, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if log_path is None else subprocess.PIPE, **WORKER_POPEN)
    except asyncio.CancelledError:
        # acquire_process owns late-child cleanup; no bootstrap or reservation was sent.
        return _interrupted_before_bootstrap(authority, row)
    worker = ManagedWorker(process)
    workers = getattr(authority, '_managed_workers', None)
    if workers is None:
        workers = authority._managed_workers = {}
    workers[ref.session_id] = worker
    # A Stop acknowledged during the env/spawn awaits found no worker and was latched for this
    # generation; consume it in the same step that makes the worker reachable to interrupt_managed.
    accepted = usage = None
    scope = None
    lost_recorded = False
    logically_finished = False
    try:
        if log_path is not None:
            worker.drain_stderr(log_path)
        authority.adopt_agent(ref.session_id, row['generation'], worker)
        if worker.guardian:
            # The ready guardian cannot launch its worker until the owner has
            # registered and adopted it, including any already-latched Stop.
            if worker.stop.is_set():
                raise RuntimeStoreError('managed_worker_stopped')
            await asyncio.to_thread(process._guardian_witness.sendall, b'G' + process._guardian_nonce)
        # The interpreter behind the handle introduces itself first; the owner verifies that
        # identity (alive, same birth, descends from the handle) before reserving for it.
        hello = await worker.next_frame(HELLO_SECONDS, ack=0)
        if worker.stop.is_set():
            # Stopped before the child could receive controls: hello raced the latch; never bootstrap.
            raise RuntimeStoreError('managed_worker_stopped')
        # psutil + BEGIN IMMEDIATE: off-loop and retirement-tracked, like admission and claim.
        from gateway.session_runtime_workers import tracked_write
        scope = await tracked_write(authority, partial(reserve_admission_worker, authority,
                    admission_id=row['admission_id'], process=process, principal_id=row['principal_id'], hello=hello))
        worker.worker = (scope['pid'], scope['birth'])
        # The child reads nothing else until the exact reservation has committed.
        frame = await asyncio.to_thread(_bootstrap, authority, ref, row, policy, scope, text)
        worker.secrets.extend(v for v in (frame['api_key'], scope['secret']) if isinstance(v, str) and v)
        await asyncio.to_thread(worker.send, frame)
        worker.writer.start()
        while True:
            frame = await worker.next_frame(None, ack=STOP_ACK_SECONDS)
            # The claim's execution stamp, not a ledger read per frame (publish_execution fences the same way).
            if authority.executing.get(ref.session_id) != row['generation']:
                raise RuntimeStoreError('stale_generation')
            with authority.sessions[ref.session_id].event_stream.lock:
                if _prompt_frame(authority, ref, row, worker, frame):
                    continue
            if frame == {'type': 'error', 'reason': 'managed_worker_failed'}:
                raise RuntimeStoreError('managed_worker_failed')
            kind = frame.get('type')
            if kind == 'ready' and set(frame) == {'type', 'pid'} and frame['pid'] == scope['pid']:
                continue
            if kind == 'delta' and set(frame) == {'type', 'text'} and isinstance(frame['text'], str):
                authority.publish_execution(ref.session_id, row['generation'], 'message.delta', {'text': frame['text']})
                continue
            if publish_worker_tool_event(authority, ref.session_id, row['generation'], frame):
                continue
            if kind == 'result' and set(frame) == {'type', 'result'} and accepted is None:
                try:
                    accepted, usage = accept_result(frame['result'])
                except ValueError as exc:
                    raise RuntimeStoreError('invalid_worker_result') from exc
                authority.sessions[ref.session_id].controls.snapshot(ref.session_id, None)
                await asyncio.to_thread(worker.send, {'type': 'finish'})
                continue
            if frame == {'type': 'finished'} and accepted is not None:
                # 'finished' follows the worker's durable execution.finish: the turn is complete.
                # A slow or non-zero interpreter exit after it is close()'s cleanup, not a loss.
                if not worker.guardian:
                    with suppress(subprocess.TimeoutExpired):
                        await asyncio.to_thread(process.wait, 10)
                # Like in-process execution, settlement belongs to the drain's stream lock.
                authority.pending_results[row['admission_id']] = {'result': accepted, 'usage': usage}
                logically_finished = True
                return accepted['final_response']
            raise RuntimeStoreError('invalid_worker_frame')
    except (Exception, asyncio.CancelledError) as exc:
        import logging
        logging.getLogger(__name__).warning('Managed worker lost: %s',
            exc.reason if isinstance(exc, RuntimeStoreError) else type(exc).__name__)
        if scope is None:
            if isinstance(exc, asyncio.CancelledError) or (
                    isinstance(exc, RuntimeStoreError) and exc.reason == 'managed_worker_stopped'):
                # Stopped before the child ever received its bootstrap: nothing executed, so
                # this settles like an ordinary interrupted turn (the finally kills the child).
                return _interrupted_before_bootstrap(authority, row)
            raise
        from gateway.session_worker_reservation import lose_admission_worker
        from gateway.session_runtime_workers import tracked_write
        await tracked_write(authority, partial(lose_admission_worker, authority, row, scope))
        lost_recorded = True
        live = authority.sessions[ref.session_id]
        with live.event_stream.lock:
            live.controls.snapshot(ref.session_id, None)
            authority._publish_pending(ref)
            live.event_stream.publish(ref.session_id, {'text': 'Worker execution is unknown.',
                'content': 'Worker execution is unknown.', 'admission_id': row['admission_id'], 'outcome': 'unknown',
                'status': 'error'})  # the message.complete TurnStatus: never painted as a normal finish
        waiter = authority.waiters.pop(row['admission_id'], None)
        if waiter is not None and not waiter.done():
            waiter.set_result('Worker execution is unknown.')
        # Stop this drain without its ordinary Exception→failed settlement. The
        # committed unknown row deliberately pauses every accepted follower.
        raise ManagedExecutionUnknown('managed_worker_unknown') from exc
    finally:
        try:
            try:
                await asyncio.to_thread(worker.close)
            except (ManagedExecutionUnknown, OSError, ValueError):
                if logically_finished or (scope is None and row['admission_id'] in authority.pending_results):
                    import logging
                    logging.getLogger(__name__).warning('Managed worker physical cleanup is unknown')
                else:
                    if scope is not None and not lost_recorded:
                        from gateway.session_worker_reservation import lose_admission_worker
                        from gateway.session_runtime_workers import tracked_write
                        await tracked_write(authority, partial(lose_admission_worker, authority, row, scope))
                    raise
        finally:
            workers.pop(ref.session_id, None)
            live = authority.sessions.get(ref.session_id)
            if live is not None:
                with live.event_stream.lock:
                    if authority.adopted.get(ref.session_id) == (row['generation'], worker):
                        authority.adopted.pop(ref.session_id, None)
                    live.controls.snapshot(ref.session_id, None)
