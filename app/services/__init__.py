"""Domain services; depend on domain, radio, storage and events, never on Flask.

Layout and dependency rule: docs/v3/audit.md section 12.

The pattern (stage 3, R7):

- A service is a plain class. Its constructor takes what it needs:
  ``radio`` (anything with ``is_connected``, ``mc`` and ``execute(coro,
  timeout)``; today the DeviceManager facade, so a test that swaps
  ``dm.execute`` or ``dm.mc`` reaches the service too) and ``db``, a callable
  returning the Database (resolved per call: the facade may switch files).
- Radio attributes are read at call time, never cached: ``radio.mc`` changes
  on every reconnect.
- Methods return data and raise ``app.radio.commands.RadioError`` subclasses
  (``NotConnected``, ``RadioTimeout``, ``RadioRejected``) or ``ValueError``
  for bad input. ``LookupError`` means "no such thing".
- The 2.x result dicts (``{'success': ..., 'error': ...}``) are built in one
  place, the DeviceManager facade, with ``app.services.legacy``. Routes keep
  calling the facade until /api/v1 (R16) calls services directly.
- State a service owns stays reachable under the facade's old attribute
  names through property shims (tests and the console router use them).
"""
