import { registerNativeIndicator, registerRendererLayer } from '@luxalgo/vela/plugin';
import type { NativeIndicator, NativeIndicatorContext, RendererLayerArgs } from '@luxalgo/vela/plugin';
import { tickerOf } from '../chart/marketStore';
import { isMinor, buildLiqTags, buildPulseTags, placeTags, tagIcon, tagLabel, tagTip, type MicroTag, type MicroResp, type PulseResp } from '../flow/microModel';
import { setMicroState, type MicroKey } from '../flow/microStatus';
import { BUILD_POLL_MS, beep, newBeeps, pulseCache, pulseStore } from '../flow/pulseStore';
import { api } from '../services/api';
import { workstation } from '../styles/tokens';
import { canvasLayer } from './ema';
import { chartVisible, onChartVisible } from '../chart/visibility';

/**
 * 主图 Flow Pulse / Liq-Flex 标记层（各自独立的原生指标 = 各自独立的顶栏开关；与 Market Tide / HIRO 互不依赖）。
 * 指标实例存在才轮询后端（/api/pulse、/api/microstructure，10 s），关闭即停：零额外开销。
 * 标记落到包含其时刻的那根 K 线（任意周期），重叠时垂直错开，悬停看说明；看多画在 K 线下方、看空 / 观察画在上方，样式同主图信号徽章。
 */
export const PULSE_TYPE = 'ignition_flowpulse';
export const LIQFLEX_TYPE = 'ignition_liqflex';
const POLL_MS = 10_000;
const MONO = '"JetBrains Mono", "Fira Code", ui-monospace, monospace';
const TONE = { up: workstation.color.upHi, down: workstation.color.downHi, neutral: workstation.color.amber } as const;

interface TagPayload { tags: MicroTag[]; iconOnly?: boolean }

const BH = 14, GAP = 6;
export interface TagBox { x: number; y: number; w: number; tag: MicroTag; label: string }

/** 每个标记的像素位置：x = 所在 K 线中心；与已放置的相撞就向外错开，上下至少留 6px；次级信号相撞时先缩成图标（悬停看全文）。 */
export function layoutTags(a: Pick<RendererLayerArgs, 'bars' | 'coords' | 'scale' | 'bounds'>, d: TagPayload, measure: (s: string) => number): TagBox[] {
  const { bars, coords } = a, out: TagBox[] = [];
  const ok = (i: number) => Number.isFinite(bars[i]?.high) && Number.isFinite(bars[i]?.low);
  for (const { bar, tag } of placeTags(d.tags, bars.map((b) => b.time))) {
    const x = coords.logicalToX(bar);
    if (x < -40 || x > coords.width + 40) continue;
    let p = bar;                                                  // 缺口占位没有价格：高度借最近一根有效 K 线
    while (p >= 0 && !ok(p)) p--;
    if (p < 0) { p = bar; while (p < bars.length && !ok(p)) p++; }
    if (!ok(p)) continue;
    const up = tag.tone === 'up';
    let label = d.iconOnly ? tagIcon(tag.text) : tagLabel(tag);
    let w = Math.ceil(measure(label)) + 8;
    const y0 = up ? coords.priceToY(bars[p].low, a.scale, a.bounds) + 8 : coords.priceToY(bars[p].high, a.scale, a.bounds) - 8 - BH;
    let y = y0;
    for (;;) {
      const hit = out.find((u) => Math.abs(u.x - x) < (u.w + w) / 2 + 2 && Math.abs(u.y - y) < BH + GAP - 0.01);
      if (!hit) break;
      if (isMinor(tag) && label !== tagIcon(tag.text)) { label = tagIcon(tag.text); w = Math.ceil(measure(label)) + 8; y = y0; continue; }
      y = up ? hit.y + BH + GAP : hit.y - BH - GAP;
    }
    out.push({ x, y, w, tag, label });
  }
  return out;
}

export function renderTags(g: CanvasRenderingContext2D, a: RendererLayerArgs, d: TagPayload | undefined): void {
  if (!d?.tags.length || !a.bars.length) return;
  g.save();
  g.font = `600 9.5px ${MONO}`; g.textBaseline = 'middle'; g.lineWidth = 1;
  const boxes = layoutTags(a, d, (s) => g.measureText(s).width);
  g.save();                                                       // 只画在价格区内，不盖到下方副图
  g.beginPath(); g.rect(0, a.bounds.top, a.coords.width, a.bounds.height); g.clip();
  for (const { x, y, w, tag, label } of boxes) {
    const c = TONE[tag.tone], left = Math.round(x - w / 2), top = Math.round(y);
    g.fillStyle = 'rgba(16,21,32,0.88)'; g.strokeStyle = `${c}B3`;
    g.beginPath(); g.roundRect(left + 0.5, top + 0.5, w, BH, 3); g.fill(); g.stroke();
    g.fillStyle = c; g.fillText(label, left + 4, top + BH / 2 + 0.5);
  }
  g.restore();
  const m = a.cursor, hot = m && boxes.find((b) => Math.abs(m.x - b.x) <= b.w / 2 && m.y >= b.y && m.y <= b.y + BH);
  if (hot) {
    const lines = tagTip(hot.tag);
    g.font = '11px "Microsoft YaHei", "PingFang SC", sans-serif';
    const w = Math.ceil(Math.max(...lines.map((s) => g.measureText(s).width))) + 16, h = lines.length * 16 + 10;
    const left = Math.round(Math.max(4, Math.min(hot.x - w / 2, a.coords.width - w - 4)));
    const above = hot.y - h - 4, top = Math.round(above >= a.bounds.top ? above : hot.y + BH + 4);
    g.fillStyle = 'rgba(16,21,32,0.97)'; g.strokeStyle = `${TONE[hot.tag.tone]}B3`;
    g.beginPath(); g.roundRect(left + 0.5, top + 0.5, w, h, 4); g.fill(); g.stroke();
    lines.forEach((s, i) => { g.fillStyle = i ? '#A1A1AA' : '#F4F4F5'; g.fillText(s, left + 8, top + 13 + i * 16); });
  }
  g.restore();
}

function createTagIndicator<R>(cfg: { key: MicroKey; title: string; fetch: (ticker: string) => Promise<R>; build: (r: R | null) => MicroTag[] }): NativeIndicator {
  let ctx: NativeIndicatorContext | null = null;
  let running = false; let timer = 0; let tk = ''; let data: R | null = null; let inflight = false; let dead = false;
  const cur = () => (ctx ? tickerOf(ctx.symbol) : '');
  const push = () => {
    if (!ctx || !running) return;
    const tags = cfg.build(data);
    ctx.pushData({ tags } satisfies TagPayload);
    ctx.emit({ title: `${cfg.title} ${data === null ? '· 加载中…' : tags.length ? tags.length : '· 0 信号'}`, series: [] });
    if (data !== null) setMicroState(cfg.key, { phase: 'ok', count: tags.length });
  };
  let stale = false;
  const load = () => {
    if (!ctx || !running || inflight) return;
    if (!chartVisible()) { stale = true; return; }   // 主图被切走：不轮询，切回补拉
    const cur = tickerOf(ctx.symbol);
    if (cur !== tk) { tk = cur; data = null; setMicroState(cfg.key, { phase: 'loading', count: 0 }); }
    inflight = true;
    void cfg.fetch(cur).then((r) => { inflight = false; if (!dead && cur === tk) { data = r; push(); } },
      () => { inflight = false; if (!dead) setMicroState(cfg.key, { phase: 'error', count: 0, note: '读取失败，10 秒后重试' }); });
  };
  let offVis: (() => void) | null = null;
  const open = () => { offVis ??= onChartVisible((v) => { if (v && stale) { stale = false; load(); } }); running = true; setMicroState(cfg.key, { phase: 'loading', count: 0 }); load(); push(); window.clearInterval(timer); timer = window.setInterval(load, POLL_MS); };
  const close = () => { running = false; setMicroState(cfg.key, { phase: 'idle', count: 0 }); window.clearInterval(timer); timer = 0; ctx?.pushData(undefined); };
  return {
    start(c) { ctx = c; dead = false; open(); },
    onBars: () => { if (cur() !== tk) load(); push(); },
    onViewport: () => {},
    setInputs: () => { if (cur() !== tk) load(); push(); },
    suspend: close,
    resume: open,
    stop() { dead = true; close(); offVis?.(); offVis = null; ctx = null; data = null; tk = ''; },
  };
}

function defineTagIndicator<R>(key: MicroKey, type: string, title: string, short: string, fetch: (t: string) => Promise<R>, build: (r: R | null) => MicroTag[]): void {
  registerRendererLayer({ id: type, placement: 'above-data', repaintOnCursor: true, create: canvasLayer((g, a) => renderTags(g, a, a.data as TagPayload | undefined)) });
  registerNativeIndicator({
    type, title, shortTitle: short, paneHint: 'price', overlay: true, inputsSchema: () => [], defaultInputs: () => ({}),
    create: () => createTagIndicator<R>({ key, title: short, fetch, build }),
  });
}

const ET_DAY = new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York' });
const MAX_DAYS = 3;
/** 可视区间内的历史交易日（近 → 远，最多 3 天）；latest = 后端当前交易日，由轮询负责，不在此列。 */
export function visibleDays(times: readonly number[], from: number, to: number, latest: string): string[] {
  const out: string[] = [];
  for (let i = times.length - 1; i >= 0 && out.length < MAX_DAYS; i--) {
    if (times[i] > to) continue;
    if (times[i] < from) break;
    const d = ET_DAY.format(times[i]);
    if (d < latest && d !== out[out.length - 1]) out.push(d);
  }
  return out;
}

const SETTLED = new Set(['ok', 'no_data', 'no_session']);
/** Flow Pulse：最新交易日每 10 秒轮询（补算中每 1.8 秒）；滚动到历史日时按需取该日整日回放（取到后缓存，不再请求）。
 *  切周期时图表会 stop 旧实例、新建一个：响应存在 pulseCache（按标的），新实例立即用它按新周期重画。 */
export function createPulseIndicator(): NativeIndicator {
  let ctx: NativeIndicatorContext | null = null;
  let running = false, timer = 0, vpTimer = 0, dayTimer = 0, tk = '', inflight = false, failed = false;
  let box = pulseCache('');
  let range: { from: number; to: number } | null = null;
  let offPrefs = () => {};
  const asking = new Set<string>();
  const cur = () => (ctx ? tickerOf(ctx.symbol) : '');
  const push = () => {
    if (!ctx || !running) return;
    const { text, extra, fold, strong } = pulseStore.get().prefs, { live, days } = box;
    const tags = [...[...days.values()].filter((r) => r.day !== live?.day), ...(live ? [live] : [])].flatMap((r) => buildPulseTags(r, extra, { foldMs: fold * 60_000, strong }));
    const waiting = !live || live.status === 'building';
    ctx.pushData({ tags, iconOnly: !text } satisfies TagPayload);
    ctx.emit({ title: `Pulse ${waiting ? '· 加载中…' : tags.length || '· 0 信号'}`, series: [] });
    const bad = failed ? '读取失败，正在重试' : live?.status === 'error' ? `计算失败：${live.error ?? '未知原因'}` : '';
    if (bad) setMicroState('pulse', { phase: 'error', count: 0, note: bad });
    else setMicroState('pulse', { phase: waiting ? 'loading' : 'ok', count: tags.length });
  };
  /** 历史日还在补算 → 很快再问；失败 → 随 10 秒轮询重试。 */
  const again = (r: PulseResp | null) => {
    if (!running || r?.status !== 'building') return;
    window.clearTimeout(dayTimer); dayTimer = window.setTimeout(loadDays, BUILD_POLL_MS);
  };
  const loadDays = () => {
    if (!ctx || !running || !range || !box.live?.day) return;            // 旧后端不带 day：不做历史回放
    const own = tk, { days } = box;
    for (const d of visibleDays(ctx.bars().map((b) => b.time), range.from, range.to, box.live.day)) {
      if (asking.has(d) || SETTLED.has(days.get(d)?.status ?? '')) continue;
      asking.add(d);
      void api.pulse(own, d).then((r) => { days.set(d, r); if (own !== tk) return; asking.delete(d); push(); again(r); },
        () => { if (own === tk) { asking.delete(d); again(null); } });
    }
  };
  const next = (ms: number) => { window.clearTimeout(timer); timer = window.setTimeout(load, ms); };
  const load = () => {
    if (!ctx || !running) return;
    if (cur() !== tk) {
      tk = cur(); box = pulseCache(tk); inflight = false; failed = false; asking.clear(); pulseStore.setLive(box.live);
      const left = box.at + POLL_MS - Date.now();
      if (box.live?.status === 'ok' && left > 0) { push(); loadDays(); next(left); return; }       // 刚取过：直接用，到点再轮询
    }
    if (inflight) return;
    inflight = true;
    const own = tk, into = box;
    void api.pulse(own).then((r) => {
      const prev = into.live;
      into.live = r; into.at = Date.now();
      if (own !== tk) return;
      inflight = false; failed = false;
      if (!running) return;
      if (pulseStore.get().prefs.sound) beep(newBeeps(prev, r, Date.now()));
      pulseStore.setLive(r); push(); loadDays();
      next(r.status === 'building' ? BUILD_POLL_MS : POLL_MS);
    }, () => { if (own === tk) { inflight = false; failed = true; push(); if (running) next(POLL_MS); } });
  };
  const open = () => {
    running = true; pulseStore.setLive(box.live); load(); push();
    let shown = pulseStore.get().prefs;
    offPrefs(); offPrefs = pulseStore.subscribe(() => { const p = pulseStore.get().prefs; if (p !== shown) { shown = p; push(); } });
  };
  const close = () => {
    running = false; inflight = false; offPrefs();
    for (const id of [timer, vpTimer, dayTimer]) window.clearTimeout(id);
    setMicroState('pulse', { phase: 'idle', count: 0 }); pulseStore.setLive(null); ctx?.pushData(undefined);
  };
  return {
    start(c) { ctx = c; open(); },
    onBars: () => { if (cur() !== tk) load(); push(); },
    onViewport: (r) => { range = r; window.clearTimeout(vpTimer); vpTimer = window.setTimeout(loadDays, 400); },
    setInputs: () => push(),
    suspend: close,
    resume: open,
    stop() { close(); ctx = null; tk = ''; box = pulseCache(''); range = null; asking.clear(); },
  };
}

let registered = false;
export function registerMicroIndicators(): void {
  if (registered) return;
  registered = true;
  registerRendererLayer({ id: PULSE_TYPE, placement: 'above-data', repaintOnCursor: true, create: canvasLayer((g, a) => renderTags(g, a, a.data as TagPayload | undefined)) });
  registerNativeIndicator({
    type: PULSE_TYPE, title: 'Flow Pulse（Ignition）', shortTitle: 'Pulse', paneHint: 'price', overlay: true, reactsToViewport: true,
    inputsSchema: () => [], defaultInputs: () => ({}), create: createPulseIndicator,
  });
  defineTagIndicator<MicroResp>('liq', LIQFLEX_TYPE, 'Liq/Flex（Ignition）', 'Liq/Flex', (t) => api.microstructure(t), buildLiqTags);
}
