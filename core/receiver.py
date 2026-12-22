"""aiohttp web.Application: GET /ws、POST /presence、POST /clear、GET /health。

受信した presence/clear を core.models で検証 → SourceRegistry へ反映 →
PresenceManager の再評価をトリガーする。契約の詳細は docs/PROTOCOL.md を参照。
"""
from __future__ import annotations

import hmac
import logging
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Protocol

from aiohttp import web
from pydantic import ValidationError

from core.models import ClearEnvelope, PresenceEnvelope
from core.sources import SourceRegistry

logger = logging.getLogger(__name__)

RATE_LIMIT_MAX_MESSAGES = 10
RATE_LIMIT_WINDOW_SECONDS = 1.0
# expires_at_ms で延ばせる表示時間の上限(送信側が消えたまま残り続けるのを防ぐ)。
MAX_TTL_SECONDS = 3 * 60 * 60


class DiscordStatusProvider(Protocol):
    @property
    def connected(self) -> bool: ...


class PresenceReevaluator(Protocol):
    @property
    def active_source_id(self) -> str | None: ...

    async def reevaluate(self) -> bool: ...


class RateLimiter:
    """簡易スライディングウィンドウのレート制限(接続/IP単位)。"""

    def __init__(
        self,
        max_messages: int = RATE_LIMIT_MAX_MESSAGES,
        window_seconds: float = RATE_LIMIT_WINDOW_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._max = max_messages
        self._window = window_seconds
        self._clock = clock
        self._hits: dict[Any, deque[float]] = {}

    def allow(self, key: Any) -> bool:
        now = self._clock()
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] > self._window:
            hits.popleft()
        if len(hits) >= self._max:
            return False
        hits.append(now)
        return True

    def release(self, key: Any) -> None:
        """キー(WS接続オブジェクト等)を破棄する。切断時に呼んでリークを防ぐ。"""
        self._hits.pop(key, None)


def _extract_token(request: web.Request) -> str | None:
    auth = request.headers.get("Authorization")
    if auth and auth.startswith("Bearer "):
        return auth[len("Bearer "):]
    return request.query.get("token")


def create_app(
    *,
    bridge_token: str,
    registry: SourceRegistry,
    presence_manager: PresenceReevaluator,
    discord_rpc: DiscordStatusProvider,
    ttl_seconds: float = 30.0,
    rate_limiter: RateLimiter | None = None,
) -> web.Application:
    app = web.Application()
    limiter = rate_limiter or RateLimiter()

    def _authorized(request: web.Request) -> bool:
        token = _extract_token(request)
        if not bridge_token or token is None:
            return False  # トークン未設定のまま誰でも通すことを防ぐ
        return hmac.compare_digest(token.encode(), bridge_token.encode())

    def _ttl_for(envelope: PresenceEnvelope) -> float:
        if envelope.expires_at_ms is None:
            return ttl_seconds
        remaining = envelope.expires_at_ms / 1000 - time.time()
        return max(ttl_seconds, min(remaining, MAX_TTL_SECONDS))

    async def _apply_presence(envelope: PresenceEnvelope, origin_conn: Any = None) -> None:
        registry.upsert(
            envelope.source_id,
            envelope.kind,
            envelope.data.model_dump(),
            name=envelope.source_name,
            ttl_seconds=_ttl_for(envelope),
            origin_conn=origin_conn,
        )
        await presence_manager.reevaluate()

    async def _apply_clear(envelope: ClearEnvelope, origin_conn: Any = None) -> None:
        if envelope.source_id:
            registry.clear_source(envelope.source_id)
        elif origin_conn is not None:
            registry.expire_for_conn(origin_conn)
        else:
            for source in registry.all():
                registry.clear_source(source.source_id)
        await presence_manager.reevaluate()

    async def handle_ws(request: web.Request) -> web.WebSocketResponse:
        peer = request.remote
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)

        if not _authorized(request):
            logger.warning("WS 認証失敗 (peer=%s): BRIDGE_TOKEN 不一致のため close(4001)", peer)
            await ws.close(code=4001, message=b"unauthorized")
            return ws

        logger.info("WS 接続確立 (peer=%s)", peer)
        await ws.send_json({"op": "ready"})

        try:
            async for msg in ws:
                if msg.type != web.WSMsgType.TEXT:
                    continue
                if not limiter.allow(ws):
                    await ws.send_json({"op": "error", "message": "rate limit exceeded"})
                    continue

                try:
                    payload = msg.json()
                except ValueError:
                    await ws.send_json({"op": "error", "message": "invalid json"})
                    continue

                if not isinstance(payload, dict):
                    await ws.send_json({"op": "error", "message": "message must be an object"})
                    continue

                op = payload.get("op")
                if op == "ping":
                    await ws.send_json({"op": "pong"})
                elif op == "presence":
                    try:
                        envelope = PresenceEnvelope.model_validate(payload)
                    except ValidationError as exc:
                        await ws.send_json({"op": "error", "message": str(exc)})
                        continue
                    await _apply_presence(envelope, origin_conn=ws)
                    if envelope.seq is not None:
                        await ws.send_json({"op": "ack", "seq": envelope.seq})
                elif op == "clear":
                    try:
                        envelope = ClearEnvelope.model_validate(payload)
                    except ValidationError as exc:
                        await ws.send_json({"op": "error", "message": str(exc)})
                        continue
                    await _apply_clear(envelope, origin_conn=ws)
                else:
                    await ws.send_json({"op": "error", "message": f"unknown op: {op}"})
        finally:
            logger.info("WS 切断 (peer=%s, close_code=%s)", peer, ws.close_code)
            limiter.release(ws)
            registry.expire_for_conn(ws)
            await presence_manager.reevaluate()
        return ws

    async def handle_presence(request: web.Request) -> web.Response:
        if not _authorized(request):
            logger.warning("HTTP /presence 認証失敗 (peer=%s)", request.remote)
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        if not limiter.allow(request.remote):
            return web.json_response({"ok": False, "error": "rate limited"}, status=429)
        try:
            body = await request.json()
            envelope = PresenceEnvelope.model_validate(body)
        except (ValueError, ValidationError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

        await _apply_presence(envelope)
        return web.json_response({"ok": True})

    async def handle_clear(request: web.Request) -> web.Response:
        if not _authorized(request):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        body: dict[str, Any] = {}
        if request.body_exists:
            try:
                body = await request.json()
            except ValueError:
                body = {}
        try:
            envelope = ClearEnvelope.model_validate(body)
        except ValidationError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

        await _apply_clear(envelope)
        return web.json_response({"ok": True})

    async def handle_health(request: web.Request) -> web.Response:
        if not _authorized(request):
            logger.warning("HTTP /health 認証失敗 (peer=%s)", request.remote)
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        return web.json_response(
            {
                "status": "ok",
                "discord": "connected" if discord_rpc.connected else "disconnected",
                "active_source": presence_manager.active_source_id,
            }
        )

    async def handle_ping(request: web.Request) -> web.Response:
        # 認証不要の到達確認。スマホのブラウザで http://<PC>:<port>/ping を開けば
        # 「VPN 等の経路の問題」か「トークン等アプリ設定の問題」かを切り分けられる。
        # 情報は返さない(疎通の事実のみ)。
        logger.info("GET /ping (peer=%s)", request.remote)
        return web.json_response({"pong": True})

    app.router.add_get("/ws", handle_ws)
    app.router.add_post("/presence", handle_presence)
    app.router.add_post("/clear", handle_clear)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/ping", handle_ping)
    return app
