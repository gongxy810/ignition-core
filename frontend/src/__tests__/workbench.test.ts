import { describe, expect, it } from 'vitest';
import { CLOUD_FILL, CLOUD_PAIRS, EMA_DEFAULTS, buildEmaLines, computeEma } from '../indicators/ema';
import { filterFeed, fmtUsdK, gexRows, ladderView, sideLabel, skewView } from '../panel/workbench';
import { detName, surfaceWithRef, triggerTimeline } from '../panel/SidePanels';
import { rulerLayout } from '../scanner/PriceRuler';
import { sortCards } from '../scanner/AmbushGrid';
import type { CandleBar } from '../chart/types';
import type { FeedRow, LadderResp } from '../panel/types';
import type { AmbushCardData } from '../scanner/types';

const bars = (n: number) => Array.from({ length: n }, (_, i) => ({ time: i * 60, open: 100 + i, high: 101 + i, low: 99 + i, close: 100 + i, volume: 1 })) as unknown as CandleBar[];

describe('EMA 云 5 线', () => {
  it('周期 / 颜色 / 线宽按规范', () => {
    expect(EMA_DEFAULTS.map((d) => d.period)).toEqual([9, 13, 24, 48, 200]);
    expect(EMA_DEFAULTS.map((d) => d.color)).toEqual(['#FACC15', '#F97316', '#3B82F6', '#A855F7', '#EF4444']);
    expect(EMA_DEFAULTS.map((d) => d.width)).toEqual([1.2, 1.4, 1.4, 1.6, 1.8]);
    expect(CLOUD_FILL).toEqual({ bull: 'rgba(16, 185, 129, 0.12)', bear: 'rgba(239, 68, 68, 0.14)' });
    expect(CLOUD_PAIRS['13-48']).toEqual([1, 3]);
    expect(CLOUD_PAIRS['9-24']).toEqual([0, 2]);
  });
  it('缺项输入（旧工作区）回落默认值，5 条线全开', () => {
    const lines = buildEmaLines(bars(30), { ema1Period: 13 });
    expect(lines.map((l) => l.period)).toEqual([9, 13, 24, 48, 200]);
    expect(lines.every((l) => l.visible)).toBe(true);
    expect(lines[0].values[29]).toBeCloseTo(computeEma(bars(30), 9)[29] as number, 9);
    // 上升序列：快线在慢线之上（多头排列 → 云带填青绿）
    expect((lines[1].values[29] as number) > (lines[3].values[29] as number)).toBe(true);
  });
});

describe('STRIKE LADDER / GEX / SKEW 视图', () => {
  const lad: LadderResp = {
    mode: 'day', status: 'ok', spot: 701, atm: 700,
    rows: [{ strike: 705, call_prem: 1000, put_prem: 0 }, { strike: 700, call_prem: 4000, put_prem: 2000, call_big: 1 }, { strike: 695, call_prem: 0, put_prem: 500 }],
  };
  it('条宽按全表最大值归一，现价线插在第一档 ≤ 现价之前', () => {
    const v = ladderView(lad);
    expect(v.rows.map((r) => r.cw)).toEqual([0.25, 1, 0]);
    expect(v.rows[1].pw).toBe(0.5);
    expect(v.rows[1].atm).toBe(true);
    expect(v.splitAt).toBe(1);
    expect(ladderView({ ...lad, status: 'unavailable' }).rows).toEqual([]);
  });
  it('GEX 对称表：净值 > 0 放 Call 列，< 0 放 Put 列，不拆出不存在的分量', () => {
    const g = gexRows({ by_strike: { strike: [690, 700, 710], gex_usd_1pct: [-2e8, 1e8, 4e8] } }, null, 705);
    expect(g.rows.map((r) => r.strike)).toEqual([710, 700, 690]);
    expect(g.rows[0].call).toBe(4e8);
    expect(g.rows[2].put).toBe(-2e8);
    expect(g.rows[2].call).toBeNull();
    expect(g.splitAt).toBe(1);
  });
  it('IV SKEW 读数取第一条 ok 切片；COVERAGE 规格未定义为 null', () => {
    const v = skewView({ status: 'ok', slices: [{ expiry: '2026-12-10', status: 'insufficient_sample' }, { expiry: '2026-12-11', status: 'ok', skew: { atm_iv: 0.2, rr25: -0.03, bf25: 0.01 } }] });
    expect(v).toEqual({ expiry: '2026-12-11', atm: 0.2, rr25: -0.03, bf25: 0.01, coverage: null });
    expect(skewView({ status: 'no_source' })).toBeNull();
  });
  it('检测器名不露内部 ID', () => {
    expect(detName('5.1_gamma_squeeze')).toBe('5.1 γ挤压');
    expect(detName('x')).toBe('信号');
  });
  it('5.4 两个检测器徽章不重名：Vanna压降 / 鲸鱼扫单', () => {
    expect(detName('5.4_vanna_crush')).toBe('5.4 Vanna压降');
    expect(detName('5.4_whale_sweep')).toBe('5.4 鲸鱼扫单');
  });
  it('当日触发时间线：优先 triggered_history，倒序；旧后端退回 events', () => {
    const hist = [{ ts: 100, signal: 'A' }, { ts: 300, signal: 'B' }, { ts: 200, signal: 'C' }];
    expect(triggerTimeline({ status: 'ok', events: [], triggered_history: hist }).map((r) => r.signal)).toEqual(['B', 'C', 'A']);
    const ev = [{ day: 'd', ts: 5, detector: '5.2_hiro_divergence', signal: 'X', payload: { direction: 'down', wall: 7000 } }];
    const tl = triggerTimeline({ status: 'ok', events: ev });
    expect(tl[0]).toMatchObject({ signal: 'X', module: '5.2', direction: 'down', price: 7000 });
  });
});

describe('FEED', () => {
  const row = (o: Partial<FeedRow>): FeedRow => ({ ts: 0, time: '15:59:00', uid: 'u', expiry: '2026-12-18', strike: 700, right: 'C', price: 1, size: 1,
    prem: 100, bid: 1, ask: 1.2, spot: 700, side: 1, delta: 0.5, iv: 0.2, ...o });
  it('过滤与方向标签', () => {
    const rs = [row({ uid: 'a' }), row({ uid: 'b', right: 'P', prem: 60_000 })];
    expect(filterFeed(rs, 'call').map((r) => r.uid)).toEqual(['a']);
    expect(filterFeed(rs, 'big').map((r) => r.uid)).toEqual(['b']);
    expect(sideLabel(row({ side: 1 }))).toEqual({ text: '买C', tone: 'up' });
    expect(sideLabel(row({ side: 1, right: 'P' }))).toEqual({ text: '买P', tone: 'down' });
    expect(sideLabel(row({ side: null })).text).toBe('—');
    expect(fmtUsdK(1_234_567)).toBe('$1.23M');
    expect(fmtUsdK(319_100)).toBe('$319.1K');
  });
});

describe('PriceRuler', () => {
  it('做多：SL → 入场 → TP1 → TP2 从左到右，现价按比例落位', () => {
    const l = rulerLayout({ direction: 'LONG', spot: 664, entry: 665, sl: 660, tp1: 670, tp2: 680 });
    const keys = l.points.filter((p) => p.key !== 'SPOT').map((p) => p.key);
    expect(keys).toEqual(['SL', 'ENTRY', 'TP1', 'TP2']);
    const x = Object.fromEntries(l.points.map((p) => [p.key, p.x]));
    expect(x.SL).toBeLessThan(x.ENTRY); expect(x.ENTRY).toBeLessThan(x.TP1); expect(x.TP1).toBeLessThan(x.TP2);
    expect(x.SL).toBeCloseTo(6); expect(x.TP2).toBeCloseTo(94);
    expect(x.SPOT).toBeCloseTo(6 + (4 / 20) * 88);
    expect(l.segments).toEqual([{ from: x.SL, to: x.ENTRY, color: '#F43F5E' }, { from: x.ENTRY, to: x.TP2, color: '#10B981' }]);
  });
  it('做空：TP2 → TP1 → 入场 → SL 从左到右', () => {
    const l = rulerLayout({ direction: 'SHORT', spot: 101, entry: 100, sl: 103, tp1: 97, tp2: 94 });
    expect(l.points.filter((p) => p.key !== 'SPOT').map((p) => p.key)).toEqual(['TP2', 'TP1', 'ENTRY', 'SL']);
    const xs = l.points.filter((p) => p.key !== 'SPOT').map((p) => p.x);
    expect([...xs].sort((a, b) => a - b)).toEqual(xs);
    const red = l.segments.find((s) => s.color === '#F43F5E')!;
    expect(red.from).toBeCloseTo(l.points.find((p) => p.key === 'ENTRY')!.x);
  });
  it('标签分上下排，过近水平推开不重叠，圆点仍在真实价位', () => {
    const l = rulerLayout({ direction: 'LONG', spot: 665.1, entry: 665, sl: 660, tp1: 670, tp2: 680 });
    const top = l.points.filter((p) => p.row === 'top').sort((a, b) => a.x - b.x);
    expect(top.map((p) => p.key)).toEqual(['ENTRY', 'SPOT', 'TP2']);
    expect(top[1].lx - top[0].lx).toBeGreaterThanOrEqual(20);           // 入场与现价几乎重合 → 标签推开
    expect(top[1].x - top[0].x).toBeLessThan(1);                         // 圆点不动
    expect(Math.max(...l.points.map((p) => p.lx))).toBeLessThanOrEqual(91);
    expect(l.points.filter((p) => p.row === 'bottom').map((p) => p.key).sort()).toEqual(['SL', 'TP1']);
  });
});

describe('埋伏标尺筛选排序', () => {
  const c = (symbol: string, direction: 'LONG' | 'SHORT' | null, grade: AmbushCardData['grade'], rr: number | null) =>
    ({ symbol, direction, grade, rr, tags: {} }) as AmbushCardData;
  const cards = [c('A', 'LONG', 'B', 3), c('B', 'SHORT', 'A+', 1.2), c('C', null, null, null)];
  it('按 R:R / 评级 / 方向', () => {
    expect(sortCards(cards, 'all', 'rr').map((x) => x.symbol)).toEqual(['A', 'B', 'C']);
    const withNone = [{ ...c('N', null, 'A+', 9), status_code: 'no_structure' } as AmbushCardData, { ...c('O', 'LONG', 'B', 0.5), status_code: 'ok' } as AmbushCardData];
    expect(sortCards(withNone, 'all', 'rr').map((x) => x.symbol)).toEqual(['O', 'N']);  // 有结构在前
    expect(sortCards(cards, 'all', 'grade').map((x) => x.symbol)).toEqual(['B', 'A', 'C']);
    expect(sortCards(cards, 'short', 'rr').map((x) => x.symbol)).toEqual(['B']);
    expect(sortCards(cards, 'aplus', 'rr').map((x) => x.symbol)).toEqual(['B']);
  });
});

describe('IV SKEW 参考 SPY', () => {
  const get = async (t: string) => (t === 'SPX' ? { status: 'no_source' } : { status: 'ok', ticker: t });
  it('SPX 无链 → SPY 曲面并标参考', async () => {
    expect(await surfaceWithRef('SPX', get as never)).toEqual({ status: 'ok', ticker: 'SPY', refTicker: 'SPY' });
    expect((await surfaceWithRef('QQQ', get as never)).refTicker).toBeUndefined();
  });
});

// ---------------- 本轮：流向线独立开关 / 超时保护 / IV SKEW 通用回退 / GEX 扩档 ----------------
import { FLOW_LINES_KEY, flowLineOpts, flowLinesTitle, loadFlowLineOpts, setFlowLine } from '../indicators/overlays';
import { pollMsg, withTimeout } from '../panel/workbench';

describe('流向线三开关', () => {
  it('任意组合持久化到 localStorage，图例只列开启的线', () => {
    setFlowLine('hiro', true); setFlowLine('odte', false); setFlowLine('cp', true);
    expect(JSON.parse(localStorage.getItem(FLOW_LINES_KEY)!)).toEqual({ hiro: true, odte: false, cp: true });
    expect(loadFlowLineOpts()).toEqual({ hiro: true, odte: false, cp: true });
    expect(flowLinesTitle(['HIRO', 'C−P'])).toBe('流向线 HIRO / C−P（归一）');
    expect(flowLinesTitle([])).toBe('流向线 · —');
    setFlowLine('odte', true);
    expect(flowLineOpts.odte).toBe(true);
  });
});

describe('超时保护与空态', () => {
  it('3 s 超时 reject；文案不停在加载中', async () => {
    await expect(withTimeout(new Promise(() => undefined), 10)).rejects.toThrow('timeout');
    await expect(withTimeout(Promise.resolve(1), 10)).resolves.toBe(1);
    expect(pollMsg('timeout', null)).toContain('超时');
    expect(pollMsg('error', 'HTTP 500')).toContain('HTTP 500');
  });
  it('任一标的无链 / 请求失败 → 回退 SPY 并标参考', async () => {
    const get = async (t: string) => {
      if (t === 'QQQ') return { status: 'pending', ticker: 'QQQ' };
      if (t === 'SPX') throw new Error('boom');
      return { status: 'ok', ticker: 'SPY' };
    };
    expect((await surfaceWithRef('QQQ', get as never)).refTicker).toBe('SPY');
    expect((await surfaceWithRef('SPX', get as never)).refTicker).toBe('SPY');
    expect((await surfaceWithRef('SPY', get as never)).refTicker).toBeUndefined();
  });
});

describe('GEX BY STRIKE 扩档', () => {
  it('现价上下各 15 档', () => {
    const strike = Array.from({ length: 101 }, (_, i) => 6950 + i * 5);
    const exp = { by_strike: { strike, gex_usd_1pct: strike.map((k) => (k % 10 ? -1e6 : 2e6)) } };
    const g = gexRows(exp as never, null, 7047, 30);
    expect(g.rows.length).toBe(30);
    expect(g.rows.filter((r) => r.strike > 7047).length).toBe(15);
    expect(g.rows[g.splitAt].strike).toBe(7045);
  });
});

// ---------------- HIRO 控制条 ----------------
import { HIRO_COLORS_KEY, HIRO_COLOR_DEFAULTS, HIRO_KEY, fmtHiro, hiroQuery, loadHiroColors, loadHiroOpts, setHiro, setHiroColors } from '../indicators/hiro';
import { flowLinesInputsSchema, hiroLines } from '../indicators/overlays';

describe('HIRO 控制条', () => {
  it('持久化与查询参数', () => {
    setHiro({ mode: 'put_call', nextExpiry: true, allTrades: false, style: 'candle' });
    expect(JSON.parse(localStorage.getItem(HIRO_KEY)!).mode).toBe('put_call');
    expect(loadHiroOpts()).toEqual({ mode: 'put_call', nextExpiry: true, allTrades: false, style: 'candle' });
    expect(hiroQuery()).toEqual({ mode: 'put_call', next_expiry: 'true', all_trades: 'false' });  // All Trades 关 → 主视图取 NextExpiry
    setHiro({ mode: 'total', nextExpiry: false, allTrades: true, style: 'line' });
  });
  it('读数格式（真实美元）', () => {
    expect(fmtHiro(-4.11e9)).toBe('-4.11B');
    expect(fmtHiro(812.5e6)).toBe('+812.5M');
    expect(fmtHiro(null)).toBe('—');
  });
  it('All Trades / Next Expiry 独立：Put/Call 最多 4 条同尺度，Total Line 可叠 2 条', () => {
    const ln = (c: number) => ({ series: [{ time: 600, c: 0 }, { time: 660, c }], last_usd: c });
    const f = { status: 'ok', hiro_lines: { calls_all: ln(-4.37e9), puts_all: ln(2e9), calls_next_expiry: ln(1e8), puts_next_expiry: ln(-3e8),
      total_all: ln(-2.37e9), total_next_expiry: ln(-2e8) },
      hiro_view: { series: [{ time: 600, o: 0, h: 1, l: -1, c: 0 }, { time: 660, o: 0, h: 1, l: -3, c: -2 }] } } as never;
    const pick = (mode: 'total' | 'put_call', all: boolean, ne: boolean, style: 'line' | 'candle' = 'line') =>
      hiroLines(f, { mode, nextExpiry: ne, allTrades: all, style }, (x) => x * 1000, HIRO_COLOR_DEFAULTS, 'SPX');
    expect(pick('put_call', true, true).map((l) => [l.label, l.color])).toEqual([
      ['SPX Calls All', '#F97316'], ['SPX Puts All', '#3B82F6'], ['SPX Calls NextExpiry', '#22C55E'], ['SPX Puts NextExpiry', '#93C5FD']]);
    expect(pick('put_call', false, true).map((l) => l.label)).toEqual(['SPX Calls NextExpiry', 'SPX Puts NextExpiry']);
    expect(pick('put_call', false, false)).toHaveLength(0);
    expect(pick('total', true, true).map((l) => l.label)).toEqual(['SPX Total All', 'SPX Total NextExpiry']);
    expect(pick('total', true, true)[1].dash).toEqual([5, 3]);
    const tc = pick('total', true, true, 'candle');
    expect(tc[0].bars?.[1][1]).toEqual({ o: 0, h: 1, l: -3, c: -2 });  // 主选口径（All）画 K 线
    expect(tc[1].bars).toBeUndefined();  // 另一口径只画线，不叠第二组 K 线
    expect(pick('total', false, true, 'candle')[0].bars).toBeDefined();
  });
  it('All Trades 与 Next Expiry 可同开', () => {
    expect(setHiro({ allTrades: true, nextExpiry: true })).toMatchObject({ nextExpiry: true, allTrades: true });
    expect(setHiro({ allTrades: false })).toMatchObject({ nextExpiry: true, allTrades: false });
    expect(hiroQuery()).toMatchObject({ next_expiry: 'true' });
    setHiro({ allTrades: true, nextExpiry: false });
  });
  it('颜色持久化：设置面板改色写 localStorage，非法值忽略', () => {
    expect(setHiroColors({ callsAll: '#123456', putsAll: 'not-a-color' })).toBe(true);
    expect(JSON.parse(localStorage.getItem(HIRO_COLORS_KEY)!).callsAll).toBe('#123456');
    expect(loadHiroColors().putsAll).toBe('#3B82F6');
    expect(setHiroColors({ callsAll: '#123456' })).toBe(false);
    setHiroColors({ callsAll: '#F97316' });
    const sch = flowLinesInputsSchema();
    expect(sch.filter((r) => r.type === 'color')).toHaveLength(8);
  });
});

import { vixFromItem } from '../panel/VixTag';
describe('VIX 读数', () => {
  it('只认 quote:VIX', () => {
    expect(vixFromItem({ type: 'quote', ticker: 'VIX', quote: { last_price: 17.42 } })).toBe(17.42);
    expect(vixFromItem({ type: 'quote', ticker: 'SPY', quote: { last_price: 700 } })).toBeNull();
    expect(vixFromItem({ type: 'quote', ticker: 'VIX', quote: {} })).toBeNull();
  });
});

// ---------------- 数据源切换 ----------------
import { PROVIDER_DEFAULTS, PROVIDER_KEY, loadProvider, saveProvider, toConfig } from '../panel/provider';

describe('数据源切换（Moomoo / IBKR / Webull）', () => {
  it('表单持久化：地址端口存 localStorage，密钥不落盘', () => {
    const p = structuredClone(PROVIDER_DEFAULTS);
    p.active = 'webull';
    p.form.webull = { api_url: 'http://127.0.0.1:8899', app_key: 'k123', token: 'secret' };
    p.form.ibkr.port = '5001';
    saveProvider(p);
    const raw = localStorage.getItem(PROVIDER_KEY)!;
    expect(raw).not.toContain('secret');
    const back = loadProvider();
    expect(back.active).toBe('webull');
    expect(back.form.webull.api_url).toBe('http://127.0.0.1:8899');
    expect(back.form.ibkr.port).toBe('5001');
    localStorage.setItem(PROVIDER_KEY, '{"active":"nightwatch"}');
    expect(loadProvider().active).toBe('moomoo');  // 夜航社不是可选源
    localStorage.removeItem(PROVIDER_KEY);
  });
  it('表单 → 后端 config：端口转数字，空密钥不发', () => {
    const f = structuredClone(PROVIDER_DEFAULTS.form);
    expect(toConfig('moomoo', f)).toEqual({ host: '127.0.0.1', port: 11111 });
    expect(toConfig('ibkr', f)).toMatchObject({ port: 5000, client_id: 1 });
    expect(toConfig('webull', f)).toEqual({ api_url: '' });
    f.webull.token = ' t ';
    expect(toConfig('webull', f)).toEqual({ api_url: '', token: 't' });
  });
});

// ---------------- 布局：右侧面板 + MOC 浮卡 ----------------
import { SIDE_DEFAULT, SIDE_KEY, loadSide, normalize, resetSide, setSide, sideLayout, withCollapse, withMaximize, withMove,
  withOtherCol, withSplit, withWidth, COL_MIN_W, SLOT_MIN_PX } from '../panel/sideLayout';
import { MOC_BOX_KEY, clampBox, loadBox, saveBox } from '../panel/floatBox';

describe('右侧面板布局', () => {
  it('列宽限幅、分隔条保持权重和且不小于最小高度', () => {
    expect(withWidth(SIDE_DEFAULT, 0, 50).widths[0]).toBe(COL_MIN_W);
    const s = withSplit(SIDE_DEFAULT, 0, 0, 100, 400);
    const [a, b] = s.cols[0];
    expect(a.size + b.size).toBeCloseTo(100);
    expect((a.size / 100) * 400).toBeCloseTo(224 + 100);
    const tiny = withSplit(SIDE_DEFAULT, 0, 0, -1000, 400).cols[0][0];
    expect((tiny.size / 100) * 400).toBeCloseTo(SLOT_MIN_PX);
  });
  it('重排 / 换列 / 折叠 / 放大', () => {
    expect(withMove(SIDE_DEFAULT, 'skew', -1).cols[0].map((x) => x.id)).toEqual(['skew', 'ladder']);
    expect(withMove(SIDE_DEFAULT, 'ladder', -1)).toBe(SIDE_DEFAULT);
    const m = withOtherCol(SIDE_DEFAULT, 'gex');
    expect(m.cols[0].map((x) => x.id)).toEqual(['ladder', 'skew', 'gex']);
    expect(withCollapse(SIDE_DEFAULT, 'radar').cols[1][2].collapsed).toBe(true);
    const mx = withMaximize(SIDE_DEFAULT, 'gex');
    expect(mx.cols[1].map((x) => x.collapsed)).toEqual([false, true, true]);
    expect(withMaximize(mx, 'gex').cols[1].map((x) => x.collapsed)).toEqual([false, false, false]);
  });
  it('持久化、非法数据回默认、一键重置', () => {
    setSide(withWidth(withOtherCol(SIDE_DEFAULT, 'radar'), 1, 420));
    expect(loadSide().widths[1]).toBe(420);
    expect(loadSide().cols[0].map((x) => x.id)).toContain('radar');
    expect(normalize({ widths: [300, 300], cols: [[{ id: 'ladder', size: 1 }], []] })).toEqual(SIDE_DEFAULT);
    resetSide();
    expect(sideLayout()).toEqual(SIDE_DEFAULT);
    expect(JSON.parse(localStorage.getItem(SIDE_KEY)!)).toEqual(SIDE_DEFAULT);
  });
});

describe('MOC 浮卡拖拽 / 缩放', () => {
  it('限制在容器内且不小于最小尺寸', () => {
    expect(clampBox({ x: -50, y: 900, w: 100, h: 50 }, 800, 600)).toEqual({ x: 0, y: 490, w: 200, h: 110 });
    expect(clampBox({ x: 700, y: 10, w: 2000, h: 300 }, 800, 600)).toEqual({ x: 0, y: 10, w: 800, h: 300 });
  });
  it('持久化与恢复默认', () => {
    saveBox({ x: 10, y: 20, w: 260, h: 150 });
    expect(loadBox()).toEqual({ x: 10, y: 20, w: 260, h: 150 });
    saveBox(null);
    expect(localStorage.getItem(MOC_BOX_KEY)).toBeNull();
    localStorage.setItem(MOC_BOX_KEY, '{"x":"a"}');
    expect(loadBox()).toBeNull();
  });
});

// ---------------- 实测修复：数据源弹层 / MOC 位置不被重载重置 ----------------
import { createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { act } from 'react';
import { ProviderSwitch } from '../panel/ProviderSwitch';
import { MocCard } from '../panel/MocCard';

describe('实测修复', () => {
  it('源徽章：后端不可达也立刻打开弹层（挂到 body，不被顶栏裁切）并提示错误', async () => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    const orig = globalThis.fetch;
    globalThis.fetch = (() => Promise.reject(new Error('down'))) as typeof fetch;
    const host = document.createElement('div');
    host.className = 'tb-row';
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => { root.render(createElement(ProviderSwitch)); });
    const badge = host.querySelector('[data-testid="provider-badge"]') as HTMLButtonElement;
    expect(badge.textContent).toContain('Moomoo');
    await act(async () => { badge.click(); });
    const pop = document.querySelector('[data-testid="provider-pop"]')!;
    expect(pop).not.toBeNull();
    expect(host.contains(pop)).toBe(false);  // portal 到 body
    expect(pop.textContent).toContain('后端状态读取失败');
    const ibkr = [...pop.querySelectorAll('button')].find((b) => b.textContent?.startsWith('IBKR'))!;
    await act(async () => { ibkr.click(); });
    expect(document.querySelector('[data-testid="provider-pop"]')!.textContent).toContain('Client ID');
    await act(async () => { root.unmount(); });
    host.remove();
    globalThis.fetch = orig;
  });
  it('MOC：重载时（容器尚未布局 0×0）保持用户自定义位置，不回写；复位事件才恢复默认', async () => {
    saveBox({ x: 500, y: 300, w: 320, h: 180 });
    const host = document.createElement('div');  // jsdom 尺寸恒为 0
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => { root.render(createElement(MocCard, { moc: null, ticker: 'SPY' })); });
    const card = host.querySelector('[data-testid="moc-card"]') as HTMLElement;
    expect([card.style.left, card.style.top, card.style.width, card.style.height]).toEqual(['500px', '300px', '320px', '180px']);
    expect(loadBox()).toEqual({ x: 500, y: 300, w: 320, h: 180 });
    expect(host.querySelector('[data-testid="moc-grip"]')).not.toBeNull();
    await act(async () => { window.dispatchEvent(new Event('ignition-moc-reset')); });
    expect(loadBox()).toBeNull();
    expect(card.style.left).toBe('');
    await act(async () => { root.unmount(); });
    host.remove();
  });
});
