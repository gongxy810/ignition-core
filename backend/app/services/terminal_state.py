"""最近交易日终态（关键价位 / 预期波动）：盘中每分钟留最后一份落盘，休市 / 重启后展示，新交易日数据到达才覆盖。
信号面板的终态在 analytics_service；流向由 replay_service 从落盘逐笔重放。无公式（原样保存）。"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime
from pathlib import Path

from app.engine.clock import is_trading_day
from app.timeutil import ET

log = logging.getLogger(__name__)
KINDS = ("levels", "em")


def data_time(d: dict | None) -> datetime | None:
    """这份数据自己的时刻（供应商快照 / 计算时刻），不是保存时刻。"""
    for k in ("snapshot_at", "computed_at", "fetched_at"):
        try:
            return datetime.fromisoformat(str((d or {})[k]).replace("Z", "+00:00")).astimezone(ET)
        except (KeyError, ValueError):
            continue
    return None


class TerminalStore:
    def __init__(self, data_root: Path):
        self.dir = Path(data_root) / "cache" / "terminal"
        self._lock = threading.Lock()
        self._rec: dict[tuple[str, str], dict] = {}
        for kind in KINDS:
            for p in self.dir.glob(f"{kind}_*.json") if self.dir.is_dir() else []:
                try:
                    r = json.loads(p.read_text(encoding="utf-8"))
                    if r["day"] and r["asof"] and isinstance(r["data"], dict):
                        self._rec[(kind, r["ticker"])] = r
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        self._seed_from_scanner(Path(data_root) / "cache" / "scanner" / "state.json")

    def _seed_from_scanner(self, p: Path) -> None:
        """没有更新的终态时，用扫描器已落盘的 dealer-gex（真实供应商结果，带自己的快照时刻）。"""
        try:
            gex = json.loads(p.read_text(encoding="utf-8")).get("gex") or {}
        except (OSError, ValueError, AttributeError):
            return
        for t, g in gex.items():
            lv = (g or {}).get("levels") or {}
            at = data_time(lv)
            if lv.get("status") == "ok" and at and is_trading_day(at.date()):
                self._put("levels", t, at, lv)

    def _put(self, kind: str, t: str, at: datetime, data: dict) -> bool:
        with self._lock:
            old = self._rec.get((kind, t))
            if old and datetime.fromisoformat(old["asof"]) >= at:
                return False
            self._rec[(kind, t)] = {"ticker": t, "day": at.date().isoformat(), "asof": at.isoformat(), "data": data}
            return True

    def save(self, kind: str, t: str, data: dict | None) -> None:
        """线程里调用。只存 status=ok 且比现有更新的；写临时文件再替换。"""
        at = data_time(data)
        if not data or data.get("status") != "ok" or at is None or not self._put(kind, t, at, data):
            return
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            p = self.dir / f"{kind}_{t}.json"
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.get(kind, t), default=float, ensure_ascii=False), encoding="utf-8")
            tmp.replace(p)
        except (OSError, TypeError, ValueError) as e:
            log.warning("终态写入失败 %s %s: %s", kind, t, e)

    def get(self, kind: str, t: str) -> dict | None:
        with self._lock:
            return self._rec.get((kind, t))

    def view(self, kind: str, t: str) -> dict | None:
        """带 replay 标记的终态（前端沿用现有「回放 MM-DD」标签与横幅），含数据自己的时刻。"""
        r = self.get(kind, t)
        if not r:
            return None
        return {**r["data"], "ticker": t, "replay": {
            "day": r["day"], "asof": r["asof"], "status": "ready", "mode": "replay",
            "note": f"最近交易日最后记录（{r['asof'][11:16]} ET）· 新交易日数据到达自动覆盖"}}
