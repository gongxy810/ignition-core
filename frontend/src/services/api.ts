import type { TapeResp } from '../tape/model';
import type { UoaResp } from '../uoa/model';
import type { ConeView, MicroView, SurfaceView, RndView } from '../vol/model';
import type { FlowPanelResp } from '../flow/model';
import type { KlinesResponse, TickerInfo } from '../chart/types';
import type { EmResp, ExposuresResp, FeedHealthResp, FeedResp, FlowResp, LadderResp, LevelsResp, MocResp, ModelExposuresResp, QuoteItem, SignalsResp, StructureResp, SurfaceResp } from '../panel/types';
import type { AmbushResp } from '../scanner/types';
import type { PmResp } from '../scanner/premarket/types';
import type { PressureResp } from '../heatmap/model';
import type { MicroResp, PulseResp } from '../flow/microModel';
import type { HgreeksResp } from '../vol/hgModel';

/**
 * 轻量 REST 客户端：只读本机后端（vite dev 代理 /api → 127.0.0.1:8765；生产同源）。
 * 失败抛 ApiError；调用方负责降级显示（置灰 / 「—」），不让页面白屏。
 */
export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

const BASE = (import.meta.env.VITE_API_BASE as string | undefined) ?? '';

async function getJson<T>(path: string, params?: Record<string, string>, signal?: AbortSignal): Promise<T> {
  const qs = params ? `?${new URLSearchParams(params)}` : '';
  const r = await fetch(`${BASE}${path}${qs}`, { signal, headers: { Accept: 'application/json' } });
  if (!r.ok) throw new ApiError(r.status, `${path} → HTTP ${r.status}`);
  return (await r.json()) as T;
}

export const api = {
  tickers: (signal?: AbortSignal) => getJson<{ tickers: TickerInfo[] }>('/api/tickers', undefined, signal).then((r) => r.tickers),
  klineDays: (ticker: string, signal?: AbortSignal) =>
    getJson<{ ticker: string; days: string[] }>('/api/klines/days', { ticker }, signal).then((r) => r.days),
  klines: (ticker: string, day?: string, signal?: AbortSignal) =>
    getJson<KlinesResponse>('/api/klines', day ? { ticker, day } : { ticker }, signal),
  levels: (ticker: string) => getJson<LevelsResp>('/api/levels', { ticker }),
  exposures: (ticker: string) => getJson<ExposuresResp>('/api/exposures', { ticker }),
  modelExposures: (ticker: string, q: Record<string, string>) => getJson<ModelExposuresResp>('/api/exposures', { ticker, ...q }),
  structure: (ticker: string) => getJson<StructureResp>('/api/structure-levels', { ticker }),
  pressureMap: (ticker: string, q: Record<string, string>, signal?: AbortSignal) => getJson<PressureResp>('/api/pressure-map', { ticker, ...q }, signal),
  em: (ticker: string) => getJson<EmResp>('/api/em', { ticker }),
  signals: (ticker: string) => getJson<SignalsResp>('/api/signals', { ticker }),
  flow: (ticker: string, q: Record<string, string> = {}) => getJson<FlowResp>('/api/flow', { ticker, ...q }),
  feedHealth: () => getJson<FeedHealthResp>('/api/feed-health'),
  moc: () => getJson<MocResp>('/api/moc'),
  ladder: (ticker: string, mode: string) => getJson<LadderResp>('/api/strike-ladder', { symbol: ticker, mode }),
  feed: (ticker: string, limit = 100) => getJson<FeedResp>('/api/feed', { symbol: ticker, limit: String(limit) }),
  tape: (ticker: string, q: Record<string, string> = {}) => getJson<TapeResp>('/api/orderflow/tape', { ticker, ...q }),
  surface: (ticker: string) => getJson<SurfaceResp>('/api/surface', { ticker }),
  quotes: () => getJson<{ quotes: QuoteItem[] }>('/api/quotes').then((r) => r.quotes),
  flowPanel: (ticker: string, q: Record<string, string> = {}) => getJson<FlowPanelResp>('/api/flow/panel', { ticker, ...q }),
  volSurface: (ticker: string, q: Record<string, string> = {}) => getJson<SurfaceView>('/api/vol/surface', { ticker, ...q }),
  rnd: (ticker: string, q: Record<string, string>) => getJson<RndView>('/api/vol/rnd', { ticker, ...q }),
  volCone: (ticker: string, q: Record<string, string> = {}) => getJson<ConeView>('/api/vol/cone', { ticker, ...q }),
  volMicro: (ticker: string, season: number, q: Record<string, string> = {}) => getJson<MicroView>('/api/vol/micro', { ticker, season: String(season), ...q }),
  pulse: (ticker: string, day?: string) => getJson<PulseResp>('/api/pulse', day ? { ticker, day } : { ticker }),
  microstructure: (ticker: string) => getJson<MicroResp>('/api/microstructure', { ticker }),
  hgreeks: (ticker: string, q: Record<string, string> = {}) => getJson<HgreeksResp>('/api/hgreeks', { ticker, ...q }),
  uoa: (q: Record<string, string> = {}) => getJson<UoaResp>('/api/scanner/uoa', q),
  ambush: () => getJson<AmbushResp>('/api/scanner/ambush'),
  premarket: () => getJson<PmResp>('/api/premarket/latest'),
  premarketTv: async (symbol = 'ALL') => {
    const r = await fetch(`${BASE}/api/premarket/tv-config?${new URLSearchParams({ symbol })}`);
    if (!r.ok) throw new ApiError(r.status, `tv-config → HTTP ${r.status}`);
    return r.text();
  },
  premarketReportUrl: (download = false) => `${BASE}/api/premarket/report${download ? '?download=1' : ''}`,
  premarketRun: async () => {
    const r = await fetch(`${BASE}/api/premarket/run`, { method: 'POST' });
    if (!r.ok) throw new ApiError(r.status, `premarket/run → HTTP ${r.status}`);
    return (await r.json()) as { ok?: boolean; error?: string };
  },
};
