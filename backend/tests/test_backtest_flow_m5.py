import sys
from pathlib import Path
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import backtest_flow_m5 as bt


def test_robust_excursion_statistics():
    def event(mfe,mae):
        return dict(mfe=mfe,mae=mae,false_positive=None,period="other",
                    return_5m=None,return_15m=None,return_30m=None)
    rows=[event(.01,-1e-10),event(.02,-.01),event(.02,-.02),event(.005,0)]
    result=bt.metrics(rows)
    assert result["agg_mfe_mae"]==pytest.approx(.055/.0300000001)
    assert result["median_mfe_mae"]==2
    assert result["mae_zero_count"]==1
    assert result["mae_lt_1bp_count"]==2
    assert result["mae_nonzero_lt_1bp_count"]==1


def test_source_completeness_keeps_partial_and_sparse_days_separate():
    def cover(day, rows, warming):
        return dict(day=day,flow_rows=rows,warming=warming,pulse="evaluated")
    assert bt.quality_for(cover("2026-12-11",1000,16))==("sqlite_full","complete")
    assert bt.quality_for(cover("2026-12-15",1000,263))==("sqlite_full","partial")
    assert bt.quality_for(cover("2026-12-16",1000,203))==("sqlite_full","partial")
    assert bt.quality_for(cover("2026-12-03",0,523))==("parquet_reduced","excluded_sparse")
    assert bt.quality_for(cover("2026-12-04",0,340))==("parquet_reduced","excluded_sparse")
    assert bt.quality_for(cover("2026-12-10",0,22))==("parquet_reduced","complete")


@pytest.fixture(scope="module")
def compiled():
    bt.causal_module5()
    return bt.rp


def test_completed_five_minute_bucket_forward_fill(compiled):
    values={0:10,1:99999}
    assert compiled.closed_value(values,3) is None
    assert compiled.closed_value(values,4)==10
    for minute in range(5,9):
        assert compiled.closed_value(values,minute)==10
    assert compiled.closed_value(values,9)==99999
    assert compiled.completed_bucket(8)==0


def test_charm_child_windows_deduplicate_missing(compiled):
    rec=compiled.Rec()
    detector="5.3 Charm\u9489\u4f4f"
    for minute in range(390):
        result=bt.rp.sg.detect_charm_bid_and_eod_pin({},minute)
        rec.add(detector,minute,result)
    counts=rec.missing[detector]
    assert counts["chex_15m_usd"]==121
    assert counts["chex_p80"]==121
    assert counts["k_pin"]==81
    assert any("\u975e\u8bc4\u4f30\u7a97\u53e3" in c for c in rec.status.values())


def test_g4_ablation_recalculates_total_and_does_not_mutate_production():
    from tests.test_flow_pulse import frames,bull_flow
    from app.engine import flow_pulse as fp
    tape=frames(spot_path=lambda i:7000+i*.03,per_frame=bull_flow)
    analytics={"net_gex":-1e8,"full_tape_active":True,"mins_to_close":200}
    baseline=fp.calculate_flow_pulse(tape,analytics)
    for variant in ("g4_cap10","g4_sweep_only"):
        result=bt.counterfactual_pulse(tape,analytics,baseline,variant)
        for side in ("C","P"):
            gate=result["gates"][side]
            assert gate["g4"]<=10
            assert result["scores"][side]==sum(gate[k] for k in ("g1","g2","g3","g4"))
            assert gate["g1"]==baseline["gates"][side]["g1"]
    assert fp.calculate_flow_pulse(tape,analytics)==baseline
