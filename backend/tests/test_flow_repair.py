"""回放缓存 flow 段修复（用面板归档补 12-15 缺口）：纯函数 + 命令，全部在 tmp_path 临时副本里，0 真实数据。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.engine.flow_repair import NOTE, RepairError, overlap_error, rebuild_flow

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import repair_replay_flow_from_panel as cmd  # noqa: E402

DAY = "2026-12-15"
T0 = 1797327060   # 09:31（分钟末 ET 挂钟秒）


def _cols(n=10, skip=()):
    ts = [T0 + 60 * i for i in range(n) if i not in skip]
    k = len(ts)
    f = lambda step: [round(step * (i + 1), 2) for i in range(k)]  # noqa: E731
    return {"time": ts, "call_sh": f(10), "put_sh": f(-4), "call_usd": f(1000), "put_usd": f(-300), "dte0_sh": f(3), "dte0_usd": f(500),
            "ncp": f(100), "npp": f(40), "ncp_otm": f(10), "npp_otm": f(5), "dw": f(7), "dw_otm": f(2)}


def _old(n=10, skip=()):
    """旧回放缓存：与归档同一份数据，只是少了 skip 的分钟（后续累计也因此偏小）。"""
    c = _cols(n)
    keep = [i for i in range(n) if i not in skip]
    ser = [{"time": c["time"][i], "hiro_shares": 0, "hiro_usd": c["call_usd"][i] + c["put_usd"][i], "hiro_0dte_usd": c["dte0_usd"][i],
            "ncp": c["ncp"][i], "npp": c["npp"][i], "ncp_otm": c["ncp_otm"][i], "npp_otm": c["npp_otm"][i]} for i in keep]
    return {"ticker": "SPY", "status": "ok", "last_ts": "x", "series": ser, "hiro": {}, "tide": {"cap_usd": 2e6}, "counts": {"a": 1},
            "hiro_ohlc": {}, "degradations": ["旧提示"]}


def test_rebuild_series_hiro_windows_ohlc():
    cols = _cols()
    new = rebuild_flow(_old(skip=(3, 4, 5)), cols)
    assert len(new["series"]) == 10 and new["repaired"] == {"source": "flow_panel", "points": 10, "old_points": 7}
    last = new["series"][-1]
    assert last["hiro_usd"] == pytest.approx(10000 - 3000) and last["hiro_shares"] == pytest.approx(60) and last["hiro_0dte_usd"] == 5000
    h = new["hiro"]
    assert h["total_usd"] == pytest.approx(7000) and h["call_usd"] == 10000 and h["hiro_0dte_usd"] == 5000
    # 5 分钟窗 = 末点 − 5 分钟前（第 5 点累计 3500 → 7000 − 3500）
    assert h["windows_usd"]["5m"] == pytest.approx(7000 - 3500)
    assert new["tide"]["net"] == pytest.approx(1000 - 400) and new["tide"]["cap_usd"] == 2e6
    for k in ("all:any", "single:any", "all:next", "single:next"):
        assert len(new["hiro_ohlc"][k]) == 10
    r = new["hiro_ohlc"]["single:any"][4]
    assert (r["o"], r["c"]) == (pytest.approx(4 * 700), pytest.approx(5 * 700)) and r["h"] >= r["c"] >= r["l"]
    assert set(r["call"]) == {"o", "h", "l", "c"} and "call" not in new["hiro_ohlc"]["single:next"][0]
    assert new["counts"] == {"a": 1} and NOTE in new["degradations"] and "旧提示" in new["degradations"]


def test_rebuild_is_idempotent_and_does_not_mutate_input():
    old = _old(skip=(3,))
    snap = json.dumps(old, sort_keys=True)
    once = rebuild_flow(old, _cols())
    twice = rebuild_flow(once, _cols())
    assert json.dumps(old, sort_keys=True) == snap
    assert twice["degradations"].count(NOTE) == 1


def test_rebuild_rejects_bad_archive():
    with pytest.raises(RepairError):
        rebuild_flow(_old(), {"time": [T0]})
    bad = _cols(); del bad["dte0_usd"]
    with pytest.raises(RepairError):
        rebuild_flow(_old(), bad)


def test_overlap_reports_gaps_and_head_match():
    old = _old(skip=(4, 5, 6, 7))
    chk = overlap_error(old, rebuild_flow(old, _cols()))
    assert chk["head_excess_diff_usd"] == 0 and chk["old_minutes_missing_in_new"] == 0
    assert chk["old_gaps"] and chk["old_gaps"][0][2] >= 4


def _tree(tmp_path, complete=True, head_shift=0.0, skip=(3, 4, 5, 6)):
    fp = tmp_path / "cache" / "flow_panel" / DAY
    rp = tmp_path / "cache" / "replay" / DAY
    fp.mkdir(parents=True); rp.mkdir(parents=True)
    cols = _cols()
    (fp / "SPY.json").write_text(json.dumps({"complete": complete, "cols": cols}), encoding="utf-8")
    old = _old(skip=skip)
    for r in old["series"][:3]:
        r["ncp"] += head_shift
    (rp / "SPY.json").write_text(json.dumps({"v": 6, "ticker": "SPY", "day": DAY, "bars_n": 390, "flow": old, "signals": {"x": 1}}), encoding="utf-8")
    return rp / "SPY.json"


def test_command_dry_run_writes_nothing(tmp_path):
    p = _tree(tmp_path)
    before = p.read_bytes()
    r = cmd.repair_one(tmp_path, DAY, "SPY", apply=False)
    assert r["ok"] and not r["applied"] and r["new_points"] == 10 and r["old_points"] == 6
    assert p.read_bytes() == before and not list(p.parent.glob("*.bak*"))


def test_command_apply_backs_up_then_patches_only_flow(tmp_path):
    p = _tree(tmp_path)
    before = p.read_bytes()
    r = cmd.repair_one(tmp_path, DAY, "SPY", apply=True)
    assert r["ok"] and r["applied"]
    bak = p.with_name("SPY.json.bak-prepatch")
    assert bak.read_bytes() == before                      # 原文件完整备份
    d = json.loads(p.read_text(encoding="utf-8"))
    assert len(d["flow"]["series"]) == 10 and d["signals"] == {"x": 1} and d["bars_n"] == 390 and d["v"] == 6
    cmd.repair_one(tmp_path, DAY, "SPY", apply=True)       # 再跑一次：备份不被覆盖
    assert bak.read_bytes() == before


def test_command_refuses_incomplete_or_mismatched_archive(tmp_path):
    p = _tree(tmp_path, complete=False)
    r = cmd.repair_one(tmp_path, DAY, "SPY", apply=True)
    assert not r["ok"] and "不完整" in r["why"] and not p.with_name("SPY.json.bak-prepatch").exists()
    p2 = _tree(tmp_path / "b", head_shift=5e6)             # 开盘头几分钟 NCP 对不上 → 映射可疑
    r2 = cmd.repair_one(tmp_path / "b", DAY, "SPY", apply=True)
    assert not r2["ok"] and "映射可疑" in r2["why"] and not p2.with_name("SPY.json.bak-prepatch").exists()


def test_command_missing_files(tmp_path):
    assert not cmd.repair_one(tmp_path, DAY, "NOPE", apply=True)["ok"]
