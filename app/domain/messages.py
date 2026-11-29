"""What a message to send may be (R16): one rule for the 2.x routes and /api/v1.

A MeshCore text message carries at most 200 bytes of UTF-8 (LoRa frame
limit); bytes, not characters, so a Polish or emoji text hits it sooner.
"""

MAX_TEXT_BYTES = 200


def too_long_error(text: str):
    """The refusal for a text over the limit, or None."""
    size = len(text.encode('utf-8'))
    if size > MAX_TEXT_BYTES:
        return (f'Message too long ({size} bytes). Maximum {MAX_TEXT_BYTES} bytes allowed '
                f'due to LoRa constraints.')
    return None


def check_text(text) -> str:
    """The text to send (stripped); ValueError when empty or too long."""
    if not isinstance(text, str):
        raise ValueError('text must be a string')
    text = text.strip()
    if not text:
        raise ValueError('Message text cannot be empty')
    error = too_long_error(text)
    if error:
        raise ValueError(error)
    return text
