"""时间口径：docs/specs/data-lake-windows.md §8（美东一律 America/New_York，不用系统本地时间）。

K 线时间沿用历史库口径「美东挂钟秒」：把美东本地时间当作 UTC 编码成 epoch 秒，
1m K 线按分钟末标注（与 OpenD K_1M 的 time_key 一致）。真实 UTC 时间戳另给 `ts_utc`。
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def wall(dt: datetime) -> int:
    """aware datetime → 美东挂钟秒。"""
    d = dt.astimezone(ET)
    return int(d.replace(tzinfo=timezone.utc).timestamp())


def wall_to_utc(ts_wall: int) -> int:
    """美东挂钟秒 → 真实 UTC epoch 秒。"""
    naive = datetime.fromtimestamp(ts_wall, tz=timezone.utc).replace(tzinfo=None)
    return int(naive.replace(tzinfo=ET).timestamp())


def parse_time_key(time_key: str) -> datetime:
    """OpenD time_key 'YYYY-MM-DD HH:MM:SS'（美东）→ aware datetime。"""
    return datetime.strptime(str(time_key)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)


def now_et() -> datetime:
    return datetime.now(ET)
