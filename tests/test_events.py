import io
import json
import urllib.error
from random import Random

import pytest

from set_game.app import create_app, socketio
from set_game.bot import BOT_PLAYER_ID
from set_game.game import Phase
from set_game.rooms import RoomCapacityError, registry

PLAYER_ID = "player-identifier-01"
PLAYER_TOKEN = "a" * 64


def join(
    client, room_code, name="Alice", player_id=PLAYER_ID, player_token=PLAYER_TOKEN
):
    client.emit(
        "join_room",
        {
            "room_code": room_code,
            "name": name,
            "player_id": player_id,
            "player_token": player_token,
        },
    )


@pytest.fixture(scope="module")
def app():
    return create_app()


def test_new_socket_for_same_player_retires_stale_connection(app):
    game = registry.create_room()
    first = socketio.test_client(app)
    second = socketio.test_client(app)

    try:
        join(first, game.room_code, player_id=PLAYER_ID)
        first_sid = game.players[PLAYER_ID].sid

        join(second, game.room_code, player_id=PLAYER_ID)

        player = game.players[PLAYER_ID]
        assert player.connected is True
        assert player.sid != first_sid
        assert second.is_connected() is True
        assert first.is_connected() is False
    finally:
        if first.is_connected():
            first.disconnect()
        if second.is_connected():
            second.disconnect()
        registry.remove(game.room_code)


def test_join_sends_full_snapshot_only_to_joiner(app):
    game = registry.create_room()
    first = socketio.test_client(app)
    second = socketio.test_client(app)

    try:
        join(first, game.room_code, player_id="first-player-ident")
        first.get_received()
        join(
            second,
            game.room_code,
            player_id="second-player-iden",
            player_token="b" * 64,
        )

        first_events = [event["name"] for event in first.get_received()]
        second_events = [event["name"] for event in second.get_received()]
        assert "room_state" not in first_events
        assert "players_updated" in first_events
        assert "room_state" in second_events
    finally:
        if first.is_connected():
            first.disconnect()
        if second.is_connected():
            second.disconnect()
        registry.remove(game.room_code)


def test_host_can_kick_but_kicked_identity_cannot_rejoin(app):
    game = registry.create_room()
    host = socketio.test_client(app)
    guest = socketio.test_client(app)
    guest_id = "guest-player-ident"
    guest_token = "c" * 64

    try:
        join(host, game.room_code, player_id="host-player-ident", player_token="d" * 64)
        join(guest, game.room_code, player_id=guest_id, player_token=guest_token)
        host.get_received()
        guest.get_received()

        host.emit("kick_player", {"player_id": guest_id})
        assert guest_id not in game.players
        assert guest.is_connected() is False
        assert "players_updated" in [event["name"] for event in host.get_received()]

        returning_guest = socketio.test_client(app)
        try:
            join(
                returning_guest,
                game.room_code,
                player_id=guest_id,
                player_token=guest_token,
            )
            errors = [
                event
                for event in returning_guest.get_received()
                if event["name"] == "action_error"
            ]
            assert (
                errors[0]["args"][0]["message"]
                == "You were removed from this game by its host."
            )
        finally:
            if returning_guest.is_connected():
                returning_guest.disconnect()
    finally:
        if host.is_connected():
            host.disconnect()
        if guest.is_connected():
            guest.disconnect()
        registry.remove(game.room_code)


def test_rejected_actions_explain_reason_in_plain_words(app):
    game = registry.create_room()
    client = socketio.test_client(app)

    try:
        join(client, game.room_code)
        client.get_received()

        client.emit("buzz")
        errors = [
            event for event in client.get_received() if event["name"] == "action_error"
        ]
        assert errors[0]["args"][0]["message"] == "The match isn’t in progress."

        client.emit("select_card", {"card": 0})
        errors = [
            event for event in client.get_received() if event["name"] == "action_error"
        ]
        assert (
            errors[0]["args"][0]["message"]
            == "Only the player who called SET can choose cards."
        )
    finally:
        if client.is_connected():
            client.disconnect()
        registry.remove(game.room_code)


def test_malformed_card_payload_returns_error_instead_of_crashing_handler(app):
    game = registry.create_room()
    client = socketio.test_client(app)

    try:
        join(client, game.room_code)
        client.get_received()

        client.emit("select_card", {"card": "not-a-card"})

        errors = [
            event for event in client.get_received() if event["name"] == "action_error"
        ]
        assert errors == [
            {
                "name": "action_error",
                "args": [{"message": "Invalid card."}],
                "namespace": "/",
            }
        ]
    finally:
        if client.is_connected():
            client.disconnect()
        registry.remove(game.room_code)


def test_missing_payload_returns_error_instead_of_crashing_handler(app):
    game = registry.create_room()
    client = socketio.test_client(app)

    try:
        join(client, game.room_code)
        client.get_received()

        client.emit("select_card")

        errors = [
            event for event in client.get_received() if event["name"] == "action_error"
        ]
        assert errors[0]["args"][0]["message"] == "Invalid card."
        assert client.is_connected() is True
    finally:
        if client.is_connected():
            client.disconnect()
        registry.remove(game.room_code)


def test_one_socket_cannot_occupy_multiple_player_seats(app):
    first_game = registry.create_room()
    second_game = registry.create_room()
    client = socketio.test_client(app)

    try:
        join(client, first_game.room_code)
        client.get_received()

        join(
            client,
            second_game.room_code,
            player_id="second-player-iden",
            player_token="b" * 64,
        )

        errors = [
            event for event in client.get_received() if event["name"] == "action_error"
        ]
        assert errors[0]["args"][0]["message"] == (
            "This browser is already in another player seat."
        )
        assert list(first_game.players) == [PLAYER_ID]
        assert second_game.players == {}
    finally:
        if client.is_connected():
            client.disconnect()
        registry.remove(first_game.room_code)
        registry.remove(second_game.room_code)


def test_host_can_configure_bot_but_guest_cannot(app):
    game = registry.create_room()
    host = socketio.test_client(app)
    guest = socketio.test_client(app)
    try:
        join(host, game.room_code, player_id="host-bot-config-01")
        join(
            guest,
            game.room_code,
            player_id="guest-bot-config1",
            player_token="b" * 64,
        )
        host.get_received()
        guest.get_received()

        guest.emit("configure_bot", {"difficulty": "hard"})
        assert game.bot_player is None
        errors = [e for e in guest.get_received() if e["name"] == "action_error"]
        assert errors[0]["args"][0]["message"] == "Only the host can change the bot."

        host.emit("configure_bot", {"difficulty": "medium"})
        assert game.bot_difficulty is not None
        assert game.bot_difficulty.value == "medium"
        assert BOT_PLAYER_ID in game.players
        updates = [e for e in host.get_received() if e["name"] == "players_updated"]
        assert updates[-1]["args"][0]["bot_difficulty"] == "medium"

        host.emit("configure_bot", {"difficulty": "none"})
        assert game.bot_player is None
    finally:
        if host.is_connected():
            host.disconnect()
        if guest.is_connected():
            guest.disconnect()
        registry.remove(game.room_code)


def test_one_human_and_hard_bot_play_through_normal_events(app, monkeypatch):
    from set_game import events

    game = registry.create_room()
    game.rng = Random(2)
    game.bot_rng = Random(1)
    host = socketio.test_client(app)

    def run_immediately(target, *args, **kwargs):
        target(*args, **kwargs)

    monkeypatch.setattr(events, "reaction_delay", lambda _difficulty, _rng: 0.0)
    monkeypatch.setattr(events, "_socketio_sleep", lambda _seconds: None)
    monkeypatch.setattr(socketio, "start_background_task", run_immediately)
    try:
        join(host, game.room_code, player_id="solo-bot-host-001")
        host.get_received()
        host.emit("configure_bot", {"difficulty": "hard"})
        host.get_received()

        host.emit("start_game")

        assert game.phase == Phase.PLAYING
        assert game.players[BOT_PLAYER_ID].score == 1
        event_names = [event["name"] for event in host.get_received()]
        assert "game_started" in event_names
        assert "buzz_started" in event_names
        assert event_names.count("card_selected") == 3
        assert "set_claimed" in event_names
        assert "buzz_ended" in event_names
    finally:
        if host.is_connected():
            host.disconnect()
        registry.remove(game.room_code)


def test_bot_votes_when_the_board_has_no_set(monkeypatch):
    from set_game import events
    from set_game.bot import BotDifficulty

    game = registry.create_room()
    game.add_player("human-player-0001", "sid", "Human")
    game.configure_bot(BotDifficulty.EASY)
    game.start()
    game.board = [0, 1]
    game.deck_remaining = [2, 3, 4]

    monkeypatch.setattr(events, "_socketio_sleep", lambda _seconds: None)
    monkeypatch.setattr(
        socketio,
        "start_background_task",
        lambda target, *args, **kwargs: target(*args, **kwargs),
    )
    try:
        events._schedule_bot_action(game)

        assert game.no_set_votes == {BOT_PLAYER_ID}
    finally:
        registry.remove(game.room_code)


def test_stale_bot_thought_cannot_steal_a_human_buzz(monkeypatch):
    from set_game import events
    from set_game.bot import BotDifficulty

    game = registry.create_room()
    human_id = "human-player-0001"
    game.add_player(human_id, "sid", "Human")
    game.configure_bot(BotDifficulty.HARD)
    game.start()
    scheduled = []

    monkeypatch.setattr(
        socketio,
        "start_background_task",
        lambda target, *args, **kwargs: scheduled.append((target, args, kwargs)),
    )
    monkeypatch.setattr(events, "_socketio_sleep", lambda _seconds: None)
    try:
        events._schedule_bot_action(game)
        target, args, kwargs = scheduled.pop()
        game.invalidate_bot_action()
        human_buzz = game.start_buzz(human_id, events._now())

        target(*args, **kwargs)

        assert game.buzz is human_buzz
        assert game.buzz is not None
        assert game.buzz.player_id == human_id
    finally:
        registry.remove(game.room_code)


def test_room_creation_is_refused_once_the_registry_is_full(app, monkeypatch):
    monkeypatch.setattr("set_game.rooms.MAX_ROOMS", len(registry.all_room_codes()))
    with pytest.raises(RoomCapacityError):
        registry.create_room()

    client = socketio.test_client(app)
    try:
        client.emit("create_room", {"name": "Alice"})
        received = client.get_received()
    finally:
        client.disconnect()

    assert [event["name"] for event in received] == ["action_error"]
    assert received[0]["args"][0]["message"] == (
        "The server is full right now. Please try again in a minute."
    )


def _errors(client):
    return [e["args"][0] for e in client.get_received() if e["name"] == "action_error"]


def _disconnect_all(*clients):
    for client in clients:
        if client.is_connected():
            client.disconnect()


def test_watchers_see_public_rooms_but_never_private_ones(app):
    public = registry.create_room(is_public=True)
    private = registry.create_room()
    public_host = socketio.test_client(app)
    private_host = socketio.test_client(app)
    watcher = socketio.test_client(app)
    try:
        join(public_host, public.room_code, player_id="public-host-ident1")
        join(private_host, private.room_code, player_id="private-host-iden1")
        watcher.emit("watch_public_games")
        payloads = [
            e["args"][0] for e in watcher.get_received() if e["name"] == "public_games"
        ]
        games = {g["room_code"]: g for g in payloads[0]["games"]}
        assert private.room_code not in games
        assert games[public.room_code]["players"] == 1
        assert games[public.room_code]["phase"] == "lobby"
        assert "title" not in games[public.room_code]
    finally:
        _disconnect_all(public_host, private_host, watcher)
        registry.remove(public.room_code)
        registry.remove(private.room_code)


def test_only_host_can_change_visibility(app):
    game = registry.create_room()
    host = socketio.test_client(app)
    guest = socketio.test_client(app)
    try:
        join(host, game.room_code, player_id="host-visibility-01")
        join(
            guest,
            game.room_code,
            player_id="guest-visibility-1",
            player_token="b" * 64,
        )
        host.get_received()
        guest.get_received()

        guest.emit("set_visibility", {"public": True})
        assert game.is_public is False
        assert _errors(guest)[0]["message"] == (
            "Only the host can change who can find this game."
        )

        host.emit("set_visibility", {"public": "yes"})
        assert _errors(host)[0]["message"] == "Choose public or private."

        host.emit("set_visibility", {"public": True})
        assert game.is_public is True
        updates = [e for e in host.get_received() if e["name"] == "players_updated"]
        assert updates[-1]["args"][0]["is_public"] is True
    finally:
        _disconnect_all(host, guest)
        registry.remove(game.room_code)


def test_create_room_public_flag(app):
    client = socketio.test_client(app)
    code = None
    try:
        client.emit("create_room", {"name": "Alice", "public": True})
        created = [e for e in client.get_received() if e["name"] == "room_created"]
        code = created[0]["args"][0]["room_code"]
        game = registry.get(code)
        assert game is not None and game.is_public is True
    finally:
        _disconnect_all(client)
        if code:
            registry.remove(code)


def test_new_seat_requires_human_check_but_reconnect_does_not(app, monkeypatch):
    from set_game import events

    monkeypatch.setitem(app.config, "TURNSTILE_SECRET_KEY", "test")
    monkeypatch.setattr(
        events,
        "_verify_turnstile",
        lambda token, action, ip: token == "good" and action == "join_room",
    )
    game = registry.create_room()
    first = socketio.test_client(app)
    second = socketio.test_client(app)
    try:

        def join_with(client, token):
            client.emit(
                "join_room",
                {
                    "room_code": game.room_code,
                    "name": "Alice",
                    "player_id": PLAYER_ID,
                    "player_token": PLAYER_TOKEN,
                    "turnstile_token": token,
                },
            )

        join_with(first, "")
        assert _errors(first)[0]["code"] == "verification_required"
        assert PLAYER_ID not in game.players

        join_with(first, "bad")
        assert _errors(first)[0]["code"] == "verification_failed"
        assert PLAYER_ID not in game.players

        join_with(first, "good")
        assert PLAYER_ID in game.players

        join_with(second, "")
        assert _errors(second) == []
        assert game.players[PLAYER_ID].sid is not None
    finally:
        _disconnect_all(first, second)
        registry.remove(game.room_code)


def test_create_room_requires_human_check_when_enabled(app, monkeypatch):
    from set_game import events

    monkeypatch.setitem(app.config, "TURNSTILE_SECRET_KEY", "test")
    monkeypatch.setattr(
        events,
        "_verify_turnstile",
        lambda token, action, ip: token == "good" and action == "create_room",
    )
    client = socketio.test_client(app)
    code = None
    try:
        client.emit("create_room", {"name": "Alice"})
        assert _errors(client)[0]["code"] == "verification_failed"

        client.emit("create_room", {"name": "Alice", "turnstile_token": "good"})
        created = [e for e in client.get_received() if e["name"] == "room_created"]
        code = created[0]["args"][0]["room_code"]
    finally:
        _disconnect_all(client)
        if code:
            registry.remove(code)


def test_verify_turnstile_fails_closed(app, monkeypatch):
    from set_game import events

    calls = []
    outcome: dict | Exception = {}

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        if isinstance(outcome, Exception):
            raise outcome
        return io.BytesIO(json.dumps(outcome).encode())

    monkeypatch.setattr(events.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setitem(app.config, "TURNSTILE_SECRET_KEY", "test")
    monkeypatch.setitem(app.config, "TRUSTED_HOSTS", ["example.test"])
    good = {"success": True, "action": "join_room", "hostname": "example.test"}

    with app.app_context():
        outcome = good
        assert events._verify_turnstile("tok", "join_room", "203.0.113.7") is True
        outcome = {**good, "action": "create_room"}
        assert events._verify_turnstile("tok", "join_room", "203.0.113.7") is False
        outcome = {**good, "hostname": "evil.test"}
        assert events._verify_turnstile("tok", "join_room", "203.0.113.7") is False
        outcome = urllib.error.URLError("down")
        assert events._verify_turnstile("tok", "join_room", "203.0.113.7") is False

        calls.clear()
        outcome = good
        assert events._verify_turnstile("", "join_room", "203.0.113.7") is False
        assert calls == []


def test_connections_per_ip_are_capped(app, monkeypatch):
    from set_game import events

    monkeypatch.setattr(events, "MAX_CONNECTIONS_PER_IP", 1)
    monkeypatch.setattr(events, "_connections_by_ip", {})
    monkeypatch.setattr(events, "_sid_ips", {})
    first = socketio.test_client(app)
    second = socketio.test_client(app)
    third = None
    try:
        assert first.is_connected() is True
        assert second.is_connected() is False
        first.disconnect()
        third = socketio.test_client(app)
        assert third.is_connected() is True
    finally:
        _disconnect_all(first, second)
        if third:
            _disconnect_all(third)


def test_room_creation_is_rate_limited_per_ip(app, monkeypatch):
    from set_game import events

    monkeypatch.setattr(events, "ROOM_CREATIONS_PER_IP", 1)
    monkeypatch.setattr(events, "_room_creations_by_ip", {})
    client = socketio.test_client(app)
    codes = []
    try:
        client.emit("create_room", {"name": "Alice"})
        codes += [
            e["args"][0]["room_code"]
            for e in client.get_received()
            if e["name"] == "room_created"
        ]
        assert len(codes) == 1

        client.emit("create_room", {"name": "Alice"})
        assert _errors(client)[0]["message"] == (
            "You’ve created several games recently. Please try again in a few minutes."
        )
    finally:
        _disconnect_all(client)
        for code in codes:
            registry.remove(code)


def test_kick_blocks_ip_in_public_rooms(app, monkeypatch):
    monkeypatch.setitem(app.config, "TRUST_CF_CONNECTING_IP", True)
    game = registry.create_room(is_public=True)
    host = socketio.test_client(app)
    guest = socketio.test_client(app, headers={"CF-Connecting-IP": "203.0.113.7"})
    same_ip = socketio.test_client(app, headers={"CF-Connecting-IP": "203.0.113.7"})
    other_ip = socketio.test_client(app, headers={"CF-Connecting-IP": "198.51.100.2"})
    try:
        join(host, game.room_code, player_id="host-ip-block-0001")
        join(
            guest,
            game.room_code,
            player_id="guest-ip-block-001",
            player_token="b" * 64,
        )
        host.emit("kick_player", {"player_id": "guest-ip-block-001"})
        assert "203.0.113.7" in game.blocked_ips

        join(
            same_ip,
            game.room_code,
            player_id="fresh-ip-block-001",
            player_token="c" * 64,
        )
        assert _errors(same_ip)[0]["message"] == (
            "You were removed from this game by its host."
        )

        join(
            other_ip,
            game.room_code,
            player_id="other-ip-block-001",
            player_token="d" * 64,
        )
        assert "other-ip-block-001" in game.players
    finally:
        _disconnect_all(host, guest, same_ip, other_ip)
        registry.remove(game.room_code)
