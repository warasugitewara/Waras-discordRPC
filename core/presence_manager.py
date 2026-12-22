"""SourceRegistry を調停して勝者を選び、mapper→discord_rpc へ送る。"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

from core.discord_rpc import DiscordRPC
from core.mapper import to_activity
from core.sources import Source, SourceRegistry


def select_active(sources: list[Source], now: float | None = None) -> Source | None:
    """有効・データあり・未失効の候補から勝者を1つ選ぶ。pin優先、次に(priority, 後から始まった方)。"""
    candidates = [s for s in sources if s.is_candidate(now)]
    if not candidates:
        return None
    pinned = [s for s in candidates if s.pinned]
    pool = pinned if pinned else candidates
    return max(pool, key=lambda s: (s.priority, s.activated_at or 0.0, s.updated_at or 0.0))


# 曲の開始時刻の差がこの範囲なら、シークではなくキープアライブの誤差とみなす。
MUSIC_SEEK_TOLERANCE_MS = 3000


def _split_progress(source: Source) -> tuple[dict[str, Any], float | None]:
    """data を「進捗以外の内容」と「曲の開始時刻(ms)」に分ける。

    position_ms はキープアライブごとに進むため、そのまま比べると毎回再送になる。
    """
    data = dict(source.data or {})
    if source.kind != "music":
        return data, None
    position = data.pop("position_ms", None)
    if position is None or data.get("paused") or source.updated_at is None:
        return data, None
    return data, source.updated_at * 1000 - position


class PresenceManager:
    def __init__(
        self,
        registry: SourceRegistry,
        discord_rpc: DiscordRPC,
        config: dict[str, Any],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._registry = registry
        self._discord_rpc = discord_rpc
        self._config = config
        self._clock = clock
        # 送信済みを「勝者の論理データ」で記録する。mapper は music の進捗計算に
        # 実時刻を使うため、マップ後 activity で比較すると同一曲でも毎回ズレて
        # 不要に再送される。送信判定は data の変化(=曲変更/再生停止/シーク)で行う。
        self._last_sent_source_id: str | None = None
        self._last_sent_data: dict[str, Any] | None = None
        self._last_sent_start: float | None = None
        self._last_sent_at: float = 0.0
        self._active_source_id: str | None = None
        # reevaluate は receiver(WS/HTTP)と Engine の tick から並行に呼ばれる。
        # Discord への送信(IPC 応答待ち)中に別の reevaluate が割り込むと、pypresence が
        # 同じソケットを二重に read して RuntimeError になり、呼び出し元(tick ループ等)が
        # 死ぬ。また送信中は _last_sent_* が未更新のためレート制御もすり抜ける。
        # 調停〜送信を直列化してこれを防ぐ。
        self._lock = asyncio.Lock()

    @property
    def active_source_id(self) -> str | None:
        return self._active_source_id

    def forget_sent(self) -> None:
        """送信済みの記録を捨てる。切断すると Discord 側の表示も消えるため、
        再接続後の再評価で同じ内容でも送り直せるようにする。"""
        self._last_sent_source_id = None
        self._last_sent_data = None
        self._last_sent_start = None

    def _is_unchanged(self, source: Source) -> bool:
        if source.source_id != self._last_sent_source_id:
            return False
        content, start = _split_progress(source)
        if content != self._last_sent_data:
            return False
        if start is None or self._last_sent_start is None:
            return start is self._last_sent_start
        return abs(start - self._last_sent_start) <= MUSIC_SEEK_TOLERANCE_MS

    async def reevaluate(self) -> bool:
        """調停し、必要なら Discord へ送信する。送信/clearを行ったら True を返す。"""
        async with self._lock:
            return await self._reevaluate_locked()

    async def _reevaluate_locked(self) -> bool:
        now = self._clock()
        winner = select_active(self._registry.all(), now)

        if winner is None:
            self._active_source_id = None
            return await self._clear_if_needed()

        self._active_source_id = winner.source_id
        activity = to_activity(
            winner.kind, winner.data or {}, self._config, received_at=winner.updated_at
        )

        if activity is None:
            return await self._clear_if_needed()

        if self._is_unchanged(winner):
            return False

        min_interval = self._config.get("min_update_interval", 15)
        if self._last_sent_source_id is not None and now - self._last_sent_at < min_interval:
            return False

        content, start = _split_progress(winner)
        sent = await self._discord_rpc.set_activity(activity)
        if sent:
            self._last_sent_source_id = winner.source_id
            self._last_sent_data = content
            self._last_sent_start = start
            self._last_sent_at = now
        return sent

    async def _clear_if_needed(self) -> bool:
        if self._last_sent_source_id is None:
            return False
        self.forget_sent()
        return await self._discord_rpc.clear()
