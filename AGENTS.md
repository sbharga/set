# Repository Guidelines

## Project Overview

Real-time multiplayer SET card game: Flask + Flask-SocketIO backend, vanilla JS frontend served as-is, CSS built with Tailwind v4 (standalone CLI, output committed; no JS bundler). Aimed at small friend groups; rooms are in-memory only (restart clears everything). Supports a host-configurable computer opponent (`easy`/`medium`/`hard`), no-set voting, spectators, reconnects, and host kick.

Game rules (from README/code): +1 valid set, −1 for a wrong set or buzz timeout, 5s lockout after a penalty, 2.5s room-wide reveal freeze after a valid set, unanimous no-set vote deals 3 cards (scoreless), board refills only up to 12. Ties allowed; spectators excluded from winners.

## Architecture & Data Flow

Python package at `src/set_game/` (hatchling, src layout). `main.py` at repo root is a thin argparse shim over `set_game.app.run()`.

Strict one-way layering — lower layers never import upper ones:

```
deck.py    pure rule engine (cards = ints 0–80; is_set, find_any_set, count_sets). No I/O.
bot.py     pure bot policy (choose_action, reaction_delay, PROFILES). No I/O.
game.py    per-room state machine (Game/Player/Buzz/Phase). Transport-agnostic; owns ALL rules.
rooms.py   RoomRegistry singleton `registry` (dict + lock), room codes, MAX_ROOMS.
events.py  Socket.IO handlers + timer tasks. Calls Game methods under game.lock, then broadcasts.
app.py     create_app() factory, `socketio` singleton, HTTP routes, security headers.
```

Data flow: client emits event → `events.py` handler: `_mutation_allowed()` → `_require_room(sid)` → `_is_current_socket` → Game method (returns a string token or `None`) → broadcast targeted payload. Handlers return `None` (no ack callbacks); failures go to the sender via `_error(msg)` → `action_error {message}`.

Key patterns (preserve these):

- **Threading, not eventlet/gevent.** `async_mode="threading"`; actions race for real. `Game.lock` is an `RLock`. Handlers hold it across decide + mutate + build-payload. Lock order: `_membership_lock` → `Game.lock`; `_action_rate_lock` and `RoomRegistry._lock` are leaves. Disconnects of stale/kicked sockets happen after locks are released.
- **Three expiring windows** (buzz `BUZZ_SECONDS` 10s → `Game.buzz.deadline`; lockout `LOCKOUT_SECONDS` 5s → `Player.lockout_until`; reveal `SET_REVEAL_SECONDS` 2.5s → `Game.reveal_until`). Each stores an absolute `time.monotonic()` deadline; a `socketio.start_background_task` sleeper (`_watch_buzz_timeout`/`_watch_lockout`/`_watch_reveal`) sleeps **outside any lock**, re-locks, calls `expire_*`, which re-validates the deadline and no-ops if stale. Nothing cancels tasks — the stale-deadline guard is what makes that safe. The server announces expiry (`buzz_ended`, `cooldown_ended`, `reveal_ended`); client timers are cosmetic.
- **Bot** is a real `Player` (`is_bot=True`, `BOT_PLAYER_ID="__set_bot_player__"`), scheduled from `events.py` (`_schedule_bot_action`, `_run_bot_action`, `_bot_select_cards`); stale scheduled actions are invalidated via `bot_action_generation` / `invalidate_bot_action()`. Uses `game.bot_rng`, separate from the deck `game.rng`.
- **Selection preview**: `SELECTION_PREVIEW_SECONDS` (0.55s) delay before resolving (`defer_resolution=True`, `_resolve_selection_after_preview`).
- **No-set votes**: `_settle_no_set_vote` re-checks a pending vote after disconnect/kick/window end.
- **Identity/reconnect**: client-generated `player_id` + `player_token`; server stores only the SHA-256 digest (`auth_digest`). Kicked players' digests go in `blocked_auth_digests`. `RECONNECT_GRACE_SECONDS` (60s) before `drop_stale_disconnects`; the reaper (`start_background_reaper`, every 5s, idempotent) sweeps those and removes only *empty* rooms past `ROOM_CREATION_GRACE_SECONDS`. A mid-buzz disconnect is penalized.
- **Rate limit**: `_allow_mutation` — `MAX_MUTATIONS_PER_SECOND=30` per sid, using real `time.monotonic` via `_now()`.
- **Snapshots**: `Game.snapshot()` is the only full serializer (`room_state`, `game_started`, `game_over`). Everything else is a targeted payload that `game.js` merges into `latestSnapshot`. New game-state field ⇒ decide deliberately: snapshot, targeted event, or both.
- **Cards**: int 0–80; base-3 digits are `(shape, color, number, shading)`; `is_set` = each digit-sum % 3 == 0. Card dicts exist only at the wire boundary (`Card.to_dict()`).

Socket.IO events:

- Client→server: `create_room {name}`, `join_room {room_code,name,player_id,player_token}`, `configure_bot {difficulty}`, `start_game`, `play_again`, `buzz`, `select_card {card}`, `vote_no_set`, `kick_player {player_id}`.
- Server→client: `room_created`, `joined`, `room_state`, `game_started`, `game_over`, `players_updated`, `buzz_started`, `buzz_ended`, `card_selected`, `set_claimed`, `set_rejected`, `cooldown_ended`, `reveal_ended`, `no_set_vote`, `cards_dealt`, `action_error`, `removed_from_room`.

## Key Directories

- `src/set_game/` — backend (`app.py`, `events.py`, `game.py`, `deck.py`, `bot.py`, `rooms.py`).
- `src/set_game/templates/` — Jinja: `base.html` (shared SVG `<defs>`, SEO meta, includes `_how_to_play.html`), `index.html`, `room.html`, `legal.html` + `contact/privacy/terms/credits.html`, `_site_footer.html`, `sitemap.xml`.
- `src/set_game/static/js/` — `game.js` (room controller, ~1800 lines), `home.js`, `cards.js` (SVG cards, palette), `audio.js` (`SetAudio`), `rules.js`, `vendor/socket.io.min.js`.
- `src/set_game/static/css/style.css` — all styles (card colors as `--card-red/green/purple`); `static/img/` — favicon, social card.
- `tests/` — pytest modules, one per backend layer plus `test_seo.py` and `test_main.py`.
- No `docs/`, `scripts/`, `.github/`, or Docker files.

## Development Commands

```bash
uv sync                                   # install (Python >=3.12, dev group included)
uv run python main.py [--host H --port P] # dev server (SET_HOST/SET_PORT env fallback; default 0.0.0.0:5000)
uv run pytest                             # full suite
uv run pytest tests/test_game.py::test_invalid_set_penalizes_and_locks_out
uv run pytest -k <substring>
uv run ruff check main.py src tests
uv run ruff format --check main.py src tests
uv run mypy main.py src tests
TAILWINDCSS_VERSION=v4.3.5 uv run tailwindcss -i src/set_game/styles/app.css -o src/set_game/static/css/style.css --minify  # rebuild CSS
```

Production (README): `uv sync --frozen --no-dev`, then `SET_ENV=production SECRET_KEY=… uv run --frozen --no-dev gunicorn --worker-class gthread --workers 1 --threads 100 --bind 127.0.0.1:8000 'set_game.app:create_app()'`. **Exactly one worker** — state is in-process. `main.py` refuses `SET_ENV=production`.

Env vars (all read in `app.py`): `SET_HOST`, `SET_PORT`, `SET_ENV`, `SECRET_KEY` (required in production; random per-process otherwise), `SET_TRUSTED_HOSTS` (stored in `app.config["TRUSTED_HOSTS"]`; nothing else reads it).

## Code Conventions & Common Patterns

- Ruff and mypy run with **defaults** (no `[tool.*]` tables in `pyproject.toml`); keep code ruff-format clean and mypy-clean including tests.
- Game methods return string tokens asserted verbatim by tests (`"resolved-valid"`, `"resolved-invalid"`, `"expired"`, `"selection pending"`, `"passed-dealt"`, `"revealing"`, `"locked out"`, …). Renaming one is a breaking change — grep `tests/`.
- Game methods take an explicit `now` (monotonic float) for deterministic tests; use `is None` (not falsy) checks for it (`drop_stale_disconnects(now=0)` is a tested case).
- Validation constants: names 1–20 printable chars (no `\r\n\t`); `PLAYER_ID_RE` 16–128 chars, `PLAYER_TOKEN_RE` 32–128; `MAX_PLAYERS=8`, `MIN_PLAYERS_TO_START=2`, `BOARD_MIN=12`. Room codes: 10 chars from `CODE_ALPHABET` (no `0/O/1/I/L`), `MAX_ROOMS=1000`, `RoomCapacityError`.
- `configure_bot` detects a full room by matching the exception text `"room full"` (stringly-typed); keep messages in sync if touched.
- Frontend: single `DOMContentLoaded` closure per page; push-only via Socket.IO (no polling); client connects `transports: ["websocket","polling"], tryAllTransports: true`. Per-frame countdown writers must use `setTextIfChanged`/`setAttributeIfChanged`. `syncBoard` reconciles by `data-code` (keyed diff, enables FLIP animation) — never replace with `innerHTML` wipes. Buttons ignore `e.detail > 1`; keyboard handlers ignore `e.repeat`.
- Always reference assets via `url_for('static', ...)`: an `app.url_defaults` hook appends `?v=<12-hex sha256>`; matching `v` ⇒ `immutable` 1-year cache. Never hard-code `/static/`.
- CSP: `script-src 'self'` — **no inline scripts**; `style-src` allows inline. Put JS in `static/js/`.
- Global `[hidden] { display: none !important; }` in `style.css` — toggle visibility with the `hidden` property; no per-selector overrides needed.
- Browser storage — sessionStorage: `set_nickname`, `set_player_id_<CODE>`, `set_player_token_<CODE>`; localStorage: `set_muted`, `set_card_palette`, `set_color_marks`. `templates/privacy.html` states factual claims about this; update it whenever storage, cookies, tokens, or retention change.
- Room codes appear as the `/room/<code>` URL; the waiting room also shows a spaced code (`#invite-code`) and invite link. Games are listed/joined by `Game.title` (derived from the host name). The home page code-entry label is visually hidden.
- Static info pages (`/contact`, `/privacy`, `/terms`, `/credits`) use `legal.html`; footer (`_site_footer.html`) shows on home + these pages only, never in a room. `CONTACT_EMAIL` lives in `app.py`.
- Commit style: capitalized sentence-style subject, no conventional-commit prefix, `- ` bullet body per area; README, code, and tests usually change together.

## Important Files

- `main.py` — CLI entry; `src/set_game/app.py` — `create_app()`, routes (`/`, `/room/<code>`, `/healthz`, `/robots.txt`, `/sitemap.xml`, info pages), security headers, `ProxyFix`+HSTS in production, reaper start.
- `src/set_game/game.py` — constants (lines ~38–44), `_resolve_valid_set`, `_resolve_no_set_vote`, `_penalize`, `_finish`, `snapshot()`.
- `src/set_game/events.py` — handlers, `_watch_*` timers, bot scheduling, `_reap_room`, rate limiting, `_sid_index` seat model.
- `src/set_game/deck.py`, `bot.py` (`PROFILES`: easy 10–15s/0.50, medium 6–10s/0.70, hard 3.5–6s/0.85 delay/accuracy), `rooms.py`.
- `pyproject.toml`, `uv.lock`, `.python-version` (3.12), `.mcp.json` (Playwright MCP via `npx @playwright/mcp@latest`, for browser UI checks), `README.md`, `CLAUDE.md`.

## Runtime/Tooling Preferences

- Python ≥3.12 managed with **uv** (never pip/venv by hand); commit `uv.lock`.
- Dependencies: flask, flask-compress, flask-socketio, simple-websocket (WebSocket in threading mode), gunicorn (prod). Dev: pytest, ruff, mypy, types-flask-socketio.
- No Node/JS toolchain, bundler, or JS linter; JS is edited in place. CSS source is `src/set_game/styles/app.css`; `static/css/style.css` is generated — never edit it; rebuild after changing templates, JS class strings, or app.css. Node is needed only for the Playwright MCP.
- Don't add eventlet/gevent or multi-worker/multi-instance deployment without moving state out of process (e.g. Redis).

## Testing & QA

- pytest only; no `conftest.py`, no config section, no coverage tooling. Tests: `test_deck.py` (cross-checks `is_set` against brute force), `test_game.py` (pure rules; helper `make_game(seed, n_players)`), `test_events.py` (Socket.IO via `socketio.test_client(app)`), `test_bot.py`, `test_seo.py` (HTTP via `app.test_client()`), `test_main.py`.
- Naming: `test_<subject>_<expected_outcome>`, plain functions, no classes.
- Time control: no fake clock — pass explicit `now` into `Game` methods and use offsets from `BUZZ_SECONDS` etc. Event layer: `monkeypatch` `events._socketio_sleep` (no-op), `socketio.start_background_task` (run inline or capture), `events.reaction_delay` (→ 0.0).
- Socket tests: `client.get_received()` drains the buffer (flush after join); assert errors via `action_error` payload `message`; assert state on `registry.create_room()`'s `Game` too. **Always** `try/finally` → `client.disconnect()` + `registry.remove(game.room_code)`; `registry` and `socketio` are process singletons and leaked rooms contaminate later tests.
- Seed-coupled tests: `seed=2` (valid set), `seed=3` (invalid triple), `Random(2)` in `test_bot.py`. Changing shuffle/deal order breaks them (often as `TypeError` on `a, b, c = None`).
- `test_seo.py` pins exact `<title>`, canonical markup/whitespace, `hello@shreyas.com`, and `http://localhost` — template edits can break it.
- Behavior change ⇒ add/adjust a test beside the closest existing one. Known gaps: no concurrency tests, no real `_watch_*` sleeper tests, no test for `run()` refusing `SET_ENV=production`.
- UI changes: verify in a real browser (two tabs/windows at `http://localhost:5000`); tests don't cover JS.
