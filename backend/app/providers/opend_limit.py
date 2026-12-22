"""OpenD get_option_chain 限频（每 30 s 最多 10 次，同一连接共享）+ 当日缓存。
主图链刷新与扫描池同时拉链会互相挤爆额度，超限的返回以前被静默忽略 → 「链为空」。"""
from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime

from app.timeutil import ET

WINDOW_S, MAX_CALLS = 30.5, 9
CALL_TIMEOUT_S = 30.0   # 单次 OpenD 调用上限：无超时的同步调用卡死会连带占住限频锁，整条链刷新停更


def call_with_timeout(fn, timeout: float = CALL_TIMEOUT_S):
    """在守护线程里跑同步调用，超时即放弃（线程随调用自然结束）。返回 (done, result_or_exc)。"""
    box: list = []

    def run():
        try:
            box.append((True, fn()))
        except BaseException as e:  # noqa: BLE001
            box.append((False, e))
    th = threading.Thread(target=run, name="opend-call", daemon=True)
    th.start()
    th.join(timeout)
    if not box:
        raise TimeoutError(f"OpenD 调用超过 {timeout:.0f} s 无响应")
    ok, v = box[0]
    if not ok:
        raise v
    return v


class _State:
    def __init__(self):
        self.lock, self.calls, self.cache = threading.Lock(), deque(), {}


def _state(ctx) -> _State:
    st = getattr(ctx, "_ign_chain_state", None)
    if not isinstance(st, _State):
        st = _State()
        try:
            ctx._ign_chain_state = st
        except AttributeError:
            pass
    return st


def option_chain(ctx, ok, code: str, expiry: str):
    """工作线程调用（可能等待额度）。合约列表按天缓存：同一到期日一天只请求一次。返回 (ret, df)。"""
    st = _state(ctx)
    key = (datetime.now(ET).date(), code, expiry)  # 美东日期：链缓存按交易日分组
    with st.lock:
        if key in st.cache:
            return ok, st.cache[key]
        while st.calls and time.monotonic() - st.calls[0] > WINDOW_S:
            st.calls.popleft()
        if len(st.calls) >= MAX_CALLS:
            time.sleep(max(0.0, WINDOW_S - (time.monotonic() - st.calls.popleft())))
        st.calls.append(time.monotonic())
        ret, df = call_with_timeout(lambda: ctx.get_option_chain(code, start=expiry, end=expiry))
        if ret == ok:
            st.cache = {k: v for k, v in st.cache.items() if k[0] == key[0]}
            st.cache[key] = df
        return ret, df
