"""3リポ連携の実機確認で見つかった不具合の回帰テスト。"""
import asyncio
import json
import os
import struct
import sys
import time
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from pypresence.exceptions import ServerError

from config.store import ConfigStore
from core.discord_rpc import DiscordRPC
from core.engine import MANUAL_SOURCE_ID, Engine
from core.mapper import to_activity
from core.models import PresenceEnvelope
from core.presence_manager import PresenceManager, select_active
from core.receiver import create_app
from core.sources import SourceRegistry


class FakeSecrets:
    bridge_token = "tok"
    discord_client_id = "123"


def connected_rpc(client, states=None):
    rpc = DiscordRPC("123", on_state_change=states.append if states is not None else None, presence_client=client)
    rpc._connected = True
    return rpc


def make_manager(config=None):
    rpc = AsyncMock()
    rpc.set_activity.return_value = True
    rpc.clear.return_value = True
    registry = SourceRegistry()
    return registry, rpc, PresenceManager(registry, rpc, config or {"min_update_interval": 0})


# ---- Discord IPC ----
async def test_timestamps_are_converted_to_seconds_for_pypresence():
    client = AsyncMock()
    await connected_rpc(client).set_activity({"details": "ab", "start": 1797946733977, "end": 1797946999999})
    assert client.update.await_args.kwargs["start"] == 1797946733
    assert client.update.await_args.kwargs["end"] == 1797946999


async def test_close_frame_without_evt_marks_disconnected():
    # Discord のアカウント切替では evt を含まない CLOSE が届き、pypresence が KeyError を投げる。
    client = AsyncMock()
    client.update.side_effect = KeyError("evt")
    states = []
    rpc = connected_rpc(client, states)
    assert await rpc.set_activity({"details": "ab"}) is False
    assert rpc.connected is False
    assert states == ["disconnected"]


async def test_stop_survives_close_frame():
    client = AsyncMock()
    client.clear.side_effect = KeyError("evt")
    rpc = connected_rpc(client)
    await rpc.stop()
    assert rpc.connected is False


async def _wait_until(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while not cond() and time.monotonic() < end:
        await asyncio.sleep(0.01)
    assert cond()


async def test_supervisor_detects_peer_close_and_reconnects(monkeypatch):
    monkeypatch.setattr("core.discord_rpc.SUPERVISOR_POLL_INTERVAL", 0.01)
    client = AsyncMock()

    async def connect():
        client.sock_reader = asyncio.StreamReader()

    client.connect.side_effect = connect
    states = []
    rpc = DiscordRPC("123", on_state_change=states.append, presence_client=client)
    rpc.start()
    await _wait_until(lambda: rpc.connected)
    await asyncio.sleep(0.1)
    assert client.connect.await_count == 1  # 何も届かない間は接続を維持する

    body = json.dumps({"code": 1000, "message": "bye"}).encode()
    client.sock_reader.feed_data(struct.pack("<II", 2, len(body)) + body)
    client.sock_reader.feed_eof()
    await _wait_until(lambda: client.connect.await_count == 2 and rpc.connected)
    assert states == ["connected", "disconnected", "connected"]
    await rpc.stop()


async def test_supervisor_survives_unexpected_connect_error(monkeypatch):
    monkeypatch.setattr("core.discord_rpc.RECONNECT_BASE_DELAY", 0.01)
    client = AsyncMock()
    client.connect.side_effect = [json.JSONDecodeError("x", "", 0), None]
    rpc = DiscordRPC("123", presence_client=client)
    rpc.start()
    await _wait_until(lambda: rpc.connected)
    await rpc.stop()


async def test_rejected_payload_keeps_connection_and_is_not_retried():
    client = AsyncMock()
    client.update.side_effect = ServerError("child details fails")
    rpc = connected_rpc(client)
    registry = SourceRegistry()
    manager = PresenceManager(registry, rpc, {"min_update_interval": 0})
    registry.upsert("a", "generic", {"details": "ab"})
    await manager.reevaluate()
    await manager.reevaluate()
    assert rpc.connected is True
    assert client.update.await_count == 1


# ---- 調停 ----
async def test_unchanged_presence_is_resent_after_reconnect():
    engine = Engine({"min_update_interval": 15}, FakeSecrets(), discord_rpc=AsyncMock())
    engine._discord_rpc.set_activity.return_value = True
    engine.registry.upsert("pomotimer-android", "generic", {"details": "Focus"})
    await engine._pm.reevaluate()
    engine._handle_discord_state("disconnected")
    engine._handle_discord_state("connected")
    await engine._pm.reevaluate()
    assert engine._discord_rpc.set_activity.await_count == 2


def test_keepalive_does_not_flip_winner():
    registry = SourceRegistry()
    registry.upsert("pomo", "generic", {"details": "Focus"}, ttl_seconds=30)
    time.sleep(0.02)
    registry.upsert("music", "music", {"title": "aa", "artist": "bb", "position_ms": 0}, ttl_seconds=30)
    time.sleep(0.02)
    registry.upsert("pomo", "generic", {"details": "Focus"}, ttl_seconds=30)
    assert select_active(registry.all()).source_id == "music"
    registry.clear_source("music")
    assert select_active(registry.all()).source_id == "pomo"


async def test_music_keepalive_is_not_resent_but_seek_is():
    registry, rpc, manager = make_manager()
    song = {"title": "aa", "artist": "bb", "duration_ms": 200_000, "paused": False}
    source = registry.upsert("m", "music", {**song, "position_ms": 10_000})
    source.updated_at = 1000.0
    await manager.reevaluate()
    source = registry.upsert("m", "music", {**song, "position_ms": 30_400})
    source.updated_at = 1020.0
    await manager.reevaluate()
    assert rpc.set_activity.await_count == 1
    source = registry.upsert("m", "music", {**song, "position_ms": 90_000})
    source.updated_at = 1021.0
    await manager.reevaluate()
    assert rpc.set_activity.await_count == 2


def test_music_progress_uses_received_time():
    data = {"title": "aa", "artist": "bb", "duration_ms": 200_000, "position_ms": 5_000}
    activity = to_activity("music", data, {}, received_at=1000.0)
    assert activity["start"] == 995_000
    assert activity["end"] == 1_195_000


async def test_single_character_text_is_padded():
    client = AsyncMock()
    await connected_rpc(client).set_activity({"details": "愛", "state": "B", "large_text": "CD"})
    sent = client.update.await_args.kwargs
    assert sent["details"] == "愛\u200b"
    assert sent["state"] == "B\u200b"
    assert sent["large_text"] == "CD"


async def test_clear_manual_is_persisted(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    engine = Engine(store.load(), FakeSecrets(), store=store, discord_rpc=AsyncMock())
    await engine.apply_manual({"details": "test", "state": "app"})
    await engine.clear_manual()
    assert store.load()["manual"] is None
    assert engine.registry.get(MANUAL_SOURCE_ID).data is None


# ---- 受信 ----
async def _serve(token="tok", registry=None, ttl=30):
    from aiohttp.test_utils import TestClient, TestServer

    pm = MagicMock(active_source_id=None, reevaluate=AsyncMock(return_value=True))
    app = create_app(
        bridge_token=token, registry=registry or SourceRegistry(), presence_manager=pm,
        discord_rpc=MagicMock(connected=True), ttl_seconds=ttl,
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    return client, pm


AUTH = {"Authorization": "Bearer tok"}


async def test_expires_at_ms_extends_ttl_with_cap():
    registry = SourceRegistry()
    client, _ = await _serve(registry=registry)
    now = time.time()
    base = {"kind": "generic", "data": {"details": "Focus"}}
    for sid, extra in (("none", {}), ("far", {"expires_at_ms": int((now + 1500) * 1000)}),
                       ("past", {"expires_at_ms": 1}), ("huge", {"expires_at_ms": int((now + 10**7) * 1000)})):
        resp = await client.post("/presence", json={**base, "source_id": sid, **extra}, headers=AUTH)
        assert resp.status == 200
    left = {s.source_id: s.expires_at - now for s in registry.all()}
    assert 29 < left["none"] < 35
    assert 1495 < left["far"] < 1505
    assert 29 < left["past"] < 35
    assert left["huge"] < 3 * 3600 + 5
    await client.close()


def test_expires_at_ms_is_optional():
    env = PresenceEnvelope.model_validate({"kind": "generic", "source_id": "a", "data": {"details": "x"}})
    assert env.expires_at_ms is None


async def test_ws_non_object_json_does_not_kill_connection():
    client, _ = await _serve()
    ws = await client.ws_connect("/ws", headers=AUTH)
    await ws.receive_json()
    await ws.send_str("[1]")
    assert (await ws.receive_json())["op"] == "error"
    await ws.send_json({"op": "ping"})
    assert (await ws.receive_json())["op"] == "pong"
    await client.close()


async def test_ws_source_expires_even_if_handler_fails():
    registry = SourceRegistry()
    client, pm = await _serve(registry=registry)
    pm.reevaluate.side_effect = [RuntimeError("boom"), True]
    ws = await client.ws_connect("/ws", headers=AUTH)
    await ws.receive_json()
    await ws.send_json({"op": "presence", "kind": "generic", "source_id": "a", "data": {"details": "ab"}})
    msg = await ws.receive()
    assert msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR)
    await _wait_until(lambda: registry.get("a").data is None)
    await client.close()


async def test_empty_bridge_token_is_never_authorized():
    client, _ = await _serve(token="")
    assert (await client.get("/health?token=")).status == 401
    await client.close()


# ---- Windows の名前付きパイプ ----
@pytest.mark.skipif(sys.platform != "win32", reason="名前付きパイプは Windows のみ")
async def test_windows_connects_without_probing_pipe(monkeypatch):
    # 0 番が無くても次の番号へ進み、os.path.exists() の結果に左右されずに接続する。
    prefix = rf"\\.\pipe\wdrpc-test-{os.getpid()}-"
    monkeypatch.setattr("core.discord_rpc.WINDOWS_PIPE_PREFIX", prefix)
    monkeypatch.setattr("os.path.exists", lambda _: False)
    received = []

    class Server(asyncio.Protocol):
        def connection_made(self, transport):
            self.transport = transport

        def data_received(self, data):
            received.append(json.loads(data[8:]))
            body = json.dumps({"cmd": "DISPATCH", "evt": "READY", "data": {}}).encode()
            self.transport.write(struct.pack("<II", 1, len(body)) + body)

    [server] = await asyncio.get_running_loop().start_serving_pipe(Server, prefix + "1")
    rpc = DiscordRPC("123")
    rpc.start()
    try:
        await _wait_until(lambda: rpc.connected)
        assert received[0] == {"v": 1, "client_id": "123"}
    finally:
        rpc._drop_connection()
        await rpc.stop()
        server.close()
