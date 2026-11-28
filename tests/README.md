# Tests

The suite needs no radio and no running app. Configuration lives in
`pyproject.toml`; dependencies are `requirements-dev.txt` (the app's own pins
plus pytest).

## Run it

**On the host** (Windows, Linux or macOS), with [uv](https://docs.astral.sh/uv/),
on Python 3.11, the image's version. The environment is cached by uv outside
the repo, so nothing lands in the synced folder:

    uv run --no-project --python 3.11 --with-requirements requirements-dev.txt python -m pytest

**In Docker** (a throwaway `python:3.11-slim` container against the working
tree; it never touches the `mc-webui` container, its data or the radio):

    docker compose -f docker-compose.test.yml run --rm tests

Anything after the command goes to pytest, e.g. `-k retry -v` or
`tests/test_database.py`.

The watchdog tests (`tests/test_watchdog.py`) skip on Windows: the watchdog is
a Linux host service and imports `fcntl`. Run them in Docker.

**CI** runs the same suite on every push to `dev` and `v3`
(`.github/workflows/tests.yml`).

## Markers

- `characterization`: freezes what the code does today, ahead of the v3
  refactor (stage 2). A failure means behaviour changed, which is not
  necessarily a bug, but it must be a decision.
- `pinned_bug("<id>")`: the asserted behaviour is believed wrong. Ids: `D1`-`D11`
  for the defects in `docs/v3/audit.md`, `audit-<section>-<slug>` for issues an
  audit section describes, `new-<slug>` for possible bugs found while writing
  stage 2. Stage 3 is expected to flip these assertions on purpose; a fix
  landing on `dev` turns its pin red at the next dev -> v3 merge, and the pin
  is then updated with the fix. List them with `-m pinned_bug`.

## Shared fixtures and fakes

`tests/conftest.py`:

| Fixture | What it is |
|---|---|
| `db` | a real `Database` on a temp file |
| `config_dir` | `MC_CONFIG_DIR` pointed at a temp dir |
| `clean_globals` | resets module state: route caches, `app.main.db` / `device_manager`, `RuntimeConfig`, added root log handlers |
| `device` | `DeviceHarness`: a real, connected `DeviceManager` on a fake radio, its real handlers subscribed |
| `make_app`, `app`, `client` | `create_app(testing=True)` with the temp db and a never-started device manager ("not connected") |
| `device_app`, `device_client` | the same app on the connected fake radio of `device` |

`tests/fakes.py` (see its docstring): `FakeCommands` (scripted replies,
including `ERROR` events and raised exceptions), `FakeDispatcher` (the
library's real dispatcher with `wait_for_event` on virtual time), `FakeClock`
(virtual `time.time()` / `asyncio.sleep()` for `app.device_manager` only),
`FakeSocketIO` (records emits), `LoopThread` (a real loop in a thread, as in
production) and event builders (`ack`, `msg_sent`, `path_update`, `contact`, ...).

The older test files still carry their own small fakes; new tests should use
these.

The interleaving of a subscribed handler and a waiter for the same event
depends on `asyncio.wait_for`, which changed in Python 3.12. The suite is
meant to run on 3.11, the image's Python.
