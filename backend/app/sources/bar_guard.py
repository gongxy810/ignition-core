"""Low-frequency OHLC lineage diagnostics and canonical-frame validation."""
import json
import logging
import math
import time

log = logging.getLogger("app.bar_audit")
_last_log = {}


def valid_bar(bar):
    try:
        o,h,l,c=(float(bar[k]) for k in ("open","high","low","close"))
        return (all(math.isfinite(v) and v>0 for v in (o,h,l,c))
                and l<=min(o,c)<=max(o,c)<=h and int(bar["time"])%60==0)
    except (KeyError,TypeError,ValueError,OverflowError):
        return False


def audit_bar(ticker, prev, new, stage, reason=None):
    if not prev or prev.get("time")!=new.get("time"):
        return
    shrink=new["low"]>prev["low"] or new["high"]<prev["high"]
    spike=(prev["low"]-new["low"])/max(prev["open"],prev["close"])>.0015
    if not (shrink or spike or reason):
        return
    key=(ticker,stage,reason or ("shrink" if shrink else "spike"))
    now=time.monotonic()
    if now-_last_log.get(key,-1e30)<5:
        return
    _last_log[key]=now
    fields=("open","high","low","close")
    record={"ticker":ticker,"timeframe":"1m","source":new.get("src"),"msg_type":new.get("msg_type"),
            "bar_time":new["time"],"prev_ohlc":{k:prev[k] for k in fields},
            "new_ohlc":{k:new[k] for k in fields},"prev_msg_type":prev.get("msg_type"),
            "trade_cond":new.get("trade_cond"),"odd_lot":new.get("odd_lot"),"volume":new.get("volume"),
            "recv_ts_ms":new.get("recv_ts_ms"),"event_ts_ms":new.get("event_ts_ms"),
            "stage":stage,"reason":reason}
    log.warning("bar_transition %s",json.dumps(record,ensure_ascii=False))
