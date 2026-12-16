import React, { useEffect, useRef, useState } from 'react';
import { api } from '../services/api';
import type { FlowResp, LevelsResp, ExposuresResp, SignalsResp, SurfaceResp, TriggerRow } from './types';
import { METRIC_OPTS, MODEL_OPTS, HIST, applyView, asExposures, emptyText, hintText, histDots, loadView, toggleHist, saveView, viewQuery, type ExpoView } from './exposureView';
import { DASH, fmtPrice, gammaRegime, noSignalText, signalBadge } from './format';
import { etClock, fmtPct, fmtUsdK, gexRows, ladderView, latestFirst, skewView, useLiveKick, usePollState, pollMsg, withTimeout } from './workbench';

/**
 * 右侧面板（14_2 / 12_2）：
 * 列 1：STRIKE LADDER（/api/strike-ladder）+ IV SKEW（/api/surface）。
 * 列 2：GEX BY STRIKE（/api/exposures + /api/levels）+ 信号脉冲 · 雷达（/api/signals + /api/flow）。
 */

const ReplayTag: React.FC<{ r?: { day: string | null } | null }> = ({ r }) =>
  r?.day ? <span className="p-replay" title="休市回放上一交易日">回放 {r.day.slice(5)}</span> : null;

// ------------------------------------------------------------------ STRIKE LADDER
const MODES = [{ k: 'realtime', l: 'REALTIME' }, { k: 'day', l: 'DAY' }, { k: 'oi', l: 'OI' }] as const;

export const StrikeLadder: React.FC<{ ticker: string }> = ({ ticker }) => {
  const [mode, setMode] = useState<'realtime' | 'day' | 'oi'>('realtime');
  const kick = useLiveKick(mode === 'oi' ? null : `flow:${ticker}`, 3000);
  const q = usePollState(() => api.ladder(ticker, mode), [ticker, mode], mode === 'oi' ? 60_000 : 10_000, kick);
  const r = q.v;
  const v = ladderView(r);
  const t = r?.totals;
  return (
    <section className="pnl ladder" data-testid="strike-ladder">
      <header className="pnl-h">
        <b>STRIKE LADDER</b><ReplayTag r={r?.replay} />
        <span className="spacer" />
        <div className="seg">
          {MODES.map((m) => <button key={m.k} type="button" className={`chip mono sm ${mode === m.k ? 'is-active' : ''}`} onClick={() => setMode(m.k)}>{m.l}</button>)}
        </div>
      </header>
      {r?.status === 'ok' && t ? (
        mode === 'oi' ? (
          <div className="pnl-sum mono"><span className="up">CALL OI {Math.round(t.call_oi ?? 0).toLocaleString('en-US')}</span>
            <span className="down">PUT OI {Math.round(t.put_oi ?? 0).toLocaleString('en-US')}</span></div>
        ) : (
          <div className="pnl-sum mono" title={`${r.window ?? ''} · ${r.basis ?? ''}`}>
            <span className="up">CALL PREM {fmtUsdK(t.call_prem)} · CALL VOL {Math.round(t.call_vol ?? 0).toLocaleString('en-US')}</span>
            <span className="down">PUT PREM {fmtUsdK(t.put_prem)} · PUT VOL {Math.round(t.put_vol ?? 0).toLocaleString('en-US')}</span>
          </div>
        )
      ) : null}
      <div className="pnl-body">
        {r === null ? <div className="pnl-empty">{pollMsg(q.state, q.err)}</div>
          : r.status !== 'ok' ? <div className="pnl-empty">{r.detail ?? '无数据源'}</div>
            : v.rows.map((x, i) => (
              <React.Fragment key={x.strike}>
                {i === v.splitAt && <div className="spot-line mono"><span>▲ {fmtPrice(r.spot)}</span></div>}
                <div className={`lad-row ${x.atm ? 'is-atm' : ''}`}>
                  <div className="lad-c"><i style={{ width: `${x.cw * 100}%` }} /><span className="mono">{x.cl}</span><em className="mono">{x.cr}</em></div>
                  <div className="lad-k mono">{x.strike}{x.big > 0 && <sup title="大单笔数（≥$50K）">{x.big}</sup>}</div>
                  <div className="lad-p"><i style={{ width: `${x.pw * 100}%` }} /><span className="mono">{x.pl}</span><em className="mono">{x.pr}</em></div>
                </div>
              </React.Fragment>
            ))}
      </div>
    </section>
  );
};

// ------------------------------------------------------------------ IV SKEW
/** SPX 没有本地期权链（OpenD 不提供、禁止经夜航社轮询）→ 改展示 SPY 曲面，标题旁标「参考 SPY」。 */
export async function surfaceWithRef(ticker: string, get: typeof api.surface = api.surface): Promise<SurfaceResp> {
  // 当前标的没有期权链曲面（OpenD 断开 / SPX 链缺失 / 超时）→ 立即回退 SPY 最新或收盘回放曲面，标「参考 SPY」
  let r: SurfaceResp | null = null;
  try { r = await withTimeout(get(ticker)); } catch { r = null; }
  const has = (x: SurfaceResp | null) => !!x && (x.status === 'ok' || !!x.otm?.rows?.length);
  if (ticker !== 'SPY' && !has(r)) {
    try {
      const ref = await withTimeout(get('SPY'));
      if (has(ref)) return { ...ref, refTicker: 'SPY' };
    } catch { /* 回退也失败：展示本标的状态 */ }
  }
  if (r === null) throw new Error('surface 请求失败');
  return r;
}

export const IvSkew: React.FC<{ ticker: string }> = ({ ticker }) => {
  const sq = usePollState(() => surfaceWithRef(ticker), [ticker], 30_000);
  const s = sq.v;
  const v = skewView(s);
  const otm = s?.otm?.status === 'ok' ? s.otm : null;
  const pct = (x: number | null, signed = false) => (x === null ? DASH : fmtPct(x * 100, 2, signed));
  return (
    <section className="pnl skew" data-testid="iv-skew">
      <header className="pnl-h"><b>IV SKEW</b>{s?.refTicker && <span className="ref-badge" title="本标的无期权链数据源，展示参考标的曲面">参考 {s.refTicker}</span>}<ReplayTag r={s?.replay} /><span className="spacer" />
        {v?.expiry && <span className="dim mono">{v.expiry}</span>}</header>
      {s === null ? <div className="pnl-empty">{pollMsg(sq.state, sq.err)}</div> : !v ? (
        <div className="pnl-empty">{s.status === 'no_source' ? '无期权链数据源' : s.detail ?? '等待 Moomoo 链快照'}</div>
      ) : (
        <>
          <div className="skew-card">
            <div><div className="dim">ATM IV</div><div className="skew-big mono">{pct(v.atm)}</div></div>
            <div className="skew-kv mono">
              <span>25Δ RR</span><b className={v.rr25 !== null && v.rr25 < 0 ? 'down' : 'up'}>{pct(v.rr25, true)}</b>
              <span>BFLY</span><b>{pct(v.bf25, true)}</b>
              <span title="docs/specs 未定义 COVERAGE 口径">COVERAGE</span><b className="dim">{DASH}</b>
            </div>
          </div>
          <div className="otm-h"><span>OTM 合约</span><span>IV</span><span>较 ATM</span></div>
          <div className="pnl-body">
            {otm?.rows.length ? otm.rows.map((r) => (
              <div key={`${r.right}${r.strike}`} className={`otm-row ${r.right === 'C' ? 'is-c' : 'is-p'}`} title={`ATM 口径：${otm.atm_basis ?? ''}`}>
                <span className="mono"><i>{r.right}</i> {r.strike} <em>{r.dist >= 0 ? '+' : ''}{r.dist.toFixed(0)}pt</em></span>
                <span className="mono">{(r.iv * 100).toFixed(1)}%</span>
                <span className={`mono ${r.vs_atm >= 0 ? 'up' : 'down'}`}>{r.vs_atm >= 0 ? '+' : ''}{(r.vs_atm * 100).toFixed(1)}pt</span>
              </div>
            )) : <div className="pnl-empty">无 OTM 合约</div>}
          </div>
        </>
      )}
    </section>
  );
};

// ------------------------------------------------------------------ GEX BY STRIKE
/** 现价上下各 15 档（可滚动）。 */
const GEX_ROWS = 30;

export const GexByStrike: React.FC<{ ticker: string; levels: LevelsResp | null; exposures: ExposuresResp | null }> = ({ ticker, levels: dfLevels, exposures: dfExposures }) => {
  const [view, setViewS] = useState<ExpoView>(loadView);
  const setView = (p: Partial<ExpoView>) => setViewS((v) => { const n = applyView(v, p); saveView(n); return n; });
  const onHist = (h: typeof HIST[number]) => setViewS((v) => { const n = toggleHist(v, h); saveView(n); return n; });
  const own = view.model !== 'default';
  const mq = usePollState(() => (own ? api.modelExposures(ticker, viewQuery(view)) : Promise.resolve(null)),
    [ticker, view.model, view.metric, view.zeroDte], own ? 5_000 : 3_600_000);
  const m = own ? mq.v : null;
  const met = METRIC_OPTS.find((x) => x.k === view.metric) ?? METRIC_OPTS[0];
  const fmt = (v: unknown, signed = false) => (own && met.g === '股数' ? fmtUsdK(v, signed).replace('$', '') : fmtUsdK(v, signed));
  // 自选口径：同一张表换数据源；默认口径完全走原有数据
  const exposures = own ? asExposures(m) : dfExposures;
  const levels: LevelsResp | null = own ? { ticker, status: m?.status ?? 'pending', spot: m?.spot ?? null, totals: m?.totals ?? undefined } : dfLevels;
  const spot = typeof levels?.spot === 'number' ? levels.spot : null;
  const g = gexRows(exposures, levels, spot, GEX_ROWS);
  const max = Math.max(0, ...g.rows.map((r) => Math.abs(r.net ?? 0)));
  const body = useRef<HTMLDivElement>(null);
  const spotEl = useRef<HTMLDivElement>(null);
  const centered = useRef('');
  const asOf = own ? null : (exposures as { as_of?: string; session_date?: string } | null);
  useEffect(() => { // 首次 / 换标的：把现价线滚到中间，之后尊重用户滚动
    const key = `${levels?.ticker ?? ''}:${own}:${view.zeroDte}:${g.rows.length > 0}`;
    if (!g.rows.length || centered.current === key || !body.current || !spotEl.current) return;
    centered.current = key;
    body.current.scrollTop = spotEl.current.offsetTop - body.current.offsetTop - body.current.clientHeight / 2;
  });
  const regime = gammaRegime(levels);
  const net = levels?.totals?.[own ? met.k : 'gex_usd_1pct'];
  const title = own ? met.name : 'GEX';
  const hint = hintText(view, m, mq.state, mq.err);
  const pos = g.rows.reduce((a, r) => a + (r.call ?? 0), 0), neg = g.rows.reduce((a, r) => a - (r.put ?? 0), 0);
  const dots = (k: number, side: 'c' | 'p') => (own ? histDots(m, k, max, view.hist) : []).filter((d) => d.side === side)
    .map((d) => <b key={d.h} className={`expo-dot h${d.h}`} style={{ [side === 'c' ? 'right' : 'left']: `calc(${d.w * 100}% - ${d.w * 5}px)` }} title={`${d.h} 前 ${fmt(d.v, true)}`} />);
  return (
    <section className="pnl gex" data-testid="gex-by-strike">
      <header className="pnl-h"><b>{title} BY STRIKE</b><ReplayTag r={own ? m?.replay : exposures?.replay ?? levels?.replay} /></header>
      <div className="expo-ctl" data-testid="expo-ctl">
        <select value={view.model} title={MODEL_OPTS.find((o) => o.k === view.model)?.t} aria-label="持仓口径"
          onChange={(e) => setView({ model: e.target.value as ExpoView['model'] })}>
          {MODEL_OPTS.map((o) => <option key={o.k} value={o.k}>{o.l}</option>)}
        </select>
        <select value={own ? view.metric : 'gex_usd_1pct'} title={own ? '敞口指标' : '默认口径只有 GEX；选其他指标会切到「静态 OI」'} aria-label="敞口指标"
          onChange={(e) => setView({ metric: e.target.value })}>
          {(['美元', '股数'] as const).map((grp) => (
            <optgroup key={grp} label={grp}>{METRIC_OPTS.filter((o) => o.g === grp).map((o) => <option key={o.k} value={o.k}>{o.l}</option>)}</optgroup>))}
        </select>
        <button className={`chip ${own && view.zeroDte ? 'is-active' : ''}`} aria-pressed={own && view.zeroDte} title="只看当日到期（现价 ±5%）" onClick={() => setView({ zeroDte: !view.zeroDte })}>0DTE</button>
        <span className="spacer" />
        {HIST.map((h) => {
          const at = m?.history?.[h]?.as_of;
          return <button key={h} className={`chip expo-h h${h} ${own && view.hist.includes(h) ? 'is-active' : ''}`} aria-pressed={own && view.hist.includes(h)}
            title={!own ? `对比 ${h} 前（会切到「静态 OI」）` : at ? `${h} 前快照 ${at.slice(11, 16)} ET` : `${h} 前没有快照`}
            onClick={() => onHist(h)}>{h.slice(0, 2)}</button>;
        })}
      </div>
      {hint && <div className="expo-hint" role="status" data-testid="expo-hint">{hint}</div>}
      <div className="gex-regime">
        <div className="dim">DEALER GAMMA REGIME</div>
        <div className={`gex-big ${regime === 'pos' ? 'up' : regime === 'neg' ? 'down' : 'dim'}`}>{regime === 'pos' ? 'POSITIVE' : regime === 'neg' ? 'NEGATIVE' : DASH}</div>
        <div className="mono dim">NET {title} {fmt(net, true)} · +/− {g.rows.length && neg > 0 ? (pos / neg).toFixed(2) : DASH}</div>
      </div>
      <div className="gex-h" title={own ? '每个行权价的净值：正值画左（绿）、负值画右（红）；圆点为 10 / 30 / 60 分钟前' : '夜航社 GEX 只给每个行权价的净值（无 Call/Put 拆分字段）：正值画左（绿）、负值画右（红）'}><span>+{title}（净正）</span><span>STRIKE</span><span>−{title}（净负）</span></div>
      <div className="pnl-body gex-body" ref={body} title={`${g.basis}${m?.as_of ? ` · 截至 ${m.as_of.slice(5, 16).replace('T', ' ')} ET` : ''}${asOf?.as_of ? ` · 截至 ${asOf.as_of.slice(0, 16).replace('T', ' ')} UTC` : ''}`}>
        {!g.rows.length ? <div className="pnl-empty">{own ? (m ? emptyText(m) : mq.state === 'error' ? '请求失败，自动重试中' : '加载中…') : levels?.status === 'no_source' ? '无数据源' : '等待点位数据'}</div>
          : g.rows.map((r, i) => (
            <React.Fragment key={r.strike}>
              {i === g.splitAt && <div className="spot-line mono" ref={spotEl}><span>▲ {fmtPrice(spot)}</span></div>}
              <div className="lad-row gex-row">
                <div className="lad-c"><i style={{ width: `${r.cw * 100}%` }} />{dots(r.strike, 'c')}<span className="mono">{r.call !== null ? fmt(r.call) : ''}</span></div>
                <div className="lad-k mono">{r.strike}</div>
                <div className="lad-p"><i style={{ width: `${r.pw * 100}%` }} />{dots(r.strike, 'p')}<span className="mono">{r.put !== null ? fmt(r.put) : ''}</span></div>
              </div>
            </React.Fragment>
          ))}
      </div>
    </section>
  );
};

// ------------------------------------------------------------------ 信号脉冲 · 雷达
const DET_NAME: Array<[string, string]> = [['5.1', '5.1 γ挤压'], ['5.2', '5.2 HIRO背离'], ['5.3', '5.3 Charm钉住'], ['5.4_whale', '5.4 鲸鱼扫单'], ['5.4', '5.4 Vanna压降']];
export const DET_STATUS: Record<string, string> = { ok: '运行', insufficient_sample: '样本不足', unavailable: '无数据', quarantine: '开盘隔离', pending: '等待', suspended: '挂起（开收盘前10分/事件日）' };
/** 检测器名不露内部 ID：按规格编号映射中文名。 */
export const detName = (k: string) => DET_NAME.find(([p]) => k.startsWith(p))?.[1] ?? '信号';
const DIR_MARK: Record<string, string> = { up: '▲', down: '▼' };
const fmtKey = (r: TriggerRow) => {
  const v = r.key_value;
  if (typeof v !== 'number' || !Number.isFinite(v)) return '';
  return `${r.key_label ?? ''} ${Math.abs(v) >= 1e4 ? fmtUsdK(v, true) : v.toFixed(2)}`.trim();
};
/** 后端 triggered_history 为主；旧后端 / 终态缺省时退回 events，保证当日触发时间线不为空。 */
export function triggerTimeline(signals: SignalsResp | null | undefined, max = 60): TriggerRow[] {
  const hist = signals?.triggered_history;
  if (hist?.length) return [...hist].sort((a, b) => b.ts - a.ts).slice(0, max);
  return latestFirst(signals?.events, max).map((e) => ({
    ts: e.ts, signal: e.signal, detector: e.detector, module: e.detector?.split('_')[0],
    direction: e.payload?.direction ?? null, price: (e.payload?.entry_ref ?? e.payload?.wall ?? null) as number | null, payload: e.payload }));
}
export const SignalRadar: React.FC<{ signals: SignalsResp | null; flow: FlowResp | null }> = ({ signals, flow }) => {
  const series = flow?.series ?? [];
  const last = series[series.length - 1], prev = series[series.length - 2];
  const pulse = last && prev && typeof last.hiro_usd === 'number' && typeof prev.hiro_usd === 'number' ? last.hiro_usd - prev.hiro_usd : null;
  const w15 = flow?.hiro?.windows_usd?.['15m'] ?? null;
  const dets = Object.entries(signals?.detectors ?? {});
  const tl = triggerTimeline(signals);
  return (
    <section className="pnl radar" data-testid="signal-radar">
      <header className="pnl-h"><b>信号脉冲 · 雷达</b><ReplayTag r={signals?.replay ?? flow?.replay} />
        {!signals?.replay && signals?.terminal?.day && (
          <span className="p-replay" title="休市 / 盘前：最近交易日收盘时的完整信号与最后记录；新交易日数据到达自动覆盖">终态 {signals.terminal.day.slice(5)}</span>)}</header>
      <div className="radar-pulse">
        <div className={`radar-big mono ${pulse === null ? 'dim' : pulse >= 0 ? 'up' : 'down'}`} title="HIRO 最近 1 分钟增量（规格 2.3）">
          60s {pulse === null ? DASH : fmtUsdK(pulse, true)}</div>
        <div className="mono dim">HIRO 15m {fmtUsdK(w15, true)} · 当日 {fmtUsdK(flow?.hiro?.total_usd, true)}</div>
        <div className="radar-dets">
          {dets.map(([k, d]) => {
            const degraded = d.status === 'ok' && !!d.degraded?.length;
            const prov = d.status === 'ok' && !!d.baseline?.provisional;
            const label = (degraded ? '降级运行' : DET_STATUS[d.status ?? ''] ?? DASH) + (prov ? ' · 临时基线' : '');
            return (
              <span key={k} className={`badge ${d.held ? 'tone-hit' : d.status === 'ok' ? 'tone-live' : 'tone-mute'}`}
                title={[d.detail, degraded ? `缺：${d.degraded!.join('、')}` : '', d.held ? `触发保持中 ${d.held.age_s ?? 0}s / ${d.held.hold_s ?? 0}s` : '', prov ? `临时基线：样本 ${d.baseline?.samples ?? '?'} / ${d.baseline?.need ?? 20} 天，满 20 天自动切换规格口径` : ''].filter(Boolean).join(' · ')}>
                {detName(k)} · {d.held ? `${DIR_MARK[d.held.direction ?? ''] ?? '●'}触发保持` : label}</span>);
          })}
        </div>
      </div>
      <div className="pnl-body" data-testid="trigger-timeline">
        <div className="radar-tl-h mono dim">今日触发时间线 · {tl.length} 条</div>
        {!tl.length ? <div className="pnl-empty">{noSignalText(signals)}</div> : tl.map((e, i) => {
          const b = signalBadge(e.signal, e.payload);
          return (
            <div key={`${e.ts}-${e.signal}-${i}`} className="radar-row radar-tl" title={b.title}>
              <span className="mono dim">{e.time_et ?? etClock(e.ts)}{(e.hits ?? 1) > 1 ? ` ×${e.hits}` : ''}</span>
              <span className="mono dim">{e.ticker ?? signals?.ticker ?? ''}{e.module ? ` ${e.module}` : ''}</span>
              <span className={`sig tone-${b.tone}`}>{DIR_MARK[e.direction ?? ''] ?? ''}{b.text.replace(/^[▲▼◆]/, '')}</span>
              <span className="mono dim">{fmtKey(e)}{typeof e.price === 'number' ? ` @${fmtPrice(e.price)}` : ''}
                <i className={`tl-live ${e.active ? 'on' : ''}`} title={e.active ? '仍在命中' : `已回落 ${e.age_s ?? 0}s 前最后命中`}>{e.active ? '● 活跃' : '○ 已回落'}</i>
                {(e.payload as { replay_preview?: unknown } | undefined)?.replay_preview === true &&
                  <i className="tl-prov" title="离线回放写入的预览信号，不是实盘触发；盘前用 --clean-preview 清除">[回放测试]</i>}
                {(e.payload as { provisional_baseline?: unknown } | undefined)?.provisional_baseline != null &&
                  <i className="tl-prov" title="临时基线（历史样本 < 20 天）：满 20 天自动切换为正式规格口径">临时基线</i>}</span>
            </div>
          );
        })}
      </div>
    </section>
  );
};
