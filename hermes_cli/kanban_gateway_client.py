"""Grant-bound local attachment for a dispatcher-owned No-Cron Kanban worker."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import time


@asynccontextmanager
async def connect_kanban_owner(params, board_db):
    from websockets.asyncio.client import connect
    from gateway.kanban_attach_identity import validate_submitter
    from hermes_cli.gateway_client import (
        GATEWAY_WS_PROTOCOL, GatewayClient, GatewayClientError, _session_ticket, gateway_ws_target,
    )
    from hermes_cli.gateway_runtime import discover_gateway_endpoint
    from hermes_cli.version_info import get_code_identity
    from hermes_constants import get_hermes_home

    if os.environ.get("HERMES_TUI_GATEWAY_URL"):
        raise GatewayClientError("Kanban requires a local No-Cron owner")
    home = await asyncio.to_thread(Path(get_hermes_home()).resolve)
    board_path = await asyncio.to_thread(Path(board_db).resolve, strict=True)
    claim = {**params, "db": str(board_path)}
    # The worker can start before the dispatcher commits its PID booking.
    deadline = time.monotonic() + 5
    while True:
        try:
            await asyncio.to_thread(validate_submitter, claim, peer_pid=os.getpid(), profile_home=str(home))
            break
        except PermissionError as exc:
            if time.monotonic() >= deadline:
                raise GatewayClientError("Kanban submitter identity was not booked") from exc
            await asyncio.sleep(.05)
    observed = await asyncio.to_thread(discover_gateway_endpoint, home)
    endpoint = observed.endpoint
    sha = (await asyncio.to_thread(get_code_identity)).get("sha")
    if (observed.state != "ready" or endpoint is None or endpoint.profile_id != str(home)
            or endpoint.control_home is not None or endpoint.code_sha != sha or not sha
            or not endpoint.instance_id or not endpoint.launch_id
            or not {"no-cron-v1", "session-authority-v1"} <= set(endpoint.capabilities)):
        raise GatewayClientError("No-Cron Owner identity mismatch")
    ticket = await asyncio.to_thread(_session_ticket, home, endpoint,
                                     purpose="kanban-worker", kanban_claim=claim)
    url, protocols = gateway_ws_target(endpoint, ticket)
    try:
        async with connect(url, subprotocols=protocols, open_timeout=10,
                           max_size=8 * 1024 * 1024, proxy=None) as ws:
            if ws.subprotocol != GATEWAY_WS_PROTOCOL:
                raise GatewayClientError("Gateway protocol mismatch")
            async with GatewayClient(ws) as client:
                yield client
    except (OSError, TimeoutError) as exc:
        raise GatewayClientError("Kanban Owner connection failed") from exc


@asynccontextmanager
async def connect_kanban_recovery(home, endpoint, claim):
    """Attach to an already-discovered local Owner for one bound receipt only."""
    from websockets.asyncio.client import connect
    from hermes_cli.gateway_client import (
        GATEWAY_WS_PROTOCOL, GatewayClient, GatewayClientError, _session_ticket, gateway_ws_target,
    )
    from hermes_cli.version_info import get_code_identity
    from urllib.parse import urlsplit
    import ipaddress

    home = await asyncio.to_thread(Path(home).resolve, strict=True)
    sha = (await asyncio.to_thread(get_code_identity)).get('sha')
    try:
        origin = urlsplit(endpoint.api_origin)
        local_origin = (origin.scheme == 'http' and origin.hostname is not None
                        and ipaddress.ip_address(origin.hostname).is_loopback
                        and origin.username is None and origin.password is None)
    except (AttributeError, ValueError):
        local_origin = False
    if (os.environ.get('HERMES_TUI_GATEWAY_URL') or endpoint.profile_id != str(home)
            or not local_origin
            or endpoint.control_home is not None or not sha or endpoint.code_sha != sha
            or not endpoint.instance_id or not endpoint.launch_id
            or type(endpoint.authority_epoch) is not int or endpoint.authority_epoch <= 0
            or not {'no-cron-v1', 'session-authority-v1'} <= set(endpoint.capabilities)):
        raise GatewayClientError('No-Cron recovery Owner identity mismatch')
    ticket = await asyncio.to_thread(_session_ticket, home, endpoint,
                                     purpose='kanban-recovery', kanban_claim=claim)
    url, protocols = gateway_ws_target(endpoint, ticket)
    try:
        async with connect(url, subprotocols=protocols, open_timeout=10,
                           max_size=8 * 1024 * 1024, proxy=None) as ws:
            if ws.subprotocol != GATEWAY_WS_PROTOCOL:
                raise GatewayClientError('Gateway protocol mismatch')
            async with GatewayClient(ws) as client:
                yield client
    except (OSError, TimeoutError) as exc:
        raise GatewayClientError('Kanban recovery connection failed') from exc
