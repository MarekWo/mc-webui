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
- `pinned_bug("<id>")`: the asserted behaviour is one `docs/v3/audit.md` calls
  wrong (the id names the defect or section). Stage 3 is expected to flip these
  assertions on purpose. List them with `-m pinned_bug`.
