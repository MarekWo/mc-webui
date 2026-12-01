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
        'name': contact.get('adv_name', ''),
    }


def _ct(contact):
    return contact.get('timeout', 0) or 0


# kind -> (coroutine factory (mc, contact, *args), label used in "No <label> response")
BINARY_REQUESTS = {
    'status': (lambda mc, c: mc.commands.req_status_sync(c, _ct(c), min_timeout=15), 'status'),
    'regions': (lambda mc, c: mc.commands.req_regions_sync(c, _ct(c), min_timeout=15), 'regions'),
    'owner': (lambda mc, c: mc.commands.req_owner_sync(c, _ct(c), min_timeout=15), 'owner'),
    'acl': (lambda mc, c: mc.commands.req_acl_sync(c, _ct(c), min_timeout=15), 'ACL'),
    'clock': (lambda mc, c: mc.commands.req_basic_sync(c, _ct(c), min_timeout=15), 'clock'),
    'mma': (lambda mc, c, start, end: mc.commands.req_mma_sync(c, start, end, _ct(c), min_timeout=15),
            'MMA'),
    'telemetry': (lambda mc, c: mc.commands.req_telemetry_sync(c, _ct(c), min_timeout=15), 'telemetry'),
    'neighbours': (lambda mc, c: mc.commands.fetch_all_neighbours(c, timeout=_ct(c), min_timeout=15),
                   'neighbours'),
}
