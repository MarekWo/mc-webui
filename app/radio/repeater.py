"""meshcore calls for remote repeater administration (stage 3, R8).

The repeater service (app/services/repeaters.py) may not import meshcore;
the coroutines that need EventType, and the table of binary requests, are
here.
"""
from app.radio.commands import failure_kind


async def login(mc, contact: dict, password: str) -> dict:
    """Send login and wait for a LOGIN_SUCCESS from this repeater (2.x result dict)."""
    from meshcore.events import EventType
    res = await mc.commands.send_login(contact, password)
    if res is None or getattr(res, 'type', None) == EventType.ERROR:
        detail = getattr(res, 'payload', None) if res is not None else 'no response from device'
        lost = res is None or failure_kind(res) == 'timeout'
        return {'success': False, 'error': f'Failed to send login: {detail}', 'lost': lost}
    timeout = 30.0
    payload = getattr(res, 'payload', None) or {}
    if isinstance(payload, dict) and 'suggested_timeout' in payload:
        timeout = payload['suggested_timeout'] / 800
    timeout = min(max(timeout, contact.get('timeout', 0) or 0, 15.0), 60.0)
    prefix = (contact.get('public_key') or '')[:12]
    event = await mc.wait_for_event(
        EventType.LOGIN_SUCCESS,
        attribute_filters={'pubkey_prefix': prefix},
        timeout=timeout,
    )
    if event is None:
        return {
            'success': False,
            'error': 'No response — repeater unreachable or wrong password',
            'timeout': True,
        }
    ev_payload = getattr(event, 'payload', None) or {}
    # permissions is the legacy byte (1 admin, 2 guest, 0 otherwise);
    # acl_permissions and server_timestamp come only from newer firmware
    # (companion v1.10+) and are None before that.
    return {
        'success': True,
        'is_admin': bool(ev_payload.get('is_admin')),
        'permissions': ev_payload.get('permissions'),
        'acl_permissions': ev_payload.get('acl_permissions'),
        'server_timestamp': ev_payload.get('server_timestamp'),
        # FIRMWARE_VER_LEVEL of the node (2 has request 0x07), same firmware age
        'fw_ver_level': ev_payload.get('fw_ver_level'),
        'name': contact.get('adv_name', ''),
    }


def _ct(contact):
    return contact.get('timeout', 0) or 0


class _OwnerInfoType:
    """REQ_TYPE_GET_OWNER_INFO (0x07, repeater FIRMWARE_VER_LEVEL >= 2).
    BinaryReqType has no OWNER_INFO before meshcore 2.3.20; send_binary_req
    reads only ``.value``, and the reader leaves an unknown type to the
    generic BINARY_RESPONSE."""
    value = 0x07


def owner_info_fields(data: bytes) -> dict:
    """``<version>\\n<name>\\n<owner info>``; the owner info may hold newlines,
    the reply is padded with NULs to the cipher's block size."""
    fields = data.decode('utf-8', 'ignore').rstrip('\x00').split('\n', 2)
    fields += [''] * (3 - len(fields))
    return {'firmware_version': fields[0], 'name': fields[1], 'owner': fields[2]}


async def req_owner_info(mc, contact: dict, timeout=0, min_timeout=0):
    """Firmware version, name and owner info, for any logged-in role; None
    with no answer. The library's own call where it has one (2.3.20+)."""
    native = getattr(mc.commands, 'req_owner_info_sync', None)
    if native is not None:
        return await native(contact, timeout, min_timeout=min_timeout)
    from meshcore.events import EventType
    commands = mc.commands
    async with commands._mesh_request_lock:
        res = await commands.send_binary_req(contact, _OwnerInfoType, timeout=timeout,
                                             min_timeout=min_timeout)
        if res is None or res.type == EventType.ERROR:
            return None
        wait = res.payload['suggested_timeout'] / 800 if timeout == 0 else timeout
        event = await mc.wait_for_event(
            EventType.BINARY_RESPONSE,
            attribute_filters={'tag': res.payload['expected_ack'].hex()},
            timeout=max(wait, min_timeout))
    return owner_info_fields(bytes.fromhex(event.payload['data'])) if event else None


async def req_regions_anonymous(mc, contact: dict, timeout=0, min_timeout=0):
    """Anonymous request 0x01 (ANON_REQ_TYPE_REGIONS), no login: the answer's
    data as the reader dispatches it ({'tag', 'data'}, data = hex of the
    repeater clock u32 + comma-separated names); None with no answer.
    meshcore 2.3.19's req_regions_sync reads the clock as a tag and drops it,
    so this waits for the BINARY_RESPONSE itself."""
    from meshcore.events import EventType
    commands = mc.commands
    async with commands._mesh_request_lock:
        res = await commands.req_regions_async(contact, timeout, min_timeout)
        if res is None or res.type == EventType.ERROR:
            return None
        wait = res.payload['suggested_timeout'] / 800 if timeout == 0 else timeout
        event = await mc.wait_for_event(
            EventType.BINARY_RESPONSE,
            attribute_filters={'tag': res.payload['expected_ack'].hex()},
            timeout=max(wait, min_timeout))
    return event.payload if event else None


# kind -> (coroutine factory (mc, contact, *args), label used in "No <label> response")
BINARY_REQUESTS = {
    'status': (lambda mc, c: mc.commands.req_status_sync(c, _ct(c), min_timeout=15), 'status'),
    'regions': (lambda mc, c: mc.commands.req_regions_sync(c, _ct(c), min_timeout=15), 'regions'),
    'regions_anonymous': (lambda mc, c: req_regions_anonymous(mc, c, _ct(c), min_timeout=15),
                          'regions'),
    'owner': (lambda mc, c: mc.commands.req_owner_sync(c, _ct(c), min_timeout=15), 'owner'),
    'owner_info': (lambda mc, c: req_owner_info(mc, c, _ct(c), min_timeout=15), 'owner info'),
    'acl': (lambda mc, c: mc.commands.req_acl_sync(c, _ct(c), min_timeout=15), 'ACL'),
    'clock': (lambda mc, c: mc.commands.req_basic_sync(c, _ct(c), min_timeout=15), 'clock'),
    'mma': (lambda mc, c, start, end: mc.commands.req_mma_sync(c, start, end, _ct(c), min_timeout=15),
            'MMA'),
    'telemetry': (lambda mc, c: mc.commands.req_telemetry_sync(c, _ct(c), min_timeout=15), 'telemetry'),
    'neighbours': (lambda mc, c: mc.commands.fetch_all_neighbours(c, timeout=_ct(c), min_timeout=15),
                   'neighbours'),
}
