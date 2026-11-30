# ADR-006: Server stack for mc-server (threads or ASGI)

- **Status:** accepted by Marek on 2026-11-28: stack A (Flask + gunicorn
  `gthread` + `flask-sock` + single database writer), ASGI revisited after
  Socket.IO is removed. Question 2 (disconnect a lagging WebSocket client)
  is still open; it is needed by R16, not before
- **Date:** 2026-11-28
- **Stage:** 3 (item R0 of [audit.md](audit.md) section 12)
- **Depends on:** ADR-003 (plain WebSocket at `/api/v1/ws`, cursor sync feed)
- **Answers:** audit section 13, question 1

## Context

Today the server is one process: the Werkzeug development server
(`socketio.run(..., allow_unsafe_werkzeug=True)`), Flask-SocketIO in threading
mode, and a `device-manager` thread that runs the asyncio loop of the
`meshcore` library. Routes reach the radio through
`DeviceManager.execute()` (`run_coroutine_threadsafe` plus a blocking wait).
Every receive handler on the loop thread calls SQLite directly, opening a new
connection each time (`device_manager.py` has 86 `db.` call sites in all; not
every one runs on the loop, so that is an upper bound).

ADR-003 needs a plain WebSocket next to the existing routes, and the audit
(section 10.1) names the decision: keep threads and treat the loop as a strict
boundary with a single database writer, or move to ASGI so that HTTP,
WebSocket and the radio share one loop. This ADR settles it with measurements.

The `meshcore` library (2.3.19) was checked for anything that would block a
shared loop: no `time.sleep`, no threads, no synchronous serial or socket I/O
(`serial_asyncio_fast`, `asyncio` streams, `bleak`). It can run on any
asyncio loop, including uvicorn's, provided `--loop asyncio` is used.

## What was measured

Throwaway code, kept outside the repository until this ADR is decided. Both stacks ran in
`python:3.11-slim-trixie` containers on Docker Desktop, with the load client in
a second container on the same Docker network. No real radio: a stand-in loop
received 20 frames/s (well above production rates), wrote each one to SQLite
and published an event carrying its new row id; a heartbeat task measured loop
scheduling lag. The database was on container-local storage. Absolute numbers
are from one Windows workstation; compare them across columns, not with
production.

| Stack | Pieces |
|---|---|
| **A, threads** | Flask 3.0.0, gunicorn 23.0.0 `gthread` with 1 worker, `flask-sock` 0.7.0 (on `simple-websocket` 1.1.0) for `/api/v1/ws`, Flask-SocketIO 5.3.6 unchanged, radio loop in its own thread as today |
| **B, ASGI hybrid** | uvicorn 0.32.1 (`--loop asyncio`), FastAPI 0.115.6, radio tasks on uvicorn's loop, native WebSocket, python-socketio 5.10 `AsyncServer`, the existing Flask app mounted through `a2wsgi` 1.10.7 for the old routes and pages |

The database write in the handler was tested two ways: **inline** (what every
`_on_*` handler does today: a new connection, write, commit, on the loop
thread) and **writer** (one writer thread with one long-lived connection; the
handler submits a function and awaits its result, so the row id comes back
for the emit). A second connection held the write lock for 3 s mid-run to
stand in for a retention delete or a VACUUM.

### 1. A blocked database write, 5 WebSocket clients

| | A inline | A writer | B inline | B writer |
|---|---|---|---|---|
| Loop lag, max, during the 3 s lock | 3043 ms | 6 ms | 3053 ms | 2 ms |
| `/health` from outside, max during the lock | 6 ms | 8 ms | **2927 ms** | 8 ms |
| Route → radio round trip (50 ms reply), max | 2892 ms | 59 ms | 2902 ms | 57 ms |
| Loop lag p99, whole run | 21.5 ms | 1.6 ms | 27 ms | 1.4 ms |

- The single writer works on both stacks: the loop stays free while the
  write waits (the handler itself still takes 3 s, which is right: the event
  goes out once the row exists).
- **The difference between the stacks is what an inline block takes down.**
  On A it stalls the radio only; HTTP keeps answering. On B it stalls
  everything, `/health` included, because HTTP, WebSocket and radio share the
  loop.
- On B the old Flask routes, run by `a2wsgi` in its thread pool, can still use
  `execute()` (round trip 55 ms p50). Calling `execute()` from the loop itself
  would deadlock; on B that becomes an easy mistake to make from an `async`
  route, on A it cannot happen from a route.

### 2. Fan-out and load

| | A | B |
|---|---|---|
| 5 clients: delivery latency p50 / p99 | 1.1 / 5.7 ms | 0.6 / 2.4 ms |
| 5 clients: process threads / RSS | 15 / 50 MB | 2 / 60 MB |
| 50 clients + 1 stalled, 16 KB events, 20 s, two runs: p50 / p99 / max | 3.9–4.6 / 20–22 / 36–43 ms | 2.8–3.0 / 12 / 19–26 ms |
| 50 clients: process threads / RSS | 107 / 76 MB | 2 / 62 MB |
| 50 clients: loop lag p99 | 5.8–7.6 ms | 4.5–5.3 ms |
| The stalled client in those runs | its queue overflowed (180–188 dropped) | its queue overflowed (183–191 dropped) |
| Stalled client, 5 normal + 1 that never reads, 64 KB events, 40 s | 539 dropped, others p99 5.2 ms | 571 dropped, others p99 4.6 ms |

Events were sent uncompressed (the client turned permessage-deflate off; with
it on, the padding compressed to nothing and nothing stalled).

- **Thread starvation on A is real and total.** With gunicorn `--threads 16`
  and 50 clients, 16 WebSockets opened, 34 handshakes timed out and every
  `/health` and route call timed out at 30 s. Each WebSocket (plain or
  Socket.IO) holds one worker thread for its life. This is the "six
  connections per origin" outage of 2026-07 in a new place. With
  `--threads 128` the same load was fine.
- A stalled reader is contained on both stacks by a bounded per-client queue.
  On A the stalled send blocks only that client's thread, on B only its task.
- The spike encoded JSON once per client. On B that work runs on the shared
  loop, on A in the client threads under the GIL. Encode each event once, on
  both stacks.
- A costs about 0.5 MB and one thread per open WebSocket; B costs neither
  noticeably. At home-server scale (a handful of clients) both are small.

### 3. Carry-over of the real application

The real `create_app(testing=True)` (no radio thread) was served by each stack.

| Check | A (gunicorn gthread) | B (uvicorn + `a2wsgi`) |
|---|---|---|
| `/`, `/console`, `/contacts/manage`, `/api/status`, `/api/messages`, `static/js/app.js` | 200, same bytes | 200, same bytes |
| Socket.IO `/chat`, existing Flask-SocketIO handlers | **upgrades to WebSocket** | **WebSocket refused (403), falls back to long-polling** |
| 1653-test suite (Flask test client) | unchanged | unchanged for the old routes; new `/api/v1` tests need Starlette's client |

In the spike apps (which have a radio stand-in), Socket.IO events pushed from
the radio loop arrived over WebSocket on both stacks, 53 in 3 s at 20/s: on A
through Flask-SocketIO, on B through python-socketio's `AsyncServer`.

The B result for Socket.IO is decisive for its cost: Flask-SocketIO cannot
upgrade behind a WSGI adapter, and long-polling is exactly what exhausted the
browser's connection pool in 2026-07. On B, Socket.IO must move to
python-socketio's `AsyncServer` **before** the switch, not after.

### 4. Shutdown (SIGTERM with 5 WebSockets open)

| | Time to exit | Radio stop hook ran |
|---|---|---|
| A, gunicorn defaults | 11.9 s (`graceful_timeout` 10 s, then the worker is killed) | **no** |
| A, with a SIGTERM handler installed in `post_worker_init` that closes the sockets first (about 15 lines) | 1.07 s | yes |
| B, uvicorn lifespan | 1.16 s | yes |

An open WebSocket is an unfinished request to gunicorn, so it never drains on
its own. Both stacks can shut down cleanly; A needs its own handler.

## Migration cost, counted on `v3` at c3b6332

| Unit | Count | A | B |
|---|---|---|---|
| `/api/*` routes (`routes/api.py`) | 153 | none | none while mounted through `a2wsgi`; rewritten only as they move to `/api/v1`, which happens on both stacks |
| HTML views + i18n routes, `render_template` calls | 15 routes, 12 calls | none | none while mounted |
| Socket.IO handlers (`main.py`) | 7 | none | rewrite on `AsyncServer` (async handlers, `sid` instead of `request.sid`) |
| Emit call sites | 28 (23 `device_manager`, 3 `main`, 1 `observer`, 1 `log_handler`) | none (R2 replaces them with the bus anyway) | must cross from threads to the loop (`run_coroutine_threadsafe(sio.emit(...))`); R2's bus is the natural place |
| `start_background_task` | 3 | none | rewrite |
| Database calls on the loop thread | up to 86 (`db.` call sites in `device_manager.py`) | R6, at our pace | R6 **before** the switch: any one left blocks HTTP too |
| `DeviceManager.start()` own loop thread | 1 | none | runs on the server's loop; tests keep a private loop |
| Server entry point, Dockerfile `CMD`, dev run | 1 | `gunicorn -c` config, SIGTERM handler | `uvicorn app.asgi:app --loop asyncio`, lifespan |
| OpenAPI for `/api/v1` | | written by hand or generated from schema classes; checked by contract tests | generated by FastAPI from the code |
| New runtime dependencies | | gunicorn (already pinned, unused), `flask-sock` | uvicorn, FastAPI (Starlette, pydantic), `a2wsgi`; Flask stays until the old routes are gone |
| Windows host development | | gunicorn does not run on Windows; the Flask dev server or Docker does (Docker is the documented local test already) | uvicorn runs on Windows |

## Decision proposal

**Stack A: stay on Flask with threads,** served by gunicorn `gthread` (one
worker, one process), with `flask-sock` for `/api/v1/ws`, and a single
database-writer thread that the radio loop hands its writes to. The services
of stage 3 are written without Flask imports (as already agreed), so this
choice can be revisited without touching them.

Concretely, for R1–R6 and beyond:

1. **Entry point:** gunicorn, `workers = 1` (the radio forbids a second
   process), `threads = 128`, no `--preload`, a `post_worker_init` hook that
   installs a SIGTERM handler which closes WebSockets and calls the radio
   gateway's graceful stop (R3). The Werkzeug dev server stays for
   `python -m app.main` in development only.
2. **Starvation guard:** a counter of open long-lived connections (plain and
   Socket.IO WebSockets). Past `threads - 16` the server refuses new ones
   (close code 1013, "try again later"), so HTTP always keeps at least 16
   threads. A home server has a handful of clients; the guard is there so a
   reconnect storm cannot take HTTP down.
   *Revised 2026-11-30:* counting WebSockets did not keep HTTP alive. Under
   gunicorn's `gthread` any unfinished request held a thread too, and a
   Socket.IO connection that joined no namespace was not counted. The budget
   is now, of 192 threads (started as needed), 104 long-lived and 88 reserved
   in small pools, 16 of them for the owner alone, counted where the thread is taken (`app/web/gate.py`), and a
   thread gets only a request that was read (`app/web/worker.py`, a subclass
   of gunicorn's worker). See [architecture.md](../architecture.md), Runtime.
3. **Radio loop stays in its own thread** (R3 gateway owns it). Routes reach
   it only through the gateway's `execute()`, which refuses to run on the loop
   thread.
4. **Single writer (R6):** one thread, one connection, a queue of callables
   returning `concurrent.futures.Future`; loop code awaits
   `asyncio.wrap_future(...)`, route code may call `.result()`. Reads stay on
   their own short connections (WAL allows it).
5. **Event bus (R2):** publish from any thread is non-blocking; each
   subscriber has a bounded queue; an event is serialised once. A plain
   WebSocket subscriber whose queue overflows is **disconnected**, not fed
   with gaps: it resumes from its cursor (ADR-003), which is the reason the
   cursor exists. Socket.IO stays a subscriber until the web UI migrates.
6. **OpenAPI:** the document for `/api/v1` lives in the repository, written
   from the request and response schema classes; contract tests run it
   against the real app in CI (ADR-003 section 5 asks for exactly this).

### Why not B now

B is the better runtime: one loop, cheap WebSockets (2 threads at 50
clients), OpenAPI from the code, clean lifespan shutdown. It is the worse
migration, and the risk lands where we can least afford it:

- Socket.IO must be rewritten on `AsyncServer` before the switch, or the web
  UI silently returns to long-polling and the 2026-07 connection-pool outage.
- Every database call left on the loop, and every future blocking call anywhere
  on the loop, become full outages rather than radio hiccups. The audit
  already found blocking work on the loop; on B each such bug takes the
  watchdog's `/health` down with it.
- Its main gains do not matter at this scale: a home server has a handful of
  clients; at 50 open WebSockets A measured 107 threads and 76 MB against
  B's 2 threads and 62 MB.

### When to revisit

After the web UI has moved to `/api/v1` and Socket.IO is removed (after
R16). At that point B's biggest cost (the Socket.IO rewrite) is gone, R6 has
moved the database off the loop, and only the thin `api/` and `web/`
adapters would change. If thread count or memory ever becomes a real limit
(for example, many viewer clients on a club server), revisit earlier.

## Consequences

- R3 gets a concrete shutdown contract: a SIGTERM handler calls the gateway's
  `stop()`, which disconnects the radio within a bounded time.
- R6 is the single writer thread above, not an executor pool.
- `requirements.txt` gains `flask-sock`; gunicorn (pinned and unused today)
  becomes used; Werkzeug stays for development. No change in this ADR's
  commit.
- Deploying the gunicorn entry point changes the container's `CMD`. It goes in
  as its own step with a live check on the test server, not hidden inside a
  refactor commit.
- Every latency measured from inside a browser must still be checked from
  outside it in the same run (project rule from 2026-07-31).

## Questions for Marek

1. Accept stack A (Flask + gunicorn `gthread` + `flask-sock` + a single
   database writer), with ASGI revisited after Socket.IO is gone? Or go to the
   ASGI hybrid now, accepting the Socket.IO rewrite and moving all database
   work off the loop first?
2. A WebSocket client that falls behind is disconnected and resumes from its
   cursor, instead of receiving a stream with gaps. Agree?
