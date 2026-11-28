"""
Characterization of pkt_payload and the packet hash (v3 stage 2, audit T10).

There were two copies of the GRP_TXT payload computation, byte-identical:
``_compute_pkt_payload`` (send-side echo candidates, self-echo guard) and
``compute_pkt_payload`` (``_get_row_pkt_payload``, /api/messages, Path
Analyzer). R10 kept ``app.domain.packets.compute_pkt_payload``; every
assertion below now anchors it to recorded frames and to an independent
decoder.

The packet hash also exists twice: ``app.routes.api.compute_packet_hash``
(from a pkt_payload, GRP_TXT only) and ``app.observer.calculate_packet_hash``
(from a full raw packet, the firmware port).

Recorded frames
---------------
``REAL_FRAMES`` are real GRP_TXT packets heard on air: echoes of the
maintainer's own channel messages (sender MarWoj, on ``Public`` and the
hashtag channels ``#test`` and ``#polska``, whose keys are public: a hashtag
channel's key is SHA256(name)[:16]), read from the test server's database
(``echoes``: the payload and the path as the radio delivered them; the
header and path_len byte are rebuilt from the stored hop count and hash
size). The sender timestamp and text are what the payload decrypts to. The
packet hash was computed independently of the app, by the firmware rule
(first 8 bytes of SHA256(payload type byte + payload)).

Their limits: every one is plain FLOOD (no transport codes), txt_type 0
and attempt 0, with a 16-byte key, sent from mc-webui (frames from other
clients were left out: one carried a payload the app does not reproduce). Everything
outside that (TRANSPORT_FLOOD, flags bits, 32-byte secrets, empty text,
invalid input) is covered by **synthetic** cases built from known secrets,
and those tests say so.
"""

import hashlib
import hmac
import json
import struct
from typing import NamedTuple

import pytest

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from Crypto.Cipher import AES  # noqa: E402

from app.device_manager import (  # noqa: E402
    _build_grp_txt_raw_packet,
    _payload_from_raw_packet,
    decode_path_len,
)
from app.observer import calculate_packet_hash  # noqa: E402
from app.routes.api import (  # noqa: E402
    _get_row_pkt_payload,
    compute_packet_hash,
    compute_pkt_payload,
)
from app.domain.regions import derive_scope_key_hex  # noqa: E402

pytestmark = [pytest.mark.characterization]

PUBLIC_SECRET = '8b3387e9c5cdea6ac9e5edbaa115cd72'

IMPLEMENTATIONS = [
    pytest.param(compute_pkt_payload, id='domain'),
]


class RealFrame(NamedTuple):
    channel: str
    sender_timestamp: int
    text: str           # "<sender>: <message>", as it is encrypted
    raw: str            # full packet as heard (lowercase hex, as meshcore delivers it)
    packet_hash: str    # firmware rule, computed outside the app

    @property
    def secret(self) -> str:
        if self.channel == 'public':
            return PUBLIC_SECRET
        return hashlib.sha256(self.channel.encode()).digest()[:16].hex()

    @property
    def payload(self) -> str:
        return _payload_from_raw_packet(self.raw)


REAL_FRAMES = [
    # header + text fill exactly two AES blocks: no NUL terminator, no padding
    RealFrame('public', 1795846165, 'MarWoj 💡: Dzień dobry się z Państwem.',
              '1583400400329edea32fa51112843284a97b42f8479595129a18bf0f9a30adc6ae51a2bb22148d9f04a6c1e1be9d87717dc3fc07136f5da37b5e2dcb7d3d',
              '8acecf4c438d4e2f'),
    RealFrame('public', 1795615212, 'MarWoj 💡: Trzeba zagęścić pokrycie',
              '15825e34e8f0082f11f6391d49ff25cee2894dbbbcbfad7a193f67e00abb650bbbf0f22f9151de8d049c808d0a831bc1186c61b10767e6e0740d6d',
              '6ef09a09c0e2b3c3'),
    # trailing space: only raw_json keeps it (see TestRowPktPayload)
    RealFrame('public', 1794656437, 'MarWoj 💡📱 mobile: Czołem ',
              '1583202c80ee6ccf5e34e81140f5fd1d0518b92460684aff1670ebf5c1d633f1428a5fe641f7ce3199a83fa85dc8f90c001158eaa6e03bb5c483082a6b21',
              '26b6e058e0ad8314'),
    RealFrame('public', 1794722184, 'MarWoj 💡: Witajcie',
              '15815e34e8115608e99028ced1a8f2078b3ac6db5393a2caea7659a7665aa58cac8eb254ef153e92',
              '19c21edec77178dc'),
    # trailing space, 2-byte hop hashes
    RealFrame('#test', 1793791334, 'MarWoj Xiao: Testowanko - Kraków, południe ',
              '1542a32ff008d9e3deb1f94069c92c564a243ebe6cafcfcb4d31e4f5217115143270ff26a9b2c375ced903fc97aebf8e8faedf1668d6ece185c788f83edc510c037b32218268889b8b',
              '03bcc6c438ef0637'),
    # block boundary again
    RealFrame('#test', 1794146120, 'MarWoj 💡📱 mobile: fc45→1756 do mnie',
              '15829b6a915e34e8d9d43dabb6cb57e102132527fb9a9938f396fb2b915412052d18d50e0136e5250747b6633ee52d6b3affc58320286df1a4fe90',
              '794fe75a6f955874'),
    # multi-byte UTF-8 throughout
    RealFrame('#polska', 1795500822, 'MarWoj 💡📱 mobile: Dzień dobry Polsko 🇵🇱',
              '1582d103df5e34e88db5a5c0a208e775a1d7a39a258401a97ab11270144302ae8cdf5fa9366ed2736969624df8b870e2f722b1ca8c8e4f4b6f357bca50fd8e4d1a3221c97ae7966b338ab5',
              '6bad91b432645fb9'),
    # 2-byte hop hashes
    RealFrame('#test', 1793872450, 'MarWoj Xiao: Ni chu chu',
              '15449661329e40045e34d9250f9cc96896ba01a70b63952750077e5ae5e4a96f3c1fc821a606388b31568f7f4b',
              '10f95cb66b70b3c8'),
]
FRAME_IDS = [f'{f.channel}-{f.packet_hash}' for f in REAL_FRAMES]


def decrypt(secret_hex, payload_hex):
    """Independent decoder: (sender_timestamp, flags, text, tail_after_text)."""
    data = bytes.fromhex(payload_hex)
    plain = AES.new(bytes.fromhex(secret_hex)[:16], AES.MODE_ECB).decrypt(data[3:])
    body = plain[5:]
    text, _, tail = body.partition(b'\x00')
    return struct.unpack('<I', plain[:4])[0], plain[4], text.decode('utf-8'), tail


# ============================================================================
# Recorded frames: the fixture itself is what we think it is
# ============================================================================

@pytest.mark.parametrize('frame', REAL_FRAMES, ids=FRAME_IDS)
def test_fixture_frames_decrypt_to_the_recorded_text(frame):
    ts, flags, text, tail = decrypt(frame.secret, frame.payload)
    assert (ts, flags, text) == (frame.sender_timestamp, 0, frame.text)
    assert set(tail) <= {0}


def test_fixture_covers_the_block_boundary_and_multibyte_paths():
    boundary = [f for f in REAL_FRAMES if (5 + len(f.text.encode())) % 16 == 0]
    hash_sizes = {decode_path_len(bytes.fromhex(f.raw)[1])[1] for f in REAL_FRAMES}
    assert len(boundary) == 2
    assert hash_sizes == {2, 3}   # this network has used 2- and 3-byte hashes


# ============================================================================
# pkt_payload against recorded frames, each implementation on its own
# ============================================================================

@pytest.mark.parametrize('compute', IMPLEMENTATIONS)
@pytest.mark.parametrize('frame', REAL_FRAMES, ids=FRAME_IDS)
def test_reproduces_the_recorded_payload(compute, frame):
    assert compute(frame.secret, frame.sender_timestamp, 0, frame.text) == frame.payload


@pytest.mark.parametrize('compute', IMPLEMENTATIONS)
@pytest.mark.parametrize('frame', REAL_FRAMES, ids=FRAME_IDS)
def test_first_byte_is_the_channel_hash(compute, frame):
    result = compute(frame.secret, frame.sender_timestamp, 0, frame.text)
    assert result[:2] == hashlib.sha256(bytes.fromhex(frame.secret)).hexdigest()[:2]


@pytest.mark.parametrize('compute', IMPLEMENTATIONS)
def test_trailing_space_is_part_of_the_payload(compute):
    frame = REAL_FRAMES[4]
    assert frame.text.endswith(' ')
    assert compute(frame.secret, frame.sender_timestamp, 0, frame.text.rstrip()) != frame.payload


@pytest.mark.parametrize('compute', IMPLEMENTATIONS)
def test_neighbouring_timestamps_differ(compute):
    """Why echo candidates are a ±3 s set: one second off is another packet."""
    frame = REAL_FRAMES[0]
    assert compute(frame.secret, frame.sender_timestamp + 1, 0, frame.text) != frame.payload


# ============================================================================
# Packet hash against recorded frames
# ============================================================================

@pytest.mark.parametrize('frame', REAL_FRAMES, ids=FRAME_IDS)
def test_api_packet_hash_matches_the_recorded_hash(frame):
    assert compute_packet_hash(frame.payload) == frame.packet_hash.upper()


@pytest.mark.parametrize('frame', REAL_FRAMES, ids=FRAME_IDS)
def test_observer_packet_hash_matches_the_recorded_hash(frame):
    assert calculate_packet_hash(frame.raw) == frame.packet_hash.upper()


@pytest.mark.parametrize('scope', [None, derive_scope_key_hex('pl')], ids=['flood', 'transport'])
@pytest.mark.parametrize('hash_size', [1, 2, 3])
@pytest.mark.parametrize('frame', REAL_FRAMES[:3], ids=FRAME_IDS[:3])
def test_resend_snapshot_keeps_the_on_air_hash(frame, hash_size, scope):
    """The raw_packet snapshot differs from the frame as heard (no path, maybe
    transport codes), but the hash covers only type + payload, so repeaters
    dedupe a resend. The transport case is synthetic (no recorded frame)."""
    snapshot = _build_grp_txt_raw_packet(frame.payload, scope_key_hex=scope,
                                         path_hash_size=hash_size)
    assert calculate_packet_hash(snapshot) == frame.packet_hash.upper()
    assert _payload_from_raw_packet(snapshot) == frame.payload


@pytest.mark.parametrize('bad', [None, 'zz', 'abc', 42])
def test_api_packet_hash_of_garbage_is_none(bad):
    assert compute_packet_hash(bad) is None


def test_api_packet_hash_of_empty_payload_hashes_the_type_byte_alone():
    # Callers guard with `if pkt_payload`, so this is never reached today.
    assert compute_packet_hash('') == hashlib.sha256(b'\x05').hexdigest()[:16].upper()


# ============================================================================
# Synthetic: both implementations agree on what no recorded frame covers
# ============================================================================

SYNTHETIC_SECRETS = [
    pytest.param(hashlib.sha256(b'#mcwebui').digest()[:16].hex(), id='16-byte'),
    # 32-byte key: AES takes the first 16, HMAC and the channel hash all 32
    pytest.param(hashlib.sha256(b'#mcwebui').hexdigest(), id='32-byte'),
]


@pytest.mark.parametrize('secret', SYNTHETIC_SECRETS)
@pytest.mark.parametrize('length', list(range(0, 40)))
def test_synthetic_round_trip_across_block_boundaries(secret, length):
    """Was "the two implementations agree"; with one left, check it against the decoder."""
    text = 'MarWoj: ' + 'x' * length
    key = bytes.fromhex(secret)
    for txt_type, attempt in [(0, 0), (1, 0), (2, 3), (0x3F, 1)]:
        payload = compute_pkt_payload(secret, 1764000000, txt_type, text, attempt)
        ts, flags, plain_text, tail = decrypt(secret, payload)
        assert (ts, flags, plain_text) == (1764000000, (txt_type << 2) | attempt, text)
        assert set(tail) <= {0}
        data = bytes.fromhex(payload)
        assert data[0] == hashlib.sha256(key).digest()[0]
        assert data[1:3] == hmac.new(key, data[3:], hashlib.sha256).digest()[:2]
        core = 5 + len(text.encode())
        assert len(data) - 3 == (core if core % 16 == 0 else (core + 1 + 15) // 16 * 16)


def test_one_implementation():
    from app.domain import packets
    from app.services import messaging
    assert not hasattr(packets, '_compute_pkt_payload')
    assert messaging.compute_pkt_payload is packets.compute_pkt_payload


@pytest.mark.parametrize('compute', IMPLEMENTATIONS)
def test_synthetic_flags_byte_layout(compute):
    """flags = txt_type (6 bits) << 2 | attempt (2 bits); wider values are masked."""
    secret = PUBLIC_SECRET
    for txt_type, attempt, flags in [(0, 0, 0x00), (1, 0, 0x04), (2, 3, 0x0B),
                                     (0x41, 5, 0x05)]:
        _, got, _, _ = decrypt(secret, compute(secret, 1764000000, txt_type, 'a: b', attempt))
        assert got == flags


@pytest.mark.parametrize('compute', IMPLEMENTATIONS)
def test_synthetic_padding_rule(compute):
    """Not on a block boundary: NUL then zero padding to 16. On it: neither."""
    secret = PUBLIC_SECRET
    short = bytes.fromhex(compute(secret, 1, 0, 'abc'))           # 5 + 3 = 8
    exact = bytes.fromhex(compute(secret, 1, 0, 'a' * 11))        # 5 + 11 = 16
    assert len(short) == 3 + 16
    assert len(exact) == 3 + 16
    assert len(bytes.fromhex(compute(secret, 1, 0, 'a' * 12))) == 3 + 32
    assert len(bytes.fromhex(compute(secret, 1, 0, ''))) == 3 + 16


@pytest.mark.parametrize('compute', IMPLEMENTATIONS)
def test_synthetic_mac_is_hmac_sha256_over_the_ciphertext(compute):
    secret = PUBLIC_SECRET
    import hmac
    data = bytes.fromhex(compute(secret, 1764000000, 0, 'MarWoj: hi'))
    assert data[1:3] == hmac.new(bytes.fromhex(secret), data[3:], hashlib.sha256).digest()[:2]


@pytest.mark.parametrize('compute', IMPLEMENTATIONS)
@pytest.mark.parametrize('secret, exc', [
    ('zz' * 16, ValueError),        # not hex
    ('ab' * 8, ValueError),         # 8 bytes: AES rejects the key
    ('', ValueError),
])
def test_synthetic_bad_secret_raises(compute, secret, exc):
    with pytest.raises(exc):
        compute(secret, 1764000000, 0, 'MarWoj: hi')


@pytest.mark.parametrize('compute', IMPLEMENTATIONS)
def test_synthetic_negative_timestamp_raises(compute):
    with pytest.raises(struct.error):
        compute(PUBLIC_SECRET, -1, 0, 'MarWoj: hi')


# ============================================================================
# _get_row_pkt_payload (api.py): the route-side use of the api copy
# ============================================================================

class TestRowPktPayload:
    SECRETS = {0: PUBLIC_SECRET}

    def received_row(self, frame, **overrides):
        sender, _, content = frame.text.partition(': ')
        row = {'channel_idx': 0, 'sender': sender, 'content': content.strip(),
               'sender_timestamp': frame.sender_timestamp, 'txt_type': 0,
               'is_own': 0, 'pkt_payload': None,
               'raw_json': json.dumps({'text': frame.text})}
        row.update(overrides)
        return row

    def test_stored_payload_wins(self):
        row = self.received_row(REAL_FRAMES[0], pkt_payload='cafe')
        assert _get_row_pkt_payload(row, self.SECRETS) == 'cafe'

    @pytest.mark.parametrize('frame', REAL_FRAMES[:4], ids=FRAME_IDS[:4])
    def test_raw_json_text_reproduces_the_recorded_payload(self, frame):
        assert _get_row_pkt_payload(self.received_row(frame), self.SECRETS) == frame.payload

    def test_fallback_rebuilds_from_sender_and_content(self):
        frame = REAL_FRAMES[0]
        row = self.received_row(frame, raw_json=None)
        assert _get_row_pkt_payload(row, self.SECRETS) == frame.payload

    @pytest.mark.pinned_bug('new-row-payload-loses-trailing-space')
    def test_fallback_loses_a_trailing_space(self):
        """Without raw_json the stored content is all there is; a stripped
        trailing space gives another payload (and hash)."""
        frame = REAL_FRAMES[2]
        row = self.received_row(frame, raw_json=None)
        result = _get_row_pkt_payload(row, self.SECRETS)
        assert result is not None and result != frame.payload

    def test_own_row_without_sender_uses_the_runtime_name(self, monkeypatch):
        from app.config import RuntimeConfig
        frame = REAL_FRAMES[0]
        monkeypatch.setattr(RuntimeConfig, '_device_name', 'MarWoj 💡')
        row = self.received_row(frame, raw_json=None, sender='', is_own=1)
        assert _get_row_pkt_payload(row, self.SECRETS) == frame.payload

    @pytest.mark.pinned_bug('new-own-row-no-hash-until-echo')
    def test_own_row_as_send_stores_it_has_no_payload(self):
        """send_channel_message stores no sender_timestamp, so an own message
        that never caught its echo has no recomputable payload (and no
        packet hash in /api/messages), although its raw_packet holds it."""
        row = {'channel_idx': 0, 'sender': 'MarWoj', 'content': 'hello',
               'sender_timestamp': None, 'txt_type': 0, 'is_own': 1,
               'pkt_payload': None, 'raw_json': None}
        assert _get_row_pkt_payload(row, self.SECRETS) is None

    def test_unknown_channel_secret(self):
        row = self.received_row(REAL_FRAMES[0], channel_idx=5)
        assert _get_row_pkt_payload(row, self.SECRETS) is None

    def test_malformed_raw_json_falls_back(self):
        frame = REAL_FRAMES[0]
        row = self.received_row(frame, raw_json='{not json')
        assert _get_row_pkt_payload(row, self.SECRETS) == frame.payload


# ============================================================================
# Recorded frames through the real RX_LOG_DATA handler
# ============================================================================

def rx_log(raw_hex, snr=5.5):
    from meshcore.events import Event, EventType
    return Event(EventType.RX_LOG_DATA, {'snr': snr, 'rssi': -90, 'payload': raw_hex,
                                         'payload_length': len(raw_hex) // 2})


@pytest.mark.parametrize('frame', REAL_FRAMES, ids=FRAME_IDS)
def test_rx_log_handler_extracts_the_payload_and_path(device, db, frame):
    device.receive(rx_log(frame.raw))

    (echo,) = db.get_echoes_for_message(frame.payload)
    raw = bytes.fromhex(frame.raw)
    hops, hash_size, path_bytes = decode_path_len(raw[1])
    assert echo['path'] == raw[2:2 + path_bytes].hex()
    assert echo['hash_size'] == hash_size
    assert echo['direction'] == 'incoming'
    assert echo['transport_codes'] is None
    assert echo['snr'] == 5.5


@pytest.mark.parametrize('frame', [REAL_FRAMES[0], REAL_FRAMES[5]],
                         ids=[FRAME_IDS[0], FRAME_IDS[5]])
def test_recorded_frame_correlates_with_our_own_send(device, db, frame):
    """Replays a recorded send as if this node had sent it: same name, same
    clock, same channel key. The candidates computed at send time contain the
    payload the real firmware put on air, and hearing the recorded frame
    correlates it."""
    from meshcore.events import Event, EventType
    sender, _, text = frame.text.partition(': ')
    device.dm._device_name = sender
    device.clock.now = float(frame.sender_timestamp)
    device.commands.default('get_channel', lambda call: Event(EventType.CHANNEL_INFO, {
        'channel_idx': 0, 'channel_name': frame.channel,
        'channel_secret': bytes.fromhex(frame.secret)}))

    result = device.dm.send_channel_message(0, text)
    entry = device.dm._pending_echoes[0]
    assert entry['guess_pkt_payload'] == frame.payload
    assert frame.payload in entry['expected_payloads']

    device.receive(rx_log(frame.raw))

    row = db.get_channel_message_by_id(result['id'])
    assert row['pkt_payload'] == frame.payload
    assert calculate_packet_hash(row['raw_packet']) == frame.packet_hash.upper()
    assert [e['direction'] for e in db.get_echoes_for_message(frame.payload)] == ['sent']
