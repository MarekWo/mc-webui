"""
Keeping passwords out of the log and the console history.

A console command line is logged whole and saved for recall, and some lines
carry a secret: `login <name> <password>`, `set pin <pin>`, or a repeater
command such as `cmd <name> password <new>`. The log ends up in the in-memory
ring, the /logs stream, `docker logs` and any diagnostics capture; the history
is a plain JSON file.

Two forms of a command come out of here:

- redact_command() is for the log: the secret becomes ``***``.
- command_for_history() is for the history: the secret is dropped, not
  masked. A recalled `set pin ***` would set the PIN to three asterisks; a
  recalled `set pin` just prints the usage.
"""

import logging
import re
from typing import List, Optional, Tuple

MASK = '***'

# One word, or a quoted run, the way the console splits a line.
_TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')

# Parts of a parameter name that mean its value is a secret. Names are split
# on dots and underscores, so `guest.password`, `wifi.pwd`, `bridge.secret`,
# `prv.key` and `pin` match while `ping` or `keepalive` do not.
_SECRET_NAME_PARTS = frozenset({
    'password', 'passwd', 'pass', 'pwd', 'pin', 'secret', 'key', 'psk', 'token',
})


def _is_secret_param(name: str) -> bool:
    parts = re.split(r'[._\-]', name.strip('"\'').lower())
    return any(part in _SECRET_NAME_PARTS for part in parts)


def _tokens(command: str) -> List[Tuple[str, int]]:
    """(word, start offset) for every word of the line."""
    return [(m.group(0), m.start()) for m in _TOKEN_RE.finditer(command)]


def _cli_secret_index(words: List[str]) -> Optional[int]:
    """Index of the first secret word in a firmware CLI command, if any.

    Covers the firmware's own `password <new>` and `set <secret param> <value>`.
    """
    if len(words) >= 2 and words[0] == 'password':
        return 1
    if len(words) >= 3 and words[0] == 'set' and _is_secret_param(words[1]):
        return 2
    return None


def _secret_offset(command: str) -> Optional[int]:
    """Offset in `command` where its secret starts, or None when it has none.

    Everything from there to the end of the line is the secret: passwords may
    contain spaces, and the console joins the remaining words back together.
    """
    tokens = _tokens(command)
    if not tokens:
        return None
    words = [word.lower() for word, _ in tokens]
    head = words[0]

    index = None
    if head == 'login':
        # login <name> <password>
        index = 2 if len(words) >= 3 else None
    elif head == 'cmd':
        # cmd <name> <firmware CLI command>, sent to a repeater
        inner = _cli_secret_index(words[2:])
        index = None if inner is None else inner + 2
    elif head == 'cli':
        # cli <firmware CLI command>, run on the companion itself
        inner = _cli_secret_index(words[1:])
        index = None if inner is None else inner + 1
    else:
        # set <secret param> <value>, and a bare firmware command as typed
        # into a repeater's CLI box
        index = _cli_secret_index(words)

    if index is None or index >= len(tokens):
        return None
    return tokens[index][1]


def redact_command(command: str) -> str:
    """The command with its secret masked. Use for anything that is logged."""
    if not isinstance(command, str):
        return command
    offset = _secret_offset(command)
    if offset is None:
        return command
    return command[:offset] + MASK


def command_for_history(command: str) -> str:
    """The command with its secret removed. Use for anything that is stored."""
    if not isinstance(command, str):
        return command
    offset = _secret_offset(command)
    if offset is None:
        return command
    return command[:offset].rstrip()


# The firmware answers `password <new>` by repeating the new password.
_PASSWORD_REPLY_RE = re.compile(r'(password now:)[^\n]*', re.I)


def redact_reply(text: str) -> str:
    """A console reply with the password the firmware echoed back masked.

    Only the reply to `password <new>` is covered. The answer to a `get` of a
    secret (`get guest.password`, `cli get wifi.pwd`) has no shape of its own
    and is left as it is: that one the user asked to see.
    """
    if not isinstance(text, str):
        return text
    return _PASSWORD_REPLY_RE.sub(lambda m: f'{m.group(1)} {MASK}', text)


# ================================================================
# meshcore library log lines
# ================================================================

# The library logs these at DEBUG with the secret in clear. They only appear
# with MC_LOG_LEVEL=DEBUG, which is exactly when someone is collecting a log
# to send to somebody else.
_LIB_PATTERNS = (
    (re.compile(r'^(Setting device PIN to: ).*$', re.S), None),
    (re.compile(r'^(Setting custom var (\S+) to ).*$', re.S), 2),
    (re.compile(r'^(Sending command to [0-9a-fA-F]+: )(.*)$', re.S), 'cli'),
    (re.compile(r'^(Sending cli command: )(.*)$', re.S), 'cli'),
)


# meshcore's Commands.send() logs every frame it writes to the radio, before
# sending: "Sending raw data: <hex>" for bytes, the repr for a bytearray. Two
# frames carry a secret in their tail:
# - CMD_SEND_LOGIN (0x1a): 0x1a, 32-byte key, then the password (repeater and
#   room logins);
# - CMD_SEND_TXT_MSG (0x02) with txt_type 1 (CLI_DATA) or 3 (CLI command):
#   0x02, txt_type, attempt, 4-byte timestamp, 6-byte key prefix, then the
#   CLI text (which may be `password <new>`).
_RAW_DATA_RE = re.compile(r'^(Sending raw data: )(.*)$', re.S)
_HEX_RE = re.compile(r'^[0-9a-fA-F]*$')
_LOGIN_HEAD = 1 + 32                     # bytes kept of a login frame
_CLI_HEAD = 1 + 1 + 1 + 4 + 6            # bytes kept of a CLI text frame


def _raw_frame(text: str) -> Optional[bytes]:
    """The frame of a "Sending raw data" line: hex, or a bytes/bytearray repr."""
    if _HEX_RE.match(text):
        try:
            return bytes.fromhex(text)
        except ValueError:
            return None
    m = re.match(r"^(?:bytearray\()?(b(['\"]).*\2)\)?$", text, re.S)
    if not m:
        return None
    import ast
    try:
        value = ast.literal_eval(m.group(1))
    except (ValueError, SyntaxError):
        return None
    return bytes(value) if isinstance(value, (bytes, bytearray)) else None


def _clean_raw_frame(text: str) -> str:
    frame = _raw_frame(text)
    if frame is None:
        # Not a frame we can read: mask it whole if it might be a secret one
        return MASK if text.startswith(('1a', '1A', 'bytearray(b\'\\x1a', 'b\'\\x1a')) else text
    if frame[:1] == b'\x1a' and len(frame) > _LOGIN_HEAD:
        return frame[:_LOGIN_HEAD].hex() + MASK
    if frame[:1] == b'\x02' and frame[1:2] in (b'\x01', b'\x03') and len(frame) > _CLI_HEAD:
        return frame[:_CLI_HEAD].hex() + MASK
    return text


class SecretLogFilter(logging.Filter):
    """Masks secrets in the meshcore library's own DEBUG lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        cleaned = self.clean(message)
        if cleaned != message:
            record.msg = cleaned
            record.args = None
        return True

    @staticmethod
    def clean(message: str) -> str:
        raw = _RAW_DATA_RE.match(message)
        if raw:
            return raw.group(1) + _clean_raw_frame(raw.group(2))
        for pattern, kind in _LIB_PATTERNS:
            match = pattern.match(message)
            if not match:
                continue
            if kind is None:
                return match.group(1) + MASK
            if kind == 'cli':
                return match.group(1) + redact_command(match.group(2))
            # custom variable: mask only when its name says it is a secret
            if _is_secret_param(match.group(kind)):
                return match.group(1) + MASK
            return message
        return message


# The one-time setup code (R13) is printed in the log on purpose, for the
# operator; it must not travel in a diagnostics bundle.
_SETUP_CODE_RE = re.compile(r'(SETUP CODE:\s*)\S+')


def scrub_log_message(message: str) -> str:
    """A log line fit to leave the machine (diagnostics captures): library
    secrets masked whatever logger they came from, setup codes masked."""
    if not isinstance(message, str):
        return message
    message = SecretLogFilter.clean(message)
    return _SETUP_CODE_RE.sub(lambda m: m.group(1) + MASK, message)


def install_library_log_filter() -> None:
    """Attach SecretLogFilter to the meshcore logger (idempotent)."""
    lib_logger = logging.getLogger('meshcore')
    if not any(isinstance(f, SecretLogFilter) for f in lib_logger.filters):
        lib_logger.addFilter(SecretLogFilter())
