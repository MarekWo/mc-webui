"""Observer broker presets and node-key token auth.

Some public MQTT collectors (meshcore-analyzer.eu, LetsMesh, DutchMeshCore)
issue no passwords. A publisher logs in as ``v1_<PUBKEY>`` with a short-lived
token signed by its own node key, the format the agessaman MeshCore firmware
(src/helpers/JWTHelper.cpp) and meshcore-packet-capture (auth_token.py) use:

    base64url(header) "." base64url(payload) "." HEX(ed25519 signature)

- header  = {"alg":"Ed25519","typ":"JWT"}, compact JSON
- payload = {"publicKey","iat","exp","aud"}, compact JSON
- base64url without '=' padding
- the signature covers the UTF-8 bytes of "<header_b64>.<payload_b64>" and is
  hex, not base64url as in a standard JWT

The radio signs (meshcore_py ``commands.sign``), so the private key never
leaves it. This module only builds and assembles; ObserverManager talks to
the device.

This file is identical on the ``dev`` and ``v3`` branches: keep it that way.
"""

import base64
import json

TOKEN_TTL_SEC = 86400            # what meshcore-packet-capture uses
TOKEN_RENEW_BEFORE_SEC = 300     # renew this long before exp

# Broker presets: everything the user would otherwise type. A preset broker
# row stores its preset id; these values win over the row's own columns, so
# fixing a preset here fixes every broker made from it.
PRESETS = {
    'meshcore-analyzer-eu': {
        'label': 'MeshCore Analyzer EU',
        'url': 'https://meshcore-analyzer.eu/',
        'host': 'mqtt.meshcore-analyzer.eu',
        'port': 443,
        'transport': 'websockets',
        'ws_path': '/',
        'tls': True,
        'auth': 'token',
        'audience': 'mqtt.meshcore-analyzer.eu',
        'requires_iata': True,
    },
    # Marek's CoreScope analyzer. Its Mosquitto plugin takes only approved
    # keys: the first login is refused and the key lands on the operator's
    # pending list. It also drops sessions whose token has expired.
    'marwoj-analyzer': {
        'label': 'MarWoj Analyzer (CoreScope)',
        'url': 'https://analyzer.marwoj.net/',
        'host': 'mqtt.marwoj.net',
        'port': 8883,
        'transport': 'tcp',
        'tls': True,
        'auth': 'token',
        'audience': 'mqtt.marwoj.net',
        'requires_iata': True,
        'approval_contact': 'observer@marwoj.net',
    },
}


def get_preset(preset_id):
    """The preset dict for an id, or None (unknown or empty id)."""
    if not preset_id:
        return None
    return PRESETS.get(preset_id)


def public_presets():
    """Preset list for the UI (no internals beyond what it shows)."""
    return [{'id': pid, 'label': p['label'], 'url': p.get('url', ''),
             'host': p['host'], 'port': p['port'],
             'auth': p['auth'], 'requires_iata': bool(p.get('requires_iata')),
             'approval_contact': p.get('approval_contact', '')}
            for pid, p in PRESETS.items()]


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=')


def token_username(public_key_hex: str) -> str:
    return f"v1_{public_key_hex.upper()}"


def build_signing_input(public_key_hex: str, audience: str, iat: int,
                        ttl: int = TOKEN_TTL_SEC) -> tuple:
    """Return (signing_input, exp). The device signs signing_input's UTF-8 bytes."""
    exp = int(iat) + int(ttl)
    header = {'alg': 'Ed25519', 'typ': 'JWT'}
    payload = {'publicKey': public_key_hex.upper(), 'iat': int(iat),
               'exp': exp, 'aud': audience}
    compact = {'separators': (',', ':')}
    signing_input = (f"{b64url(json.dumps(header, **compact).encode('utf-8'))}."
                     f"{b64url(json.dumps(payload, **compact).encode('utf-8'))}")
    return signing_input, exp


def assemble_token(signing_input: str, signature: bytes) -> str:
    """Append the hex signature. Raises ValueError unless it is 64 bytes."""
    if isinstance(signature, str):
        signature = bytes.fromhex(signature)
    if not isinstance(signature, (bytes, bytearray)) or len(signature) != 64:
        raise ValueError(f"expected a 64-byte Ed25519 signature, got "
                         f"{len(signature) if signature is not None else 'none'}")
    return f"{signing_input}.{bytes(signature).hex()}"


def verify_token(token: str, public_key_hex: str) -> bool:
    """True when the token's hex signature verifies with the node's public key.

    Catches a radio that signs with a key other than the one in self_info
    before a broker silently drops everything we publish.
    """
    from Crypto.Signature import eddsa
    try:
        signing_input, _, sig_hex = token.rpartition('.')
        key = eddsa.import_public_key(bytes.fromhex(public_key_hex))
        eddsa.new(key, 'rfc8032').verify(signing_input.encode('utf-8'),
                                         bytes.fromhex(sig_hex))
        return True
    except (ValueError, TypeError):
        return False
