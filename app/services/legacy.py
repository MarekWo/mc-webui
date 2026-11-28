"""The 2.x result dicts, built from a service call (stage 3, R7).

The old DeviceManager methods returned ``{'success': True, ...}`` or
``{'success': False, 'error': str(e)}`` and never raised. Services raise
instead; the facade turns that back into the old shape here, so the routes,
the console router and the contract snapshot see no difference.
"""


def failure(exc: BaseException) -> dict:
    """``{'success': False, 'error': ...}`` for an exception, as the old ``except`` did."""
    return {'success': False, 'error': str(exc)}
