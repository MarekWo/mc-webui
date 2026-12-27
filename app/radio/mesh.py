"""Coroutines that send one mesh request and wait for its reply (R15).

The only place outside app/radio/raw.py that names meshcore event types for
the probes: services build on these and stay free of meshcore imports. Each
coroutine checks the send reply (an ERROR is a RadioRejected, not a silent
timeout) and filters the reply it waits for, so a late answer to an earlier
request is not taken for this one. Cancelling the task (R15 cancel, or a
timeout in RadioService._call) stops the wait.
"""
import asyncio
import random
from typing import Dict, List, Optional

from meshcore.events import EventType

from app.radio.commands import RadioTimeout, check

#: our own radio never acknowledged the command: nothing is known to be on air
RADIO_SILENT = 'The radio did not answer the command'


def _sent(event):
    """check() for the send itself, so that a silent radio does not read as a
    silent mesh."""
    try:
        return check(event)
    except RadioTimeout:
        raise RadioTimeout(RADIO_SILENT) from None


async def trace(mc, path: Optional[str], flags: Optional[int] = None) -> Dict:
    """CMD_SEND_TRACE_PATH and the TRACE_DATA with its tag."""
    res = _sent(await mc.commands.send_trace(path=path, flags=flags))
    tag = int.from_bytes(res.payload['expected_ack'], byteorder='little')
    timeout = min(60.0, res.payload['suggested_timeout'] / 1000 * 1.2)
    ev = await mc.wait_for_event(EventType.TRACE_DATA, attribute_filters={'tag': tag},
                                 timeout=timeout)
    if ev is None or ev.type == EventType.ERROR:
        raise RadioTimeout(f'No trace reply within {timeout:.0f}s', timeout=timeout)
    return ev.payload


async def discover_nodes(mc, type_mask: int, quiet: float = 12.0, limit: float = 30.0) -> List[Dict]:
    """Zero-hop node discovery: replies carrying our tag until ``quiet``
    seconds pass without one, at most ``limit`` seconds in all.

    ``quiet`` is long because a node waits a random time before it answers, so
    that neighbours do not answer at once: up to 20 times the airtime of its
    answer times its ``txdelay`` (firmware simple_repeater/MyMesh.cpp,
    getRetransmitDelay(resp)*4, itself 0 to 5 times the airtime). At SF8 and
    62.5 kHz an answer came 9.0 s after the question; 5 s found nobody.
    """
    tag = random.randint(1, 0xFFFFFFFF)
    _sent(await mc.commands.send_node_discover_req(type_mask, tag=tag))
    tag_hex = tag.to_bytes(4, 'little').hex()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    results = []
    while True:
        left = deadline - loop.time()
        if left <= 0:
            break
        ev = await mc.wait_for_event(EventType.DISCOVER_RESPONSE, timeout=min(quiet, left))
        if ev is None or not hasattr(ev, 'payload'):
            break
        payload = ev.payload or {}
        if payload.get('tag') not in (None, tag, tag_hex):
            continue                                   # someone else's discovery
        results.append(payload)
    return results


async def discover_path(mc, contact, timeout: float = 0) -> Dict:
    """Path discovery to ``contact`` and the PATH_RESPONSE from that key."""
    res = _sent(await mc.commands.send_path_discovery(contact))
    suggested = (res.payload or {}).get('suggested_timeout', 0) / 800
    wait = max(timeout or suggested, 30.0) + 5
    prefix = (contact.get('public_key') or '')[:12]
    filters = {'pubkey_pre': prefix} if prefix else None
    ev = await mc.wait_for_event(EventType.PATH_RESPONSE, attribute_filters=filters, timeout=wait)
    if ev is None or ev.type == EventType.ERROR:
        raise RadioTimeout(f'No path response within {wait:.0f}s', timeout=wait)
    return ev.payload
