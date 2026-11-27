"""
速率限制（用户级滑动窗口，SQLite 持久化）

- 计数维度：全局按用户，所有平台合并
- 窗口：滑动窗口（最近 1h / 24h）
- 持久化：SQLite，启动时建表 + 清理 >24h 旧记录，运行中每小时清理
- 故障策略：fail-open（DB 异常时放行，避免封死功能）
"""

import asyncio
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from nonebot import logger

from ..config import MediaParserConfig


@dataclass
class RateCheckResult:
    allowed: int            # 实际放行的链接数
    hit: str | None         # "hourly" | "daily" | None
    reset_in_seconds: int   # 下次额度 +1 还需的秒数（hit=None 时为 0）
    used_hourly: int        # 包含本次放行在内的小时窗使用数
    used_daily: int         # 包含本次放行在内的日窗使用数


class RateLimiter:
    HOUR = 3600
    DAY = 86400

    def __init__(self, config: MediaParserConfig):
        self.config = config
        self._db_path: Path | None = None
        self._lock = asyncio.Lock()
        self._cleanup_task: asyncio.Task | None = None
        self._ready = False

    async def setup(self) -> None:
        if self._ready:
            return
        try:
            db_path = Path(self.config.media_parser_rate_limit_db_path).expanduser()
            db_path.parent.mkdir(parents=True, exist_ok=True)
            self._db_path = db_path
            await asyncio.to_thread(self._init_db)
            self._ready = True
            logger.info(f"[RateLimiter] 初始化完成: db={db_path}")
            loop = asyncio.get_running_loop()
            self._cleanup_task = loop.create_task(self._periodic_cleanup())
        except Exception as e:
            logger.error(f"[RateLimiter] 初始化失败，将 fail-open: {e}")
            self._ready = False

    def _init_db(self) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS rate_events("
                "user_id INTEGER NOT NULL, ts REAL NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_user_ts ON rate_events(user_id, ts)"
            )
            conn.execute(
                "DELETE FROM rate_events WHERE ts < ?", (time.time() - self.DAY,)
            )
            conn.commit()

    async def _periodic_cleanup(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.HOUR)
                try:
                    await asyncio.to_thread(self._cleanup_old)
                except Exception as e:
                    logger.warning(f"[RateLimiter] 周期清理失败: {e}")
        except asyncio.CancelledError:
            pass

    def _cleanup_old(self) -> None:
        if not self._db_path:
            return
        with sqlite3.connect(self._db_path) as conn:
            conn.execute(
                "DELETE FROM rate_events WHERE ts < ?", (time.time() - self.DAY,)
            )
            conn.commit()

    def is_exempt(
        self, user_id: int, group_id: int | None, platform: str = "onebot"
    ) -> bool:
        """只检查豁免名单，不检查 enabled 总开关（总开关由调用方判断）"""
        uid = int(user_id)
        gid = int(group_id) if group_id is not None else None

        if platform == "telegram":
            if uid in {int(u) for u in self.config.media_parser_telegram_rate_limit_exempt_users}:
                return True
            if gid is not None and gid in {
                int(g) for g in self.config.media_parser_telegram_rate_limit_exempt_groups
            }:
                return True

        if uid in {int(u) for u in self.config.media_parser_rate_limit_exempt_users}:
            return True
        if gid is not None and gid in {
            int(g) for g in self.config.media_parser_rate_limit_exempt_groups
        }:
            return True
        return False

    async def check_and_count(self, user_id: int, requested: int) -> RateCheckResult:
        if requested <= 0:
            return RateCheckResult(0, None, 0, 0, 0)

        cfg = self.config
        hourly_limit = cfg.media_parser_rate_limit_hourly
        daily_limit = cfg.media_parser_rate_limit_daily

        if not self._ready or not self._db_path:
            return RateCheckResult(requested, None, 0, 0, 0)

        async with self._lock:
            try:
                return await asyncio.to_thread(
                    self._check_and_count_sync,
                    int(user_id),
                    int(requested),
                    int(hourly_limit),
                    int(daily_limit),
                )
            except Exception as e:
                logger.error(f"[RateLimiter] check_and_count 异常，fail-open: {e}")
                return RateCheckResult(requested, None, 0, 0, 0)

    def _check_and_count_sync(
        self, user_id: int, requested: int, hourly_limit: int, daily_limit: int
    ) -> RateCheckResult:
        now = time.time()
        h_start = now - self.HOUR
        d_start = now - self.DAY

        with sqlite3.connect(self._db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT ts FROM rate_events WHERE user_id=? AND ts>=? ORDER BY ts",
                (user_id, d_start),
            )
            day_events = [r[0] for r in cur.fetchall()]
            hour_events = [t for t in day_events if t >= h_start]

            used_hourly = len(hour_events)
            used_daily = len(day_events)

            remaining_hourly = (hourly_limit - used_hourly) if hourly_limit > 0 else requested
            remaining_daily = (daily_limit - used_daily) if daily_limit > 0 else requested
            allowed = max(0, min(requested, remaining_hourly, remaining_daily))

            hit: str | None = None
            reset_in = 0
            if allowed < requested:
                hit_hour = hourly_limit > 0 and (
                    daily_limit <= 0 or remaining_hourly <= remaining_daily
                )
                if hit_hour:
                    hit = "hourly"
                    reset_in = (
                        max(1, int(hour_events[0] + self.HOUR - now))
                        if hour_events
                        else self.HOUR
                    )
                else:
                    hit = "daily"
                    reset_in = (
                        max(1, int(day_events[0] + self.DAY - now))
                        if day_events
                        else self.DAY
                    )

            if allowed > 0:
                cur.executemany(
                    "INSERT INTO rate_events(user_id, ts) VALUES (?, ?)",
                    [(user_id, now) for _ in range(allowed)],
                )
                conn.commit()

            return RateCheckResult(
                allowed=allowed,
                hit=hit,
                reset_in_seconds=reset_in,
                used_hourly=used_hourly + allowed,
                used_daily=used_daily + allowed,
            )

    async def aclose(self) -> None:
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except (asyncio.CancelledError, Exception):
                pass


_limiter: RateLimiter | None = None


def get_limiter(config: MediaParserConfig | None = None) -> RateLimiter:
    global _limiter
    if _limiter is None:
        if config is None:
            from ..config import get_config
            config = get_config()
        _limiter = RateLimiter(config)
    return _limiter


def humanize_seconds(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}秒"
    if seconds < 3600:
        m, s = divmod(seconds, 60)
        return f"{m}分{s}秒" if s else f"{m}分"
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    return f"{h}小时{m}分" if m else f"{h}小时"


def format_template(template: str, **kwargs: object) -> str:
    """str.format_map + 未知变量保留原样（`{xxx}` 形式），避免 KeyError"""

    class _SafeDict(dict):
        def __missing__(self, key):
            return "{" + key + "}"

    return template.format_map(_SafeDict(**kwargs))
