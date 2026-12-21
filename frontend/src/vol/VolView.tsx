import React, { useEffect, useState } from 'react';
import { api } from '../services/api';
import { liveSocket } from '../services/ws';
import { fmtPrice } from '../panel/format';
import { withTimeout } from '../panel/workbench';
import { CLOSE_MIN, FULL, OPEN_MIN, hhmm, minuteAt, xOf } from '../flow/model';
import { RndPanel } from './RndPanel';
import { Workbench } from './Workbench';
import { PRESETS, loadPreset, savePreset, type Preset } from './wk';
import { Surface3D } from './Surface3D';
import { ConeChart, MicroPane, PANES, PL, SmileChart, useSize } from './charts';
import { TAIL_TEXT, mergeMicro, num, pct, type Axis, type ConeView, type ConstantTenor, type EventKink, type MicroPoint, type MicroView, type SurfaceView, type Tenor } from './model';

/**
 * 规格 3.1 / 3.2：单期限微笑、全局曲面、波动率锥（含事件剥离）、日内微观因子。
 * 快照取 /api/vol/*，实时走 WS volsurf:{T}（每 2–5 秒）与 volmicro:{T}（每秒）。
 */
const RETRY_MS = 3_000;
const POLL_MS = 30_000;

/** 取数：失败 / 未就绪 3 秒重试，正常 30 秒兜底轮询。切换游标立即清空，忽略旧请求。 */
function useFetch<T extends { status: string; pending_surface?: boolean }>(load: () => Promise<T>, key: string): [T | null, React.Dispatch<React.SetStateAction<T | null>>, string | null] {
  const [v, setV] = useState<T | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    let dead = false; let timer = 0;
    setV(null); setErr(null);
    const run = () => {
      withTimeout(load()).then((r) => {
        if (dead) return;
        setV(r); setErr(null);
        timer = window.setTimeout(run, r.status === 'ok' && !r.pending_surface ? POLL_MS : RETRY_MS);
      }, (e: unknown) => {
        if (dead) return;
        setErr(e instanceof Error && e.message === 'timeout' ? '请求超时（>3 s），自动重试中' : '接口错误，自动重试中');
        timer = window.setTimeout(run, RETRY_MS);
      });
    };
    run();
    return () => { dead = true; window.clearTimeout(timer); };
  }, [key]);
  return [v, setV, err];
}

const Chips = <T extends string | number>({ items, value, onPick }: { items: ReadonlyArray<readonly [T, string]>; value: T; onPick: (v: T) => void }) => (
  <div className="seg">{items.map(([k, l]) => <button key={String(k)} type="button" className={`chip sm ${value === k ? 'is-active' : ''}`} onClick={() => onPick(k)}>{l}</button>)}</div>
);
const KV: React.FC<{ l: string; title?: string; children: React.ReactNode }> = ({ l, title, children }) => <span title={title}><span className="dim">{l}</span> <b className="mono">{children}</b></span>;

const ConstantTenors = ({ seven, thirty }: { seven?: ConstantTenor | null; thirty?: ConstantTenor | null }) => (
  <div className="vl-tenors" aria-label="恒定期限" role="group">
    {([['7D', seven], ['30D', thirty]] as const).map(([label, tenor]) => (
      <div className="vl-kv" key={label}>
        <b>{label}</b><KV l="ATM">{pct(tenor?.atm_iv, 2)}</KV>
        <KV l="RR25">{pct(tenor?.rr25, 2, true)}</KV><KV l="BF25">{pct(tenor?.bf25, 2, true)}</KV>
        <small className="dim">nRR {num(tenor?.nrr, 3, true)} · nBF {num(tenor?.nbf, 3, true)}</small>
      </div>
    ))}
  </div>
);

const multiple = (v?: number | null) => v != null && Number.isFinite(v) ? `${num(v)}×` : '—';

const KinkList = ({ kinks }: { kinks: EventKink[] }) => (
  <ul className="vl-kinks" aria-label="事件拐点">
    {kinks.map(({ from, to, iv_jump, fwd_ratio, matched_event }) => (
      <li key={`${from}/${to}`}>
        <span className="badge tone-warn">{matched_event ? matched_event.name || '排期事件' : '未排期拐点'}</span>
        <span className="mono">{from} → {to}</span>
        <KV l="IV 跳升">{num(iv_jump * 100, 2, true)} vol pts</KV>
        <KV l="远期 IV / 中位 IV">{multiple(fwd_ratio)}</KV>
        {matched_event && <small className="dim" title={`公布 ${matched_event.day} · ${matched_event.timing}`}>生效 {matched_event.effective}</small>}
      </li>
    ))}
  </ul>
);

const FiveMinuteVrp = ({ vrp }: { vrp: NonNullable<ConeView['vrp']> }) => (
  <small className="vl-kv vl-vrp-5m">
    <KV l="5m VRP">{pct(vrp.vrp_intraday_5m, 2, true)}</KV>
    <KV l="RV / BPV / Jump">{[vrp.rv_5m, vrp.bpv_5m, vrp.jump_5m].map(v => pct(v, 2)).join(' / ')}</KV>
    <KV l="IV/RV">{multiple(vrp.iv_rv_ratio)}</KV>
  </small>
);

type Timing = 'BMO' | 'DMH' | 'AMC';
interface EvInput { day: string; timing: Timing; move: string }
const NO_EV: EvInput = { day: '', timing: 'AMC', move: '' };
const evKey = (t: string) => `ignition-vol-event-${t}`;
const readEv = (t: string): EvInput => { try { return { ...NO_EV, ...(JSON.parse(localStorage.getItem(evKey(t)) ?? '{}') as Partial<EvInput>) }; } catch { return NO_EV; } };

interface VolProps { ticker: string; replayDay?: string | null }
export const VolView: React.FC<VolProps> = (props) => <VolPage key={`${props.ticker}:${props.replayDay}`} {...props} />;

const VolPage: React.FC<VolProps> = ({ ticker, replayDay }) => {
  const [rnd, showRnd] = useState(false);
  const [preset, setPreset] = useState<Preset>(loadPreset);
  const pickPreset = (p: Preset) => { setPreset(p); savePreset(p); };
  const [cursor, setCursor] = useState(CLOSE_MIN);
  const [asof, setAsOf] = useState(CLOSE_MIN);
  useEffect(() => { const id = window.setTimeout(() => setAsOf(cursor), 160); return () => window.clearTimeout(id); }, [cursor]);
  const replay: Record<string,string> = replayDay ? { day: replayDay, at: hhmm(asof) } : {};
  const slot = JSON.stringify(replay);
  const [axis, setAxis] = useState<Axis>('K');
  const [norm, setNorm] = useState(false);
  const [invert, setInvert] = useState(true);
  const [exp, setExp] = useState<string | null>(null);
  const [season, setSeason] = useState<15 | 30 | 45>(15);
  const [tenor, setTenor] = useState<Tenor>('front');
  const [rich, setRich] = useState<'tilt' | 'rich'>('tilt');
  const [ev, setEvS] = useState<EvInput>(() => readEv(ticker));
  const setEv = (p: Partial<EvInput>) => {
    const n = { ...ev, ...p };
    setEvS(n);
    try { localStorage.setItem(evKey(ticker), JSON.stringify(n)); } catch { /* ignore */ }
  };
  const [cross, setCross] = useState<number | null>(null);
  const [box3, w3, h3] = useSize();
  const [boxM, wM, hM] = useSize();

  const [surf, setSurf, errS] = useFetch<SurfaceView>(() => api.volSurface(ticker, replay), slot);
  const move = Number(ev.move);
  const q: Record<string, string> = { ...replay };
  if (/^20\d{2}-\d{2}-\d{2}$/.test(ev.day)) {
    q.event = `${ev.day}:${ev.timing}`;
    if (move > 0 && move < 100) q.move = String(move);
  }
  const [cone, , errC] = useFetch<ConeView>(() => api.volCone(ticker, q), JSON.stringify(q));
  const [micro, setMicro, errM] = useFetch<MicroView>(() => replayDay ? api.volMicro(ticker, season, replay) : api.volMicro(ticker, season), slot + season);

  useEffect(() => {
    if (replayDay) return;
    const off = liveSocket.subscribe([`volsurf:${ticker}`, `volmicro:${ticker}`]);
    const offItem = liveSocket.onItem((it) => {
      if (it.ticker !== ticker) return;
      if (it.type === 'volsurf') setSurf({ ...(it as unknown as { surface: SurfaceView }).surface, live: true });
      if (it.type === 'volmicro') {
        const { day, point } = it as unknown as { day: string; point: MicroPoint };
        setMicro((m) => {
          if (!m) return m;
          if (m.day === day) return { ...mergeMicro(m, point), step: 'live' };
          return m.day === null || day > m.day ? { ...m, status: 'ok', day, step: 'live', points: [point] } : m;
        });
      }
    });
    return () => { off(); offItem(); };
  }, [ticker, replayDay, setSurf, setMicro]);

  const sl = surf?.status === 'ok' && (!replayDay || replayDay === surf.day) ? surf.slices ?? [] : [];
  const cur = sl.find((s) => s.expiry === exp) ?? sl[0] ?? null;
  const arb = surf?.arb?.by_expiry.find((a) => a.expiry === cur?.expiry);
  const why = (v: { status: string; detail?: string } | null, e: string | null, d: string) => (v?.status === 'ok' ? null : e ?? (v ? v.detail ?? d : '加载中…'));
  const mismatch = !!replayDay && surf?.status === 'ok' && surf.day !== replayDay;
  const msgS = mismatch ? '该帧与所选回放日不符，未显示' : why(surf, errS, '有效报价不足，无法校准曲面'); const msgC = why(cone, errC, '没有数据'); const msgM = replayDay && micro?.status === 'ok' && micro.day !== replayDay ? '该日尚无微观样本' : why(micro, errM, '没有样本');
  const vrp = cone?.vrp; const eb = cone?.event; const term = surf?.term;
  const seven = surf?.const_7d ?? term?.tenors['7d'];
  const thirty = surf?.const_30d ?? term?.tenors['30d'];
  const tenors = surf && ('const_7d' in surf || seven !== undefined) ? <ConstantTenors seven={seven} thirty={thirty} /> : null;
  const kinks = surf?.event_kinks?.length ? <KinkList kinks={surf.event_kinks} /> : null;
  const fwd = term?.forward_iv.find((x) => x.from === cur?.expiry);
  const ph = Math.max(48, Math.floor((hM - 18) / 4));
  const tail = (m: string | null | undefined) => TAIL_TEXT[m ?? ''] ?? '无';

  return (
    <div className="vl fl" data-testid="vol-view">
      <div className="ab-bar vl-status" data-testid="vol-status">
        <div className="seg wk-presets" data-testid="wk-presets" role="group" aria-label="布局预设">
          {PRESETS.map(([k, l, tip]) => <button key={k} type="button" title={tip} aria-pressed={preset === k} className={`chip sm ${preset === k ? 'is-active' : ''}`} onClick={() => pickPreset(k)}>{l}</button>)}
        </div>
        {preset === 'classic' && <Chips items={[[0, '波动率曲面'], [1, '概率分布']] as const} value={rnd ? 1 : 0} onPick={x => showRnd(x === 1)} />}
        {replayDay && preset === 'classic' && <label className="vl-time">回放 {replayDay} · {hhmm(cursor)} ET
          <input type="range" aria-label="回放时刻" min={OPEN_MIN} max={CLOSE_MIN} value={cursor} onChange={e => setCursor(Number(e.target.value))} /></label>}
        {surf?.pending_surface && <span className="tone-warn">尾帧预览 · 整日序列回填中</span>}
        {cur && <>
          <select className="vl-sel mono" aria-label="到期日" value={cur.expiry} onChange={(e) => setExp(e.target.value)}>
            {sl.map((s) => <option key={s.expiry} value={s.expiry}>{s.expiry}（{s.dte === 0 ? '0DTE' : `${s.dte} 天`}）</option>)}
          </select>
          <KV l="现价">{fmtPrice(surf?.spot)}</KV>
          {surf?.degraded_mode && <span className="tone-warn" title="没有足够同步双边盘口；模型远期按除息现货和利率估计，未反推借券率">回放降级 · {cur.degraded_mode ? (cur.method ?? []).map(k => k === 'trade' ? '成交反解 IV' : k === 'mid' ? '中间价反解 IV' : '历史 IV').join(' / ') : '部分期限缺盘口'}</span>}
          <KV l={cur.degraded_mode ? '模型远期' : '隐含远期'} title={cur.degraded_mode ? '除息现货按利率滚至到期，非平价观测' : '由近平值看涨 / 看跌平价加权反推'}>{fmtPrice(cur.F)}</KV>
          <KV l="借券率" title={cur.forward.shrunk ? '有效配对不足 3 组，已向历史均值收缩' : '年化隐含持有成本差额；未配置分红时含分红率。0DTE 期限极短，年化后数值会被放大'}>{pct(cur.forward.q_htb, 2)}</KV>
          <KV l="平价 R²" title={`${cur.forward.pairs} 组看涨 / 看跌配对`}>{num(cur.forward.r2, 5)}</KV>
          <KV l="拟合误差">{pct(cur.rmse_iv, 2)}</KV>
          {surf?.arb && <span className={`badge ${surf.arb.ok ? 'tone-up' : 'tone-down'}`} title={'无蝴蝶套利：概率密度处处非负\n无日历套利：总方差随期限不减'}>{surf.arb.ok ? '无套利网格通过' : '存在套利'}</span>}
          {arb?.iv_inverted && <span className="badge tone-warn" title="近端隐波高于远端：财报、FOMC 前的正常形态。只要总方差仍递增就不属于套利，曲面保留原样">期限倒挂</span>}
          {arb?.theta_repaired && <span className="badge tone-warn" title="市场报价的平值总方差低于前一到期日，拟合时已抬到无套利下界">总方差已修正</span>}
          {surf?.clock?.late && <span className="badge tone-warn" title="距收盘不足 60 分钟，0DTE 平值隐波基准不再随尾盘报价变动">0DTE 基准 {surf.atm_0dte?.value == null ? '不可用' : tail(surf.atm_0dte.mode)}</span>}
        </>}
        <span className="spacer" />
        {surf?.status === 'ok' && !surf.live && <span className="p-replay" title={surf.source}>回放 {surf.at?.slice(5, 16).replace('T', ' ')}</span>}
        {surf?.status === 'ok' && surf.live && <span className="dim mono">{surf.at?.slice(11, 19)}</span>}
        {!!surf?.notes?.length && <span className="dim ts-note" title={surf.notes.join('\n')}>口径说明</span>}
      </div>
      {preset !== 'classic' && (tenors || kinks || vrp) && <div className="vl-summary">
        {tenors}{kinks}{vrp && <FiveMinuteVrp vrp={vrp} />}
      </div>}
      {preset !== 'classic' && (
        <Workbench preset={preset} ticker={ticker} surf={surf} micro={micro?.status === 'ok' ? micro : null} slices={sl} cur={cur} tenor={tenor}
          replay={replay} cursor={cursor} setCursor={setCursor} live={!replayDay} day={replayDay ?? null} />)}
      {preset === 'classic' && rnd && <RndPanel ticker={ticker} expiry={cur?.expiry} replay={replay} />}
      <div className="vl-grid" style={preset !== 'classic' || rnd ? { display: 'none' } : undefined}>
        <section className="vl-card">
          <header><b>单期限微笑</b><Chips items={[['K', '行权价'], ['k', 'ln(K/F)'], ['delta', '固定 Δ']] as const} value={axis} onPick={setAxis} />
            <button type="button" className={`chip sm ${norm ? 'is-active' : ''}`} aria-pressed={norm} onClick={() => setNorm(!norm)} title="除以该期限平值隐波">ATM 归一化</button>
            <span className="spacer" />
            {cur && <span className="vl-kv"><KV l="ATM">{pct(cur.skew.atm_iv)}</KV><KV l="RR25" title="25Δ Call IV − 25Δ Put IV">{pct(cur.skew.rr25, 2, true)}</KV><KV l="BF25" title="25Δ 两翼均值 − ATM">{pct(cur.skew.bf25, 2, true)}</KV></span>}</header>
          {cur ? <SmileChart s={cur} axis={axis} norm={norm} /> : <div className="pnl-empty">{msgS}</div>}
        </section>
        <section className="vl-card">
          <header><b title="拖动旋转，双击复位">全局曲面</b><span className="spacer" />
            {term && <span className="vl-kv"><KV l="30 / 60 / 90 天 ATM">{(['30d', '60d', '90d'] as const).map((k) => pct(term.tenors[k]?.atm_iv)).join(' / ')}</KV>
              <KV l="60−30" title="Contango：60 天减 30 天平值隐波">{pct(term.contango_60_30, 2, true)}</KV>
              {fwd && <KV l="远期 IV" title={`${fwd.from} → ${fwd.to}`}>{pct(fwd.sigma_fwd)}</KV>}</span>}</header>
          <div className="vl-plot" ref={box3}>{msgS ? <div className="pnl-empty vl-empty">{msgS}</div> : <Surface3D slices={sl} w={w3} h={h3} selected={cur?.expiry ?? null} />}</div>
          {(tenors || kinks) && <footer>{tenors}{kinks}</footer>}
        </section>
        <section className="vl-card">
          <header><b>波动率锥</b>
            <span className="vl-ev">事件<input type="date" aria-label="事件公布日" value={ev.day} onChange={(e) => setEv({ day: e.target.value })} />
              <select aria-label="公布时段" value={ev.timing} onChange={(e) => setEv({ timing: e.target.value as Timing })}><option value="BMO">盘前</option><option value="DMH">盘中</option><option value="AMC">盘后</option></select>
              <input type="number" aria-label="历史平均跳空" placeholder="历史跳空 %" min="0" step="0.1" value={ev.move} onChange={(e) => setEv({ move: e.target.value })} title="可选。填写后按历史平均事件跳空反推 Base IV" /></span>
            <span className="spacer" />
            {cone?.status === 'ok' && (cone.days ?? 0) >= 343 && <span className="dim">日线 {cone.days} 日</span>}
            {cone?.status === 'ok' && (cone.days ?? 0) < 343 && <span className="tone-warn" title={`来源：${cone.daily_source === 'opend' ? 'OpenD 日 K' : '本地 1 分钟 K 线聚合'}。六个窗口都满一年约需 343 个交易日`}>日线 {cone.days} 日，历史样本不足</span>}</header>
          {msgC || !cone ? <div className="pnl-empty">{msgC}</div> : <ConeChart v={cone} />}
          {vrp && <footer className="vl-kv" data-testid="vrp">
            <KV l="隔夜 VRP" title="30 天 ATM IV − 20 日 YZ">{pct(vrp.overnight, 2, true)}</KV>
            {vrp.overnight_ex !== null && <KV l="剔除事件" title="20 日 YZ 剔除事件日">{pct(vrp.overnight_ex, 2, true)}</KV>}
            <KV l="日内 VRP" title={`0DTE ATM IV（${tail(vrp.atm_0dte.mode)}）− 日内 GK`}>{pct(vrp.intraday, 2, true)}</KV>
            {eb?.status === 'ok' ? <><KV l={`${eb.event?.name || '事件'} ${eb.event?.effective.slice(5)}`} title={`生效交易日 ${eb.event?.effective}\n基础波动率来源：${eb.base_from?.join('、')}`}>σ {pct(eb.sigma_event)}</KV>
              <KV l="预期跳空">±{num(eb.move_pct)}%</KV><KV l="Base IV">{pct(eb.sigma_base)}</KV></> : <span className="dim">事件：{eb?.detail ?? '—'}</span>}
            <FiveMinuteVrp vrp={vrp} />
          </footer>}
        </section>
        <section className="vl-card">
          <header><b>日内微观因子</b><span className="dim ts-note" title="原文未公开这些因子的确切公式，此处为工程近似">工程近似</span>
            <Chips items={[['front', '最近到期'], ['30d', '30 天']] as const} value={tenor} onPick={setTenor} />
            <button type="button" className={`chip sm ${invert ? 'is-active' : ''}`} aria-pressed={invert} onClick={() => setInvert(!invert)} title="开：Put 取负号画在 0 轴下方；关：与 Call 同向">Invert Puts</button>
            <span className="spacer" /><Chips items={[[15, '15 日'], [30, '30 日'], [45, '45 日']] as const} value={season} onPick={setSeason} />
            {micro?.status === 'ok' && replayDay && <span className="dim">{micro.points.length} 帧{micro.degraded_mode ? ' · 降级' : ''}</span>}
            {micro?.status === 'ok' && (micro.season_days ?? 0) < season && <span className="tone-warn" title="同一半小时段的历史均值与 ±1σ / ±2σ 区间；满选定天数前仅供参考">历史仅 {micro.season_days ?? 0} 日</span>}
            {micro?.day && micro.step !== 'live' && <span className="p-replay">回放 {micro.day.slice(5)}</span>}</header>
          <div className="vl-plot" ref={boxM} data-testid="micro" onPointerLeave={() => setCross(null)}
            onPointerMove={(e) => { const x = e.clientX - e.currentTarget.getBoundingClientRect().left - PL; setCross(x < 0 ? null : Math.max(OPEN_MIN, Math.min(CLOSE_MIN, minuteAt(x, FULL, wM - PL)))); }}>
            {msgM || !micro ? <div className="pnl-empty vl-empty">{msgM}</div> : <>
              {[PANES[rich], PANES.flex, PANES.shear, PANES.liq].map((d, i) => (
                <MicroPane key={d.id} def={d} v={micro} tenor={tenor} invert={invert} w={wM} h={ph} cross={cross}
                  tools={i === 0 ? <Chips items={[['tilt', 'Tilt'], ['rich', 'Richness']] as const} value={rich} onPick={setRich} /> : undefined} />))}
              <svg className="fl-axis" width={wM} height={18}>
                {Array.from({ length: 7 }, (_, i) => 570 + i * 60).map((m) => <text key={m} x={PL + Math.max(12, xOf(m, FULL, wM - PL))} y={12} textAnchor="middle">{hhmm(m)}</text>)}
                {cross !== null && <text className="cur" x={Math.min(wM - 14, PL + Math.max(12, xOf(cross, FULL, wM - PL)))} y={12} textAnchor="middle">{hhmm(cross)}</text>}
              </svg></>}
          </div>
        </section>
      </div>
    </div>
  );
};
