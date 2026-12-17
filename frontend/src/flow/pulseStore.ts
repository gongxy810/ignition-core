import { useSyncExternalStore } from 'react';
import type { PulseMarker, PulseResp } from './microModel';

/** Flow Pulse 的共享状态：指标实例写入最新响应，顶栏芯片 / 历史列表读取；另存显示与提示音偏好（仅本浏览器）。
 *  extra = 主图与列表是否含翼部 / 净流拐点（默认关）；fold = 同向折叠窗口（分钟，默认 30）；strong = 仅显示高置信度（默认关）。 */
export interface PulsePrefs { text: boolean; sound: boolean; extra: boolean; fold: 15 | 30; strong: boolean }
interface PulseState { live: PulseResp | null; prefs: PulsePrefs }
const KEY = 'ignition-pulse-v1';
/** 2026-12-17：默认收紧到最干净——翼部 / 拐点遥测关、仅高置信度关、折叠 30m；已保存过偏好的用户一次性迁移，之后尊重手动修改。 */
const MIGRATE_KEY = `${KEY}:clean-defaults-v2`;
/** 后端补算期间的轮询间隔。 */
export const BUILD_POLL_MS = 1800;

export function loadPrefs(): PulsePrefs {
  try {
    const r = JSON.parse(localStorage.getItem(KEY) ?? '{}') as Partial<PulsePrefs>;
    if (localStorage.getItem(MIGRATE_KEY) === null) {
      if (Object.keys(r).length) { r.extra = false; r.strong = false; r.fold = 30; localStorage.setItem(KEY, JSON.stringify(r)); }
      localStorage.setItem(MIGRATE_KEY, '1');
    }
    return { text: r.text !== false, sound: r.sound === true, extra: r.extra === true, fold: r.fold === 15 ? 15 : 30, strong: r.strong === true };      // 提示音默认静音
  } catch { return { text: true, sound: false, extra: false, fold: 30, strong: false }; }
}
let state: PulseState = { live: null, prefs: loadPrefs() };

/** 已取到的响应按标的留在内存：图表切周期会销毁并重建指标实例，新实例直接接着用，不清空、不重新补算。 */
export interface PulseCache { live: PulseResp | null; at: number; days: Map<string, PulseResp> }
const caches = new Map<string, PulseCache>();
const MAX_TICKERS = 4;
export function pulseCache(ticker: string): PulseCache {
  const c = caches.get(ticker) ?? { live: null, at: 0, days: new Map<string, PulseResp>() };
  caches.delete(ticker); caches.set(ticker, c);
  if (caches.size > MAX_TICKERS) caches.delete(caches.keys().next().value!);
  return c;
}
const subs = new Set<() => void>();
const emit = () => subs.forEach((f) => f());

export const pulseStore = {
  get: () => state,
  subscribe(f: () => void) { subs.add(f); return () => { subs.delete(f); }; },
  setLive(live: PulseResp | null) { if (live !== state.live) { state = { ...state, live }; emit(); } },
  setPrefs(p: Partial<PulsePrefs>) {
    state = { ...state, prefs: { ...state.prefs, ...p } };
    try { localStorage.setItem(KEY, JSON.stringify(state.prefs)); } catch { /* 本次会话仍可用 */ }
    emit();
  },
};
export const usePulse = () => useSyncExternalStore(pulseStore.subscribe, pulseStore.get);

// ---------------- 分级提示音 ----------------
/** ★ 微结构共振 = 2 声；STANDARD = 1 声；⚠ 冲突 = 静音。 */
export const beepsFor = (m: Pick<PulseMarker, 'tier'>): number => (m.tier === 'CAUTION_CONFLICT' ? 0 : m.tier === 'REV_MICRO_CONFIRMED' ? 2 : 1);

const FRESH_MS = 3 * 60_000;
const id = (m: PulseMarker) => `${m.ts_ms}|${m.state}|${m.direction}`;
/** 本次响应里「新出现且刚发生」的最高级别声数。首次载入、切换标的 / 交易日、回放日都不响。 */
export function newBeeps(prev: PulseResp | null, next: PulseResp, nowMs: number): number {
  if (!prev || next.replay || prev.ticker !== next.ticker || prev.day !== next.day || prev.status !== 'ok' || next.status !== 'ok') return 0;
  const seen = new Set((prev.markers ?? []).map(id));
  return Math.max(0, ...(next.markers ?? []).filter((m) => nowMs - m.ts_ms < FRESH_MS && !seen.has(id(m))).map(beepsFor));
}

let audio: AudioContext | null = null;
export function beep(n: number): void {
  if (n <= 0 || typeof AudioContext === 'undefined') return;
  try {
    audio ??= new AudioContext();
    void audio.resume();
    for (let i = 0; i < n; i++) {
      const t = audio.currentTime + i * 0.2, o = audio.createOscillator(), g = audio.createGain();
      o.frequency.value = i ? 1175 : 880;
      g.gain.setValueAtTime(0.0001, t); g.gain.exponentialRampToValueAtTime(0.12, t + 0.01); g.gain.exponentialRampToValueAtTime(0.0001, t + 0.16);
      o.connect(g).connect(audio.destination); o.start(t); o.stop(t + 0.18);
    }
  } catch { /* 浏览器禁止自动播放时静默 */ }
}
