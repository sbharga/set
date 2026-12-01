"""Socket.IO event handlers: translate client actions into `Game` calls
and broadcast the results. This module owns no game rules itself -- see
`game.py` for those -- it only does transport plumbing:

  * mapping a socket session id (sid) to (room_code, player_id)
  * calling into `Game` under its lock
  * broadcasting the resulting events to the right Socket.IO room
  * scheduling the server-authoritative expiry watches for the buzz
    window, per-player lockouts, and the shared set-reveal freeze

Every handler holds `game.lock` across its whole "decide, mutate, build
the broadcast payload" span (see the concurrency note in game.py) -- with
"threading" async mode, two players' actions in the same room run on real
OS threads and can genuinely interleave. Emitting while holding the lock
is fine: Socket.IO emits just queue onto a buffer, they don't block on a
client round trip, so lock hold time stays negligible.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from typing import Protocol, cast

from flask import current_app, request
from flask_socketio import emit
from flask_socketio import join_room as sio_join_room

from .app import socketio
from .bot import BOT_PLAYER_ID, BotDifficulty, choose_action, reaction_delay
from .game import (
    BUZZ_SECONDS,
    MAX_PLAYERS,
    SELECTION_PREVIEW_SECONDS,
    Game,
    Phase,
)
from .rooms import RoomCapacityError, is_valid_room_code, registry

logger = logging.getLogger(__name__)

MIN_PLAYERS_TO_START = 2
REAPER_INTERVAL_SECONDS = 5
# A just-created room has no players yet (the creator seats themselves a
# moment later, after their client redirects to /room/<code>). Give a
# freshly created room this much grace before the reaper is allowed to
# collect it for being empty, so a slow redirect doesn't race the reaper.
ROOM_CREATION_GRACE_SECONDS = REAPER_INTERVAL_SECONDS * 2
MAX_CONNECTIONS_PER_IP = 32
ROOM_CREATIONS_PER_IP = 10
ROOM_CREATION_WINDOW_SECONDS = 600
PUBLIC_GAMES_ROOM = "public-games"  # lowercase/hyphen: can never equal a room code
MAX_PUBLIC_GAMES_LISTED = 50
PUBLIC_GAMES_INTERVAL_SECONDS = 1
TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TURNSTILE_TIMEOUT_SECONDS = 10
MAX_TURNSTILE_TOKEN_LENGTH = 2048
HUMAN_CHECK_REQUIRED = "Confirm you’re human to take a seat."
HUMAN_CHECK_FAILED = "We couldn’t confirm you’re human. Please try again."
REMOVED_BY_HOST = "You were removed from this game by its host."

# sid -> (room_code, player_id), so disconnect handlers know who left
# without the client having to tell us (it can't, once it's gone).
_sid_index: dict[str, tuple[str, str]] = {}
# Serializes membership changes across the sid index and the corresponding
# Game player record. Without one lock spanning both, a reconnect can attach
# a new socket between the old socket's index removal and disconnect update,
# causing the old handler to mark the newly reconnected player offline.
_membership_lock = threading.RLock()
_background_lock = threading.Lock()
_background_started = False
# A tiny in-process guard against accidental key-repeat and abusive clients.
# It limits mutating game events and room creation/join; 30/s is far above
# any legitimate reconnect rate, and no cross-room/global lock is held while
# game logic runs. The same leaf lock guards the per-IP connection counts and
# room-creation windows.
_action_rate_lock = threading.Lock()
_action_windows: dict[str, deque[float]] = {}
MAX_MUTATIONS_PER_SECOND = 30
_sid_ips: dict[str, str] = {}
_connections_by_ip: dict[str, int] = {}
_room_creations_by_ip: dict[str, deque[float]] = {}
# Guards the last broadcast home-page list; also a leaf lock.
_public_games_lock = threading.Lock()
_last_public_games: dict | None = None


class _SocketIORequest(Protocol):
    sid: str


def _request_sid() -> str:
    """Return Flask-SocketIO's request-scoped session identifier."""
    return cast(_SocketIORequest, request).sid


def _now() -> float:
    return time.monotonic()


def _socketio_sleep(seconds: float) -> None:
    """Sleep through Socket.IO; its third-party stub incorrectly requires int."""
    socketio.sleep(seconds)  # type: ignore[arg-type]


PLAYER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
PLAYER_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


def _text_field(data: object, key: str) -> str:
    """Return a stripped string field from an untrusted event payload."""
    if not isinstance(data, dict):
        return ""
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ""


def _valid_name(name: str) -> bool:
    return 1 <= len(name) <= 20 and all(
        char.isprintable() and char not in "\r\n\t" for char in name
    )


def _credential_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _allow_mutation(sid: str) -> bool:
    now = _now()
    with _action_rate_lock:
        window = _action_windows.setdefault(sid, deque())
        while window and window[0] <= now - 1:
            window.popleft()
        if len(window) >= MAX_MUTATIONS_PER_SECOND:
            return False
        window.append(now)
        return True


def _players_payload(game: Game, now: float) -> dict:
    return {
        "title": game.title,
        "is_public": game.is_public,
        "bot_difficulty": (game.bot_difficulty.value if game.bot_difficulty else None),
        "players": [p.to_dict(now) for p in game.players.values()],
        "winner_ids": list(game.winner_ids),
        "no_set_vote": {
            "voters": sorted(game.no_set_votes),
            "needed": game.no_set_votes_needed(),
        },
    }


def _emit_players_updated(game: Game, now: float) -> None:
    """Broadcast membership/score metadata without re-sending the board."""
    with game.lock:
        payload = _players_payload(game, now)
        socketio.emit("players_updated", payload, to=game.room_code)


def _error(message: str, code: str | None = None) -> None:
    payload = {"message": message}
    if code:
        payload["code"] = code
    emit("action_error", payload)


_REJECTION_MESSAGES = {
    "unknown player": "You are no longer in this game.",
    "game not in progress": "The match isn’t in progress.",
    "spectating": "You’re watching this match.",
    "revealing": "Wait until the cards are available again.",
    "already locked": "Someone else is choosing cards.",
    "locked out": "You’re locked out for a moment.",
    "not your buzz": "Only the player who called SET can choose cards.",
    "expired": "Your time to choose cards ran out.",
    "card not on board": "That card is no longer on the board.",
    "selection pending": "Your set is already being checked.",
}


def _rejection_message(reason: str) -> str:
    return _REJECTION_MESSAGES.get(reason, "That action isn’t available right now.")


def _mutation_allowed() -> bool:
    if _allow_mutation(_request_sid()):
        return True
    _error("Too many actions. Please slow down.")
    return False


def _client_ip() -> str:
    # `socketio.init_app` wraps the WSGI app *outside* ProxyFix, so Socket.IO
    # handlers see the reverse proxy's address as `remote_addr`; behind
    # Cloudflare the real client address is in CF-Connecting-IP.
    if current_app.config.get("TRUST_CF_CONNECTING_IP"):
        try:
            return str(
                ipaddress.ip_address(
                    request.headers.get("CF-Connecting-IP", "").strip()
                )
            )
        except ValueError:
            pass
    return request.remote_addr or "unknown"


def _allow_room_creation(ip: str) -> bool:
    now = _now()
    with _action_rate_lock:
        window = _room_creations_by_ip.setdefault(ip, deque())
        while window and window[0] <= now - ROOM_CREATION_WINDOW_SECONDS:
            window.popleft()
        if len(window) >= ROOM_CREATIONS_PER_IP:
            return False
        window.append(now)
        return True


def _prune_room_creation_windows(now: float) -> None:
    with _action_rate_lock:
        for ip in [
            ip
            for ip, window in _room_creations_by_ip.items()
            if not window or window[-1] <= now - ROOM_CREATION_WINDOW_SECONDS
        ]:
            del _room_creations_by_ip[ip]


def _turnstile_enabled() -> bool:
    return bool(current_app.config.get("TURNSTILE_SECRET_KEY"))


def _verify_turnstile(token: str, action: str, remote_ip: str) -> bool:
    """Check a Turnstile token with Cloudflare, failing closed.

    Does network I/O for up to TURNSTILE_TIMEOUT_SECONDS: never call it while
    holding a lock. The token and secret are never logged.
    """
    if not token or len(token) > MAX_TURNSTILE_TOKEN_LENGTH:
        return False
    body = urllib.parse.urlencode(
        {
            "secret": current_app.config.get("TURNSTILE_SECRET_KEY", ""),
            "response": token,
            "remoteip": remote_ip,
        }
    ).encode()
    req = urllib.request.Request(
        TURNSTILE_VERIFY_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=TURNSTILE_TIMEOUT_SECONDS) as resp:
            result = json.load(resp)
    except (OSError, ValueError):
        logger.warning("Turnstile siteverify failed", exc_info=True)
        return False
    if not isinstance(result, dict) or result.get("success") is not True:
        logger.info("Turnstile rejected %s: unsuccessful", action)
        return False
    if result.get("action") != action:
        logger.info("Turnstile rejected %s: action mismatch", action)
        return False
    trusted_hosts = current_app.config.get("TRUSTED_HOSTS")
    if trusted_hosts and result.get("hostname") not in trusted_hosts:
        logger.info("Turnstile rejected %s: hostname mismatch", action)
        return False
    return True


def _public_games_payload() -> dict:
    rows = []
    for code in registry.all_room_codes():
        game = registry.get(code)
        if not game:
            continue
        with game.lock:
            entry = game.public_listing()
        if entry:
            rows.append((game.created_at, entry))
    rows.sort(key=lambda row: (row[1]["phase"] != "lobby", -row[0]))
    return {"games": [entry for _, entry in rows[:MAX_PUBLIC_GAMES_LISTED]]}


def _broadcast_public_games() -> None:
    global _last_public_games
    payload = _public_games_payload()
    with _public_games_lock:
        if payload == _last_public_games:
            return
        _last_public_games = payload
    socketio.emit("public_games", payload, to=PUBLIC_GAMES_ROOM)


def _card(code: int) -> dict:
    from .deck import Card

    return Card.from_code(code).to_dict()


def _emit_no_set_vote(
    game: Game, *, player_id: str | None = None, voted: bool | None = None
) -> None:
    socketio.emit(
        "no_set_vote",
        {
            "voters": sorted(game.no_set_votes),
            "needed": game.no_set_votes_needed(),
            "player_id": player_id,
            "voted": voted,
        },
        to=game.room_code,
    )


def _emit_no_set_pass(
    game: Game, now: float, board_before: list[int], result: str
) -> None:
    """Emits the follow-up event for a no-set vote that just went unanimous
    -- shared by the direct vote handler and the "settle" re-check below."""
    if result == "passed-dealt":
        added = [c for c in game.board if c not in board_before]
        socketio.emit(
            "cards_dealt",
            {
                "board": [_card(c) for c in game.board],
                "added": added,
                "deck_remaining": len(game.deck_remaining),
                "players": [p.to_dict(now) for p in game.players.values()],
            },
            to=game.room_code,
        )
    elif result == "passed-game-over":
        socketio.emit("game_over", game.snapshot(now), to=game.room_code)


def _settle_no_set_vote(game: Game, now: float) -> None:
    """Re-check a pending no-set vote after something that unblocks it just
    happened without the vote itself changing -- a voter disconnected
    (shrinking the electorate) or an active buzz/reveal window just ended
    (votes are blocked while one is in progress). No-op unless a vote is
    actually pending and has now become unanimous."""
    with game.lock:
        board_before = list(game.board)
        result = game.recheck_no_set_vote(now)
        if result:
            _emit_no_set_vote(game)
            _emit_no_set_pass(game, now, board_before, result)


# --- computer player -------------------------------------------------------


def _schedule_bot_action(game: Game) -> None:
    """Start one guarded think timer when the board is available to the bot."""
    with game.lock:
        now = _now()
        bot_player = game.bot_player
        difficulty = game.bot_difficulty
        if (
            not bot_player
            or not difficulty
            or game.bot_action_pending
            or game.can_buzz(BOT_PLAYER_ID, now) is not None
        ):
            return
        generation = game.invalidate_bot_action()
        game.bot_action_pending = True
        expected_board = tuple(game.board)
        delay = reaction_delay(difficulty, game.bot_rng)
        socketio.start_background_task(
            _run_bot_action,
            game.room_code,
            generation,
            expected_board,
            difficulty,
            delay,
        )


def _run_bot_action(
    room_code: str,
    generation: int,
    expected_board: tuple[int, ...],
    difficulty: BotDifficulty,
    delay: float,
) -> None:
    _socketio_sleep(delay)
    game = registry.get(room_code)
    if not game:
        return

    buzz_deadline = None
    bot_cards = None
    with game.lock:
        if (
            game.bot_action_generation != generation
            or not game.bot_action_pending
            or game.bot_difficulty != difficulty
            or tuple(game.board) != expected_board
        ):
            return
        game.bot_action_pending = False
        now = _now()
        if game.can_buzz(BOT_PLAYER_ID, now) is not None:
            return
        decision = choose_action(game.board, difficulty, game.bot_rng)
        if decision.is_no_set_vote:
            if BOT_PLAYER_ID in game.no_set_votes:
                return
            board_before = list(game.board)
            result = game.toggle_no_set_vote(BOT_PLAYER_ID, now)
            if result in ("voted", "unvoted"):
                _emit_no_set_vote(
                    game,
                    player_id=BOT_PLAYER_ID,
                    voted=result == "voted",
                )
            elif result in ("passed-dealt", "passed-game-over"):
                _emit_no_set_vote(game, player_id=BOT_PLAYER_ID, voted=True)
                _emit_no_set_pass(game, now, board_before, result)
                if result == "passed-dealt":
                    _schedule_bot_action(game)
            return

        bot_cards = decision.cards
        buzz_generation = game.invalidate_bot_action()
        buzz = game.start_buzz(BOT_PLAYER_ID, now)
        buzz_deadline = buzz.deadline
        socketio.emit(
            "buzz_started",
            {
                "player_id": BOT_PLAYER_ID,
                "name": bot_player.name
                if (bot_player := game.bot_player)
                else "SET Bot",
                "remaining_ms": int(BUZZ_SECONDS * 1000),
                "duration_ms": int(BUZZ_SECONDS * 1000),
            },
            to=room_code,
        )

    if buzz_deadline is not None and bot_cards is not None:
        socketio.start_background_task(
            _watch_buzz_timeout, room_code, BOT_PLAYER_ID, buzz_deadline
        )
        socketio.start_background_task(
            _bot_select_cards, room_code, buzz_generation, bot_cards
        )


def _bot_select_cards(
    room_code: str,
    generation: int,
    cards: tuple[int, int, int],
) -> None:
    for card_code in cards:
        _socketio_sleep(0.22)
        game = registry.get(room_code)
        if not game:
            return
        preview_task = None
        with game.lock:
            if game.bot_action_generation != generation:
                return
            original_deadline = game.buzz.deadline if game.buzz else None
            result = game.select(
                BOT_PLAYER_ID, card_code, _now(), defer_resolution=True
            )
            if result not in ("selected", "selection-complete"):
                return
            socketio.emit(
                "card_selected",
                {
                    "player_id": BOT_PLAYER_ID,
                    "card": card_code,
                    "selected": True,
                },
                to=room_code,
            )
            if result == "selection-complete":
                assert game.buzz is not None
                replacement_deadline = (
                    game.buzz.deadline
                    if game.buzz.deadline != original_deadline
                    else None
                )
                preview_task = (
                    (
                        game.buzz.selection[0],
                        game.buzz.selection[1],
                        game.buzz.selection[2],
                    ),
                    replacement_deadline,
                )

        if preview_task:
            expected_cards, replacement_deadline = preview_task
            socketio.start_background_task(
                _resolve_selection_after_preview,
                room_code,
                BOT_PLAYER_ID,
                expected_cards,
            )
            if replacement_deadline is not None:
                socketio.start_background_task(
                    _watch_buzz_timeout,
                    room_code,
                    BOT_PLAYER_ID,
                    replacement_deadline,
                )


# --- private room membership -------------------------------------------


@socketio.on("create_room")
def on_create_room(data=None):
    if not _mutation_allowed():
        return
    # The name only gates the client flow; the creator seats themselves
    # after redirecting to /room/<code>.
    name = _text_field(data, "name")
    if not _valid_name(name):
        return _error("Enter a nickname using up to 20 printable characters.")
    is_public = isinstance(data, dict) and data.get("public") is True
    ip = _client_ip()
    # The rate limit runs before Turnstile, so a bot's failed attempts also
    # use up its IP quota and outbound siteverify calls stay bounded.
    if not _allow_room_creation(ip):
        return _error(
            "You’ve created several games recently. Please try again in a few minutes."
        )
    if _turnstile_enabled() and not _verify_turnstile(
        _text_field(data, "turnstile_token"), "create_room", ip
    ):
        return _error(HUMAN_CHECK_FAILED, code="verification_failed")
    try:
        game = registry.create_room(is_public=is_public)
    except RoomCapacityError:
        return _error("The server is full right now. Please try again in a minute.")
    emit("room_created", {"room_code": game.room_code})


@socketio.on("join_room")
def on_join_room(data=None):
    room_code = _text_field(data, "room_code").upper()
    name = _text_field(data, "name")
    player_id = _text_field(data, "player_id")
    player_token = _text_field(data, "player_token")

    if not _mutation_allowed():
        return
    if not _valid_name(name):
        return _error("Enter a nickname using up to 20 printable characters.")
    if not PLAYER_ID_RE.fullmatch(player_id) or not PLAYER_TOKEN_RE.fullmatch(
        player_token
    ):
        return _error("Invalid player credentials. Refresh the page and try again.")
    if player_id == BOT_PLAYER_ID:
        return _error("Invalid player credentials. Refresh the page and try again.")
    if not is_valid_room_code(room_code):
        return _error("That invite code is invalid.")

    ip = _client_ip()
    token = _text_field(data, "turnstile_token")
    verified = False
    if _turnstile_enabled():
        # Only a new seat needs the human check; a reconnect proves itself
        # with its credentials. No lock is held across the network call.
        peek = registry.get(room_code)
        if peek:
            with peek.lock:
                needs_check = player_id not in peek.players
            if needs_check:
                if not token:
                    return _error(HUMAN_CHECK_REQUIRED, code="verification_required")
                if not _verify_turnstile(token, "join_room", ip):
                    return _error(HUMAN_CHECK_FAILED, code="verification_failed")
                verified = True

    auth_digest = _credential_digest(player_token)
    sid = _request_sid()
    stale_sid = None
    with _membership_lock:
        attached = _sid_index.get(sid)
        if attached and attached != (room_code, player_id):
            return _error("This browser is already in another player seat.")
        game = registry.get(room_code)
        if not game:
            return _error("This game no longer exists.")
        with game.lock:
            existing = game.players.get(player_id)
            # A housemate's existing seat is never IP-blocked.
            if game.is_blocked(auth_digest, ip if not existing else None):
                return _error(REMOVED_BY_HOST)
            # Covers a seat reaped between the peek above and this lock.
            if not existing and _turnstile_enabled() and not verified:
                return _error(HUMAN_CHECK_REQUIRED, code="verification_required")
            if existing and not hmac.compare_digest(existing.auth_digest, auth_digest):
                return _error("This player seat belongs to another browser.")
            if not existing and len(game.players) >= MAX_PLAYERS:
                return _error(f"This game already has {MAX_PLAYERS} players.")
            # A duplicated tab can carry the same private credentials.
            # Retire its older socket (after the locks are released, since
            # Engine.IO's disconnect can block on a slow socket); otherwise
            # that stale socket's later disconnect would mark the newly
            # connected player offline (and could even forfeit their buzz).
            previous_sid = existing.sid if existing and existing.connected else None
            game.add_player(player_id, sid, name, auth_digest)
            # Subscribe before taking the recovery snapshot. Holding the game
            # lock prevents a targeted room event from slipping into the gap.
            sio_join_room(game.room_code)
            snapshot = game.snapshot(_now())
            if previous_sid and previous_sid != sid:
                _sid_index.pop(previous_sid, None)
                stale_sid = previous_sid
            _sid_index[sid] = (game.room_code, player_id)
            emit("joined", {"player_id": player_id, "room_code": game.room_code})
            # A joining browser needs a complete recovery snapshot, but existing
            # players only need the small player-list delta.
            emit("room_state", snapshot)
            _emit_players_updated(game, _now())
    if stale_sid:
        socketio.server.disconnect(stale_sid, namespace="/")


@socketio.on("connect")
def on_connect(auth=None):
    ip = _client_ip()
    sid = _request_sid()
    with _action_rate_lock:
        if _connections_by_ip.get(ip, 0) >= MAX_CONNECTIONS_PER_IP:
            # Returning False refuses the connection (client: connect_error).
            return False
        _connections_by_ip[ip] = _connections_by_ip.get(ip, 0) + 1
        _sid_ips[sid] = ip
    return None


@socketio.on("disconnect")
def on_disconnect():
    sid = _request_sid()
    with _action_rate_lock:
        _action_windows.pop(sid, None)
        ip = _sid_ips.pop(sid, None)
        if ip:
            remaining = _connections_by_ip.get(ip, 0) - 1
            if remaining > 0:
                _connections_by_ip[ip] = remaining
            else:
                _connections_by_ip.pop(ip, None)
    with _membership_lock:
        entry = _sid_index.pop(sid, None)
        if not entry:
            return
        room_code, player_id = entry
        game = registry.get(room_code)
        if not game:
            return

        now = _now()
        with game.lock:
            was_buzzing = bool(game.buzz and game.buzz.player_id == player_id)
            lockout_deadline = game.mark_disconnected(player_id, now)
            _emit_players_updated(game, now)
            if was_buzzing:
                # mark_disconnected() clears the buzz same as any other forfeit;
                # emit the granular state transition rather than re-sending a board.
                socketio.emit("buzz_ended", {}, to=room_code)
            _settle_no_set_vote(game, now)
            _schedule_bot_action(game)
    if lockout_deadline is not None:
        socketio.start_background_task(
            _watch_lockout, room_code, player_id, lockout_deadline
        )


@socketio.on("kick_player")
def on_kick_player(data=None):
    """Allow the current host to permanently remove another room identity."""
    if not _mutation_allowed():
        return
    sid = _request_sid()
    found = _require_room(sid)
    if not found:
        return
    game, host_id = found
    target_id = _text_field(data, "player_id")
    if not PLAYER_ID_RE.fullmatch(target_id):
        return _error("Invalid player.")
    if target_id == host_id:
        return _error("The host cannot remove themselves.")

    with _membership_lock:
        # Re-check membership while holding the same lock used by reconnect
        # and disconnect, so a stale host socket cannot kick after it lost
        # its seat to a newer tab.
        if _sid_index.get(sid) != (game.room_code, host_id):
            return _error("You are no longer in this game.")
        with game.lock:
            host = game.players.get(host_id)
            target = game.players.get(target_id)
            if not host or not host.is_host:
                return _error("Only the host can remove players.")
            if not target:
                return _error("That player is no longer in this game.")
            if target.is_bot:
                return _error("Use the bot setting to remove the bot.")
            target_sid = target.sid if target.connected else None
            was_buzzing = bool(game.buzz and game.buzz.player_id == target_id)
            target_ip = None
            if game.is_public and target_sid:
                with _action_rate_lock:
                    target_ip = _sid_ips.get(target_sid)
            game.remove_player(target_id, block_ip=target_ip)
            if target_sid:
                _sid_index.pop(target_sid, None)
            _emit_players_updated(game, _now())
            if was_buzzing:
                socketio.emit("buzz_ended", {}, to=game.room_code)
            _settle_no_set_vote(game, _now())
            _schedule_bot_action(game)

    if target_sid:
        socketio.emit(
            "removed_from_room",
            {"message": REMOVED_BY_HOST},
            to=target_sid,
        )
        socketio.server.disconnect(target_sid, namespace="/")


# --- game lifecycle --------------------------------------------------------


def _require_room(sid: str) -> tuple[Game, str] | None:
    with _membership_lock:
        entry = _sid_index.get(sid)
    if not entry:
        _error("You are not in a game.")
        return None
    room_code, player_id = entry
    game = registry.get(room_code)
    if not game:
        _error("This game no longer exists.")
        return None
    return game, player_id


def _is_current_socket(game: Game, player_id: str, sid: str) -> bool:
    """Reject an action already in flight when a newer tab takes the seat."""
    player = game.players.get(player_id)
    if player and player.connected and player.sid == sid:
        return True
    _error("You are no longer in this game.")
    return False


@socketio.on("configure_bot")
def on_configure_bot(data=None):
    if not _mutation_allowed():
        return
    sid = _request_sid()
    found = _require_room(sid)
    if not found:
        return
    game, player_id = found
    value = _text_field(data, "difficulty").lower()
    if value not in {"none", *(difficulty.value for difficulty in BotDifficulty)}:
        return _error("Choose a valid bot difficulty.")
    difficulty = None if value == "none" else BotDifficulty(value)

    with game.lock:
        if not _is_current_socket(game, player_id, sid):
            return
        player = game.players.get(player_id)
        if not player or not player.is_host:
            return _error("Only the host can change the bot.")
        if game.phase != Phase.LOBBY:
            return _error("The bot can only be changed in the waiting room.")
        try:
            game.configure_bot(difficulty)
        except ValueError as exc:
            if str(exc) == "room full":
                return _error(f"This game already has {MAX_PLAYERS} players.")
            return _error("The bot could not be changed.")
        _emit_players_updated(game, _now())


@socketio.on("set_visibility")
def on_set_visibility(data=None):
    if not _mutation_allowed():
        return
    sid = _request_sid()
    found = _require_room(sid)
    if not found:
        return
    game, player_id = found
    value = data.get("public") if isinstance(data, dict) else None
    if not isinstance(value, bool):
        return _error("Choose public or private.")

    with game.lock:
        if not _is_current_socket(game, player_id, sid):
            return
        player = game.players.get(player_id)
        if not player or not player.is_host:
            return _error("Only the host can change who can find this game.")
        game.is_public = value
        _emit_players_updated(game, _now())


@socketio.on("watch_public_games")
def on_watch_public_games():
    if not _mutation_allowed():
        return
    sio_join_room(PUBLIC_GAMES_ROOM)
    emit("public_games", _public_games_payload())


@socketio.on("start_game")
def on_start_game():
    if not _mutation_allowed():
        return
    sid = _request_sid()
    found = _require_room(sid)
    if not found:
        return
    game, player_id = found

    with game.lock:
        if not _is_current_socket(game, player_id, sid):
            return
        player = game.players.get(player_id)
        if not player or not player.is_host:
            return _error("Only the host can start the match.")
        if game.phase == Phase.PLAYING:
            return _error("A match is already in progress.")
        if len(game.active_players()) < MIN_PLAYERS_TO_START:
            return _error(f"Need at least {MIN_PLAYERS_TO_START} players to start.")
        game.start()
        snapshot = game.snapshot(_now())
        socketio.emit("game_started", snapshot, to=game.room_code)
        _schedule_bot_action(game)


@socketio.on("play_again")
def on_play_again():
    if not _mutation_allowed():
        return
    sid = _request_sid()
    found = _require_room(sid)
    if not found:
        return
    game, player_id = found

    with game.lock:
        if not _is_current_socket(game, player_id, sid):
            return
        player = game.players.get(player_id)
        if not player or not player.is_host:
            return _error("Only the host can start another match.")
        if game.phase != Phase.FINISHED:
            return _error("The current match hasn’t finished yet.")
        game.reset_to_lobby()
        socketio.emit("room_state", game.snapshot(_now()), to=game.room_code)


# --- buzz / selection -----------------------------------------------------


@socketio.on("buzz")
def on_buzz():
    if not _mutation_allowed():
        return
    sid = _request_sid()
    found = _require_room(sid)
    if not found:
        return
    game, player_id = found
    now = _now()

    with game.lock:
        if not _is_current_socket(game, player_id, sid):
            return
        reason = game.can_buzz(player_id, now)
        if reason:
            return _error(_rejection_message(reason))
        game.invalidate_bot_action()
        buzz = game.start_buzz(player_id, now)
        player_name = game.players[player_id].name

        socketio.emit(
            "buzz_started",
            {
                "player_id": player_id,
                "name": player_name,
                "remaining_ms": int(BUZZ_SECONDS * 1000),
                "duration_ms": int(BUZZ_SECONDS * 1000),
            },
            to=game.room_code,
        )
    socketio.start_background_task(
        _watch_buzz_timeout, game.room_code, player_id, buzz.deadline
    )


def _watch_buzz_timeout(room_code: str, player_id: str, deadline: float) -> None:
    delay = max(0.0, deadline - _now())
    _socketio_sleep(delay)  # deliberately outside any lock -- this is a real wait
    game = registry.get(room_code)
    if not game:
        return

    lockout_deadline = None
    with game.lock:
        now = _now()
        acted = game.expire_buzz(deadline, now)
        if acted:
            players_payload = [p.to_dict(now) for p in game.players.values()]
            p = game.players.get(player_id)
            lockout_deadline = p.lockout_until if p else None
            socketio.emit(
                "set_rejected",
                {
                    "player_id": player_id,
                    "reason": "timeout",
                    "players": players_payload,
                },
                to=room_code,
            )
            socketio.emit("buzz_ended", {}, to=room_code)
    if acted:
        if lockout_deadline is not None:
            socketio.start_background_task(
                _watch_lockout, room_code, player_id, lockout_deadline
            )
        # The buzz that was blocking any pending no-set vote just ended.
        _settle_no_set_vote(game, _now())
        _schedule_bot_action(game)


def _watch_lockout(room_code: str, player_id: str, deadline: float) -> None:
    """Announces when a player's penalty cooldown has actually expired.

    Without this, clients have no push notification that a lockout is
    over -- they'd only find out on some unrelated broadcast (another
    player's turn, a reconnect), which is the root cause of the button
    getting stuck on "Cooling down..." indefinitely. `expire_lockout`
    re-checks the deadline is still current, so a lockout that was
    superseded by a second offense before this timer fired is a no-op
    here (the later timer will announce it instead).
    """
    delay = max(0.0, deadline - _now())
    _socketio_sleep(delay)
    game = registry.get(room_code)
    if not game:
        return

    with game.lock:
        now = _now()
        acted = game.expire_lockout(player_id, deadline, now)
        if acted:
            players_payload = [p.to_dict(now) for p in game.players.values()]
            socketio.emit(
                "cooldown_ended",
                {"player_id": player_id, "players": players_payload},
                to=room_code,
            )
            _schedule_bot_action(game)


def _watch_reveal(room_code: str, deadline: float) -> None:
    """Announces when the shared set-reveal freeze has ended, so every
    client (finder included) re-enables its buttons at the same instant."""
    delay = max(0.0, deadline - _now())
    _socketio_sleep(delay)
    game = registry.get(room_code)
    if not game:
        return

    with game.lock:
        now = _now()
        acted = game.expire_reveal(deadline, now)
        if acted:
            players_payload = [p.to_dict(now) for p in game.players.values()]
            socketio.emit("reveal_ended", {"players": players_payload}, to=room_code)
            _schedule_bot_action(game)


@socketio.on("select_card")
def on_select_card(data=None):
    if not _mutation_allowed():
        return
    sid = _request_sid()
    found = _require_room(sid)
    if not found:
        return
    game, player_id = found
    card_code = data.get("card") if isinstance(data, dict) else None
    if not isinstance(card_code, int) or isinstance(card_code, bool):
        return _error("Invalid card.")

    now = _now()
    preview_task = None
    with game.lock:
        if not _is_current_socket(game, player_id, sid):
            return
        original_deadline = game.buzz.deadline if game.buzz else None
        result = game.select(player_id, card_code, now, defer_resolution=True)

        if result in ("selected", "deselected", "selection-complete"):
            socketio.emit(
                "card_selected",
                {
                    "player_id": player_id,
                    "card": card_code,
                    "selected": result in ("selected", "selection-complete"),
                },
                to=game.room_code,
            )
            if result == "selection-complete":
                assert game.buzz is not None
                expected_cards = (
                    game.buzz.selection[0],
                    game.buzz.selection[1],
                    game.buzz.selection[2],
                )
                replacement_deadline = (
                    game.buzz.deadline
                    if game.buzz.deadline != original_deadline
                    else None
                )
                preview_task = (
                    game.room_code,
                    player_id,
                    expected_cards,
                    replacement_deadline,
                )
        else:
            _error(_rejection_message(result))

    if preview_task:
        room_code, preview_player_id, expected_cards, replacement_deadline = (
            preview_task
        )
        socketio.start_background_task(
            _resolve_selection_after_preview,
            room_code,
            preview_player_id,
            expected_cards,
        )
        # Selecting the third card may extend a nearly-expired buzz so the
        # preview can finish. Replace the stale original timeout watcher.
        if replacement_deadline is not None:
            socketio.start_background_task(
                _watch_buzz_timeout,
                room_code,
                preview_player_id,
                replacement_deadline,
            )


def _resolve_selection_after_preview(
    room_code: str,
    player_id: str,
    expected_cards: tuple[int, int, int],
) -> None:
    _socketio_sleep(SELECTION_PREVIEW_SECONDS)
    game = registry.get(room_code)
    if not game:
        return

    now = _now()
    game_over_payload = None
    reveal_deadline = 0.0
    lockout_deadline = 0.0
    with game.lock:
        board_before = list(game.board)
        result = game.resolve_selection(player_id, expected_cards, now)
        if result == "resolved-valid":
            removed = [c for c in board_before if c not in game.board]
            added = [c for c in game.board if c not in board_before]
            reveal_deadline = game.reveal_until
            payload = {
                "player_id": player_id,
                "removed": [_card(c) for c in removed],
                "added": [_card(c) for c in added],
                "board": [_card(c) for c in game.board],
                "deck_remaining": len(game.deck_remaining),
                "players": [p.to_dict(now) for p in game.players.values()],
                "reveal_ms": max(0, int((reveal_deadline - now) * 1000)),
            }
            game_over_payload = (
                game.snapshot(now) if game.phase == Phase.FINISHED else None
            )
        elif result == "resolved-invalid":
            lockout_deadline = game.players[player_id].lockout_until
            payload = {
                "player_id": player_id,
                "reason": "invalid",
                "players": [p.to_dict(now) for p in game.players.values()],
            }
        else:
            return
        if result == "resolved-valid":
            socketio.emit("set_claimed", payload, to=room_code)
            socketio.emit("buzz_ended", {}, to=room_code)
            if game_over_payload:
                socketio.emit("game_over", game_over_payload, to=room_code)
        else:
            socketio.emit("set_rejected", payload, to=room_code)
            socketio.emit("buzz_ended", {}, to=room_code)
    if result == "resolved-valid":
        if not game_over_payload:
            socketio.start_background_task(_watch_reveal, room_code, reveal_deadline)
    else:
        socketio.start_background_task(
            _watch_lockout, room_code, player_id, lockout_deadline
        )
        # The buzz that was blocking any pending no-set vote just ended.
        # (The valid-set branch clears votes outright, so it needs no
        # equivalent -- there is nothing left to settle.)
        _settle_no_set_vote(game, _now())
        _schedule_bot_action(game)


@socketio.on("vote_no_set")
def on_vote_no_set():
    """Toggle the caller's vote that the board has no set. Once every
    active player has voted, 3 more cards are dealt (or the match ends if
    the deck is empty) -- see Game.toggle_no_set_vote for the rules."""
    if not _mutation_allowed():
        return
    sid = _request_sid()
    found = _require_room(sid)
    if not found:
        return
    game, player_id = found
    now = _now()

    with game.lock:
        if not _is_current_socket(game, player_id, sid):
            return
        board_before = list(game.board)
        result = game.toggle_no_set_vote(player_id, now)

        if result in ("voted", "unvoted"):
            _emit_no_set_vote(game, player_id=player_id, voted=result == "voted")
        elif result in ("passed-dealt", "passed-game-over"):
            _emit_no_set_vote(game, player_id=player_id, voted=True)
            _emit_no_set_pass(game, now, board_before, result)
            if result == "passed-dealt":
                _schedule_bot_action(game)
        else:
            _error(_rejection_message(result))


# --- background maintenance -------------------------------------------------


def _reap_room(room_code: str, now: float) -> None:
    # Joining and collection are one membership transaction, so a
    # successful join cannot be orphaned from the registry.
    with _membership_lock:
        game = registry.get(room_code)
        if not game:
            return
        with game.lock:
            removed = game.drop_stale_disconnects(now)
            is_empty = (
                not game.human_players()
                and (now - game.created_at) > ROOM_CREATION_GRACE_SECONDS
            )
            if removed:
                _emit_players_updated(game, now)
            if is_empty:
                registry.remove(room_code)


def start_background_tasks(sio) -> None:
    global _background_started
    with _background_lock:
        if _background_started:
            return
        _background_started = True

    def _loop():
        while True:
            sio.sleep(REAPER_INTERVAL_SECONDS)
            now = _now()
            for room_code in registry.all_room_codes():
                try:
                    _reap_room(room_code, now)
                except Exception:
                    logger.exception("Room reaper failed for room %s", room_code)
            _prune_room_creation_windows(now)

    # Diff-and-push from one loop means no individual handler (join,
    # disconnect, kick, phase change, reaper, visibility) has to remember to
    # refresh the home-page list; clients still only receive pushes.
    def _public_games_loop():
        while True:
            sio.sleep(PUBLIC_GAMES_INTERVAL_SECONDS)
            try:
                _broadcast_public_games()
            except Exception:
                logger.exception("Public games broadcast failed")

    sio.start_background_task(_loop)
    sio.start_background_task(_public_games_loop)
