"""A bad field of a request body, with a stable reason (revision 10).

A ValueError, so every API answers it as before (2.x: the message; v1: 400
invalid_request). v1 adds ``field`` and ``reason`` to the error, so a client
can show its own text: reasons are snake_case and stable, messages are not.
"""


class InvalidField(ValueError):
    def __init__(self, field: str, reason: str, message: str):
        super().__init__(message)
        self.field = field
        self.reason = reason
