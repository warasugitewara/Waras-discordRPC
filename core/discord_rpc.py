"""pypresence AioPresence のラッパ。

connect/再接続(指数バックオフ)・set_activity・clear・接続状態(connected/disconnected)
通知を提供する。Discord未起動時は接続できないため、バックグラウンドの監視タスクが
定期的に再接続を試みる。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import struct
import sys
from typing import Any, Literal

from pypresence import AioPresence
from pypresence.exceptions import (
    DiscordError,
    DiscordNotFound,
    InvalidID,
    InvalidPipe,
    PyPresenceException,
    ServerError,
)

logger = logging.getLogger(__name__)

ConnectionState = Literal["connected", "disconnected"]

# pypresence.types.ActivityType の数値と PROTOCOL.md の activity_type 文字列の対応。
ACTIVITY_TYPE_MAP: dict[str, int] = {
    "playing": 0,
    "listening": 2,
    "watching": 3,
    "competing": 5,
}

# Discord は1文字のテキストを拒否するとされるため、見えない文字で補って送る。
MIN_TEXT_LEN = 2
TEXT_FIELDS = ("details", "state", "large_text", "small_text")

RECONNECT_BASE_DELAY = 1.0
RECONNECT_MAX_DELAY = 30.0
SUPERVISOR_POLL_INTERVAL = 1.0

# connect() は IPC 応答がないと待ち続けるため、全体に上限を設ける
# (Discord 側の接続数制限で READY まで 30 秒近くかかることがある)。
CONNECT_TIMEOUT = 60.0
# 相手からの切断通知を確認するときの待ち時間。
PEER_CLOSE_PROBE_TIMEOUT = 0.01

# pypresence は op コードを検査せず payload["evt"] を読むため、Discord が CLOSE を返すと
# KeyError になる(アカウント切替などで発生)。壊れた/途切れた応答の ValueError、未接続の
# AssertionError、二重 read の RuntimeError も含め、接続を作り直すべきエラーとして扱う。
_CONNECTION_ERRORS = (
    PyPresenceException,
    OSError,
    KeyError,
    ValueError,
    AssertionError,
    RuntimeError,
)


# Discord は discord-ipc-0〜9 のうち空いている番号で待ち受ける。
WINDOWS_PIPE_PREFIX = r"\\.\pipe\discord-ipc-"
IPC_PIPE_COUNT = 10


class _BridgePresence(AioPresence):
    """Windows のパイプ探索だけを差し替えた AioPresence。

    pypresence は接続前に os.path.exists() と open() でパイプを確かめるが、名前付きパイプでは
    exists() が False を返すことがあり、Discord が起動していても DiscordNotFound になる。
    事前確認はせず、番号順に直接つなぐ。
    """

    async def handshake(self) -> None:
        if sys.platform != "win32":
            await super().handshake()
            return
        for index in range(IPC_PIPE_COUNT):
            try:
                await self.create_reader_writer(f"{WINDOWS_PIPE_PREFIX}{index}")
                break
            except InvalidPipe:  # その番号のパイプが存在しない
                continue
        else:
            raise DiscordNotFound
        self.send_data(0, {"v": 1, "client_id": self.client_id})
        _, length = struct.unpack("<II", await self.sock_reader.readexactly(8))
        data = json.loads(await self.sock_reader.readexactly(length))
        if "code" in data:
            if data.get("message") == "Invalid Client ID":
                raise InvalidID
            raise DiscordError(data["code"], data.get("message"))


class DiscordRPC:
    def __init__(
        self,
        client_id: str,
        on_state_change: Any = None,
        presence_client: Any | None = None,
    ) -> None:
        self._client_id = client_id
        self._on_state_change = on_state_change
        self._presence: Any = presence_client or _BridgePresence(client_id)
        self._connected = False
        self._closing = False
        self._supervisor_task: asyncio.Task[None] | None = None
        # pypresence は1本のソケットで「送信→応答 read」を行うため、update/clear が
        # 並行すると二重 read で RuntimeError になる。IPC 呼び出しを直列化する。
        self._ipc_lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        """接続監視タスクを起動する(未接続なら接続、切断時は再接続)。"""
        self._closing = False
        if self._supervisor_task is None or self._supervisor_task.done():
            self._supervisor_task = asyncio.create_task(self._supervisor())

    async def stop(self) -> None:
        self._closing = True
        if self._supervisor_task is not None:
            self._supervisor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor_task
            self._supervisor_task = None
        if self._connected:
            async with self._ipc_lock:
                with contextlib.suppress(*_CONNECTION_ERRORS):
                    await self._presence.clear()
        self._drop_connection()

    async def set_activity(self, activity: dict[str, Any]) -> bool:
        """activity dict を Discord へ送信する。失敗時は disconnected を通知し False を返す。"""
        if not self._connected:
            # 未接続のまま update() を叩くと pypresence が捕捉対象外の例外
            # (writer 未初期化など)を投げうるため、接続前は送らない。
            return False
        payload = dict(activity)
        if "activity_type" in payload and isinstance(payload["activity_type"], str):
            payload["activity_type"] = ACTIVITY_TYPE_MAP[payload["activity_type"]]
        # activity はエポック ms、pypresence の update() は秒を受け取り内部で 1000 倍する。
        for key in ("start", "end"):
            if payload.get(key) is not None:
                payload[key] = int(payload[key]) // 1000
        for key in TEXT_FIELDS:
            if payload.get(key):
                payload[key] = payload[key].ljust(MIN_TEXT_LEN, "\u200b")
        try:
            async with self._ipc_lock:
                await self._presence.update(**payload)
            return True
        except ServerError as exc:
            # 接続は正常で、内容だけが拒否された。同じ内容を送り直しても通らないので
            # 処理済みとして扱い、再接続と再送の繰り返しを防ぐ。
            logger.warning("Discord が activity を拒否しました: %s", exc)
            return True
        except _CONNECTION_ERRORS as exc:
            logger.warning("activity送信失敗: %r", exc)
            self._drop_connection()
            return False

    async def clear(self) -> bool:
        if not self._connected:
            return False
        try:
            async with self._ipc_lock:
                await self._presence.clear()
            return True
        except _CONNECTION_ERRORS as exc:
            logger.warning("clear失敗: %r", exc)
            self._drop_connection()
            return False

    async def _supervisor(self) -> None:
        delay = RECONNECT_BASE_DELAY
        while not self._closing:
            if not self._connected:
                try:
                    await asyncio.wait_for(self._presence.connect(), CONNECT_TIMEOUT)
                    self._set_connected(True)
                    delay = RECONNECT_BASE_DELAY
                except Exception as exc:  # 監視タスクが死ぬと二度と再接続できない
                    logger.warning("Discord接続失敗、%.1f秒後に再試行: %r", delay, exc)
                    self._drop_connection()
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, RECONNECT_MAX_DELAY)
                    continue
            await asyncio.sleep(SUPERVISOR_POLL_INTERVAL)
            if self._connected and await self._peer_closed():
                self._drop_connection()

    async def _peer_closed(self) -> bool:
        """送信していない間に Discord 側から切断されていないかを調べる。

        応答は必ずロック内で読み切るため、ロックを取れた時点で届いているデータは
        CLOSE 通知などの想定外フレームか EOF に限られる。
        """
        async with self._ipc_lock:
            reader = getattr(self._presence, "sock_reader", None)
            if not isinstance(reader, asyncio.StreamReader):
                return False
            try:
                data = await asyncio.wait_for(reader.read(4096), PEER_CLOSE_PROBE_TIMEOUT)
            except asyncio.TimeoutError:
                return False
            except (OSError, RuntimeError) as exc:
                logger.warning("Discord との接続が切れました: %r", exc)
                return True
        op = struct.unpack("<I", data[:4])[0] if len(data) >= 4 else None
        logger.warning("Discord から切断されました (op=%s): %r", op, data[8:200])
        return True

    def _drop_connection(self) -> None:
        """古いソケットを閉じて未接続にする。

        AioPresence.close() はイベントループごと閉じるため使わない。
        """
        writer = getattr(self._presence, "sock_writer", None)
        if isinstance(writer, (asyncio.StreamWriter, asyncio.BaseTransport)):
            with contextlib.suppress(OSError, RuntimeError):
                writer.close()
        self._set_connected(False)

    def _set_connected(self, value: bool) -> None:
        if value != self._connected:
            self._connected = value
            if self._on_state_change is not None:
                self._on_state_change("connected" if value else "disconnected")
