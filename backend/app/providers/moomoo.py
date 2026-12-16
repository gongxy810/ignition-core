"""Moomoo OpenD Provider：包装现有 MoomooSource（推送订阅）与 ChainService 的 OpenD 拉链逻辑。

Moomoo 是默认源：现价 / 1m K 线 / 逐笔走 OpenD 推送（MoomooSource），这里只补「请求-响应」接口与探测。
"""
from __future__ import annotations

import socket
from datetime import datetime
from typing import Callable

from app.providers.base import ProviderError, num
from app.timeutil import ET


class MoomooProvider:
    name, label = "moomoo", "Moomoo"

    def __init__(self, settings, source, *, chain_fetch: Callable | None = None):
        self.s, self.src = settings, source
        self.chain_fetch = chain_fetch  # ChainService._fetch_moomoo，构造后注入

    def config(self) -> dict:
        return {"host": self.s.OPEND_HOST, "port": self.s.OPEND_PORT}

    def apply_config(self, cfg: dict) -> bool:
        host = str(cfg.get("host") or self.s.OPEND_HOST).strip()
        try:
            port = int(cfg.get("port") or self.s.OPEND_PORT)
        except (TypeError, ValueError) as e:
            raise ProviderError(f"端口不合法: {cfg.get('port')}") from e
        changed = (host, port) != (self.s.OPEND_HOST, self.s.OPEND_PORT)
        self.s.OPEND_HOST, self.s.OPEND_PORT = host, port
        return changed

    def probe_sync(self) -> dict:
        try:
            with socket.create_connection((self.s.OPEND_HOST, self.s.OPEND_PORT), timeout=self.s.OPEND_PROBE_TIMEOUT_S):
                pass
        except OSError as e:
            return {"ok": False, "detail": f"OpenD {self.s.OPEND_HOST}:{self.s.OPEND_PORT} 不可达（{e.__class__.__name__}）"}
        st = getattr(self.src, "state", None)
        return {"ok": True, "detail": f"OpenD {self.s.OPEND_HOST}:{self.s.OPEND_PORT} 端口可达；订阅状态 {st.status if st else '—'}"}

    def has_chain(self, ticker: str) -> bool:
        return self.s.has_option_chain(ticker)

    def _ctx(self):
        ctx = getattr(self.src, "ctx", None)
        if ctx is None:
            raise ProviderError("OpenD 未连接")
        return ctx, self.src.sdk

    def quote(self, ticker: str) -> dict | None:
        code = self.s.moomoo_code(ticker)
        if code is None:
            return None
        ctx, sdk = self._ctx()
        ret, df = ctx.get_market_snapshot([code])
        if ret != sdk.RET_OK or not len(df):
            raise ProviderError(str(df))
        r = df.iloc[0]
        return {"last_price": num(r.get("last_price")), "bid": num(r.get("bid_price")), "ask": num(r.get("ask_price")),
                "volume": num(r.get("volume")), "prev_close_price": num(r.get("prev_close_price"))}

    def bars(self, ticker: str, ktype: str = "1m", limit: int = 30) -> list[dict]:
        code = self.s.moomoo_code(ticker)
        if code is None:
            return []
        ctx, sdk = self._ctx()
        ret, df = ctx.get_cur_kline(code, num=limit, ktype=sdk.KLType.K_1M if ktype == "1m" else sdk.KLType.K_5M)
        if ret != sdk.RET_OK:
            raise ProviderError(str(df))
        out = []
        for r in df.to_dict("records"):
            dt = datetime.strptime(str(r["time_key"])[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
            out.append({"dt": dt, **{k: num(r.get(k)) for k in ("open", "high", "low", "close", "volume")}})
        return out

    def history_bars(self, ticker: str, day: str) -> list[dict]:
        """OpenD 历史 1m（含盘前盘后）。每标的占 1 个历史 K 线额度（30 天内同标的不重复计）。"""
        code = self.s.moomoo_code(ticker)
        if code is None:
            return []
        ctx, sdk = self._ctx()
        out, page = [], None
        while True:
            ret, df, page = ctx.request_history_kline(code, start=day, end=day, ktype=sdk.KLType.K_1M, max_count=1000,
                                                      page_req_key=page, extended_time=True)
            if ret != sdk.RET_OK:
                raise ProviderError(str(df))
            for r in df.to_dict("records"):
                dt = datetime.strptime(str(r["time_key"])[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
                out.append({"dt": dt, **{k: num(r.get(k)) for k in ("open", "high", "low", "close", "volume")}})
            if page is None:
                return out

    def option_chain(self, ticker: str):
        if self.chain_fetch is None:
            raise ProviderError("ChainService 未注入")
        return self.chain_fetch(ticker)
