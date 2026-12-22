"""IBKR Provider：Client Portal Web API（CP Gateway / IBeam，REST）。

地址：IBKR_API_URL（如 https://127.0.0.1:5000/v1/api）；为空时用 https://IBKR_HOST:IBKR_PORT/v1/api。
CP Gateway 需先在浏览器登录会话；未登录时 /iserver/auth/status 返回 authenticated=false → 探测失败、降级 unavailable。
TWS / IB Gateway 的 socket API（ib_insync）未接入：需要额外依赖，IBKR_CLIENT_ID 仅为该模式预留、回显。

接口（均带超时；任何一步失败 → ProviderError，不编造）：
- 合约：GET /iserver/secdef/search?symbol=
- 现价：GET /iserver/marketdata/snapshot?conids=&fields=31,84,86,87,7741（首次调用只建订阅、可能无值 → 重试一次）
- K 线：GET /iserver/marketdata/history?conid=&period=1d&bar=1min|5min
- 期权链：/iserver/secdef/strikes → /iserver/secdef/info（逐行权价）→ snapshot 字段
  7308 Δ、7633 IV%、7638 OI；只取最近 CHAIN_MONTHS 个月、现价附近 CHAIN_STRIKES 个行权价
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone

import httpx

from app.providers.base import ProviderError, num
from app.timeutil import ET

F_LAST, F_BID, F_ASK, F_VOL, F_PREV, F_DELTA, F_IV, F_OI = "31", "84", "86", "87", "7741", "7308", "7633", "7638"
SNAP_BATCH = 50


class IbkrProvider:
    name, label = "ibkr", "IBKR"
    CHAIN_MONTHS = 1
    CHAIN_STRIKES = 20      # 现价两侧合计
    CHAIN_DEADLINE_S = 45.0  # 整条链的总时限

    def __init__(self, settings, *, transport: httpx.BaseTransport | None = None):
        self.s = settings
        self._transport = transport
        self._client: httpx.Client | None = None
        self._conid: dict[str, int] = {}
        self._months: dict[str, list[str]] = {}

    # ---- 配置 ----
    def base_url(self) -> str:
        u = (self.s.IBKR_API_URL or "").strip().rstrip("/")
        return u or f"https://{self.s.IBKR_HOST}:{self.s.IBKR_PORT}/v1/api"

    def config(self) -> dict:
        return {"api_url": self.s.IBKR_API_URL, "host": self.s.IBKR_HOST, "port": self.s.IBKR_PORT,
                "client_id": self.s.IBKR_CLIENT_ID, "effective_url": self.base_url()}

    def apply_config(self, cfg: dict) -> bool:
        before = self.config()
        if "api_url" in cfg:
            self.s.IBKR_API_URL = str(cfg.get("api_url") or "").strip()
        if cfg.get("host"):
            self.s.IBKR_HOST = str(cfg["host"]).strip()
        try:
            if cfg.get("port") not in (None, ""):
                self.s.IBKR_PORT = int(cfg["port"])
            if cfg.get("client_id") not in (None, ""):
                self.s.IBKR_CLIENT_ID = int(cfg["client_id"])
        except (TypeError, ValueError) as e:
            raise ProviderError(f"端口 / client_id 不合法: {e}") from e
        changed = self.config() != before
        if changed:
            self.close()
            self._conid.clear()
            self._months.clear()
        return changed

    # ---- HTTP ----
    def http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(base_url=self.base_url(), timeout=self.s.PROVIDER_TIMEOUT_S,
                                        verify=self.s.IBKR_VERIFY_SSL, transport=self._transport)
        return self._client

    def close(self) -> None:
        c, self._client = self._client, None
        if c is not None:
            c.close()

    def _get(self, path: str, **params):
        try:
            r = self.http().get(path, params=params)
        except httpx.HTTPError as e:
            raise ProviderError(f"IBKR {path}: {e.__class__.__name__}") from e
        if r.status_code != 200:
            raise ProviderError(f"IBKR {path}: HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError as e:
            raise ProviderError(f"IBKR {path}: 非 JSON") from e

    # ---- 探测 ----
    def probe_sync(self) -> dict:
        try:
            st = self._get("/iserver/auth/status")
        except ProviderError as e:
            return {"ok": False, "detail": str(e)}
        if not (isinstance(st, dict) and st.get("authenticated")):
            return {"ok": False, "detail": f"CP Gateway {self.base_url()} 可达，但会话未登录（authenticated=false）"}
        return {"ok": True, "detail": f"CP Gateway {self.base_url()} 已登录"}

    # ---- 合约 ----
    def conid(self, ticker: str) -> int:
        t = ticker.upper()
        if t in self._conid:
            return self._conid[t]
        res = self._get("/iserver/secdef/search", symbol=t)
        if not isinstance(res, list) or not res:
            raise ProviderError(f"IBKR 找不到合约 {t}")
        pick = next((x for x in res if str(x.get("symbol", "")).upper() == t), res[0])
        try:
            cid = int(pick["conid"])
        except (KeyError, TypeError, ValueError) as e:
            raise ProviderError(f"IBKR 合约 {t} 无 conid") from e
        for sec in pick.get("sections") or []:
            if sec.get("secType") == "OPT" and sec.get("months"):
                self._months[t] = [m for m in str(sec["months"]).split(";") if m]
        self._conid[t] = cid
        return cid

    def has_chain(self, ticker: str) -> bool:
        return True  # 能否拉到以实际请求为准（失败 → unavailable）

    def _snapshot(self, conids: list[int], fields: str) -> dict[int, dict]:
        """首次请求只建行情订阅（字段常为空）→ 缺字段时短暂等待后重试一次。"""
        out: dict[int, dict] = {}
        for attempt in range(2):
            res = self._get("/iserver/marketdata/snapshot", conids=",".join(map(str, conids)), fields=fields)
            for row in res if isinstance(res, list) else []:
                try:
                    out[int(row.get("conid") or row.get("conidEx"))] = row
                except (TypeError, ValueError):
                    continue
            if attempt == 0 and any(F_LAST not in out.get(c, {}) and F_BID not in out.get(c, {}) for c in conids):
                time.sleep(0.5)
                continue
            break
        return out

    def quote(self, ticker: str) -> dict | None:
        cid = self.conid(ticker)
        row = self._snapshot([cid], ",".join((F_LAST, F_BID, F_ASK, F_VOL, F_PREV))).get(cid, {})
        last = num(row.get(F_LAST))
        if last is None:
            return None
        return {"last_price": last, "bid": num(row.get(F_BID)), "ask": num(row.get(F_ASK)),
                "volume": num(row.get(F_VOL)), "prev_close_price": num(row.get(F_PREV))}

    def bars(self, ticker: str, ktype: str = "1m", limit: int = 30) -> list[dict]:
        cid = self.conid(ticker)
        res = self._get("/iserver/marketdata/history", conid=cid, period="1d", bar="1min" if ktype == "1m" else "5min")
        step = timedelta(minutes=1 if ktype == "1m" else 5)
        out = []
        for b in (res.get("data") if isinstance(res, dict) else None) or []:
            t = num(b.get("t"))
            if t is None:
                continue
            out.append({"dt": datetime.fromtimestamp(t / 1000, ET) + step, "open": num(b.get("o")), "high": num(b.get("h")),
                        "low": num(b.get("l")), "close": num(b.get("c")), "volume": num(b.get("v"))})
        return out[-limit:]

    def history_bars(self, ticker: str, day: str) -> list[dict]:
        """某交易日 1m（含盘前盘后）。单次最多约 1000 根 → 分 04–12、12–20 两段，startTime（UTC）为每段的结束时刻。"""
        cid = self.conid(ticker)
        got: dict[datetime, dict] = {}
        now = datetime.now(ET)
        d0 = datetime.fromisoformat(day).replace(tzinfo=ET)
        for lo, hi in ((4, 12), (12, 20)):
            if d0.replace(hour=lo) > now:
                break
            end = d0.replace(hour=hi).astimezone(timezone.utc).strftime("%Y%m%d-%H:%M:%S")
            res = self._get("/iserver/marketdata/history", conid=cid, period="8h", bar="1min", outsideRth="true",
                            startTime=end)
            for b in (res.get("data") if isinstance(res, dict) else None) or []:
                t = num(b.get("t"))
                if t is None:
                    continue
                dt = datetime.fromtimestamp(t / 1000, ET) + timedelta(minutes=1)
                if dt.date().isoformat() == day:
                    got[dt] = {"dt": dt, "open": num(b.get("o")), "high": num(b.get("h")), "low": num(b.get("l")),
                               "close": num(b.get("c")), "volume": num(b.get("v"))}
        return [got[k] for k in sorted(got)]

    # ---- 期权链 ----
    def option_chain(self, ticker: str) -> tuple[float | None, list[dict]]:
        t0 = time.monotonic()

        def budget():
            if time.monotonic() - t0 > self.CHAIN_DEADLINE_S:
                raise ProviderError(f"IBKR 期权链超时（>{self.CHAIN_DEADLINE_S:.0f}s）")

        cid = self.conid(ticker)
        q = self.quote(ticker)
        spot = q["last_price"] if q else None
        if not spot:
            raise ProviderError(f"IBKR {ticker} 无现价")
        months = self._months.get(ticker.upper()) or []
        if not months:
            raise ProviderError(f"IBKR {ticker} 无期权月份")
        today = datetime.now(ET).date().strftime("%Y%m%d")  # 美东日期，不随宿主机时区
        contracts: list[dict] = []
        for m in months[: self.CHAIN_MONTHS]:
            budget()
            st = self._get("/iserver/secdef/strikes", conid=cid, sectype="OPT", month=m)
            ks = sorted({float(k) for k in (st.get("call") or []) + (st.get("put") or []) if num(k) is not None}) \
                if isinstance(st, dict) else []
            ks = sorted(ks, key=lambda k: abs(k - spot))[: self.CHAIN_STRIKES]
            for k in sorted(ks):
                for right in ("C", "P"):
                    budget()
                    info = self._get("/iserver/secdef/info", conid=cid, sectype="OPT", month=m, strike=k, right=right)
                    for c in info if isinstance(info, list) else []:
                        mat = str(c.get("maturityDate") or "")
                        if len(mat) == 8 and mat >= today and c.get("conid"):
                            contracts.append({"conid": int(c["conid"]), "strike": k, "right": right, "mat": mat})
        exps = sorted({c["mat"] for c in contracts})[: self.s.CHAIN_MAX_EXPIRIES]
        contracts = [c for c in contracts if c["mat"] in exps]
        rows: list[dict] = []
        fields = ",".join((F_LAST, F_BID, F_ASK, F_VOL, F_DELTA, F_IV, F_OI))
        now = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
        for i in range(0, len(contracts), SNAP_BATCH):
            budget()
            part = contracts[i:i + SNAP_BATCH]
            snap = self._snapshot([c["conid"] for c in part], fields)
            for c in part:
                r = snap.get(c["conid"], {})
                rows.append({
                    "code": f"IBKR.{c['conid']}", "option_type": "CALL" if c["right"] == "C" else "PUT",
                    "option_strike_price": c["strike"],
                    "strike_time": f"{c['mat'][:4]}-{c['mat'][4:6]}-{c['mat'][6:]}",
                    "option_implied_volatility": num(r.get(F_IV)), "option_open_interest": num(r.get(F_OI)),
                    "volume": num(r.get(F_VOL)), "bid_price": num(r.get(F_BID)), "ask_price": num(r.get(F_ASK)),
                    "last_price": num(r.get(F_LAST)),
                    "option_delta": num(r.get(F_DELTA)), "update_time": now,
                })
        return spot, rows
