import { registerNativeIndicator, stableSeriesId } from '@luxalgo/vela/plugin';
import type { InputValue, NativeIndicator, NativeIndicatorContext } from '@luxalgo/vela/plugin';
import type { OHLCV } from '@luxalgo/vela';
import { hasVolume } from '../chart/ignitionProvider';
import { volumeColor } from '../styles/tokens';

/**
 * 成交量（替代 Vela 内置 'volume'，修复旧版实盘显示「0.00」）。
 *
 * 旧问题根因：Vela 0.11.1 的内置量能层在多处把缺失值写成 `bar.volume ?? 0`，而内置量能只在**首次加载**按
 * symbol facts 决定是否添加——从 SPY 切到 SPX（或保存的布局里已有它）后，它照样画在 SPX 上，所有缺失量都显示 0.00。
 *
 * 这里：
 * - 量 = 后端给的数字才画；null / 缺失 / 缺口占位 → `value: null`（Vela 的空白点：不画柱，读数「—」）。
 * - 无成交量标的（/api/tickers has_volume=false，即 SPX）：不出任何序列，图例标题写「无成交量」；
 *   VelaChart 同时在切到这类标的时把本指标整个移除、切回时再加回（isSupported 也据 symbol facts 判定）。
 * - 柱色：收 ≥ 开为涨色，否则跌色（tokens.volumeColor）；可选 N 期均量线（只用有数值的 K 线）。
 */

export const VOLUME_TYPE = 'ignition_volume';
const MA_DEFAULT = 20;

export interface VolumePoint { time: number; value: number | null; color?: string }

/** 纯函数：Vela K 线 → 量柱点。hasVol=false 时返回空（不画任何东西）。 */
export function volumePoints(bars: ReadonlyArray<OHLCV>, hasVol: boolean): VolumePoint[] {
  if (!hasVol) return [];
  return bars.map((b) => {
    const v = b.volume;
    if (typeof v !== 'number' || !Number.isFinite(v) || !Number.isFinite(b.close)) return { time: b.time, value: null };
    return { time: b.time, value: v, color: b.close >= b.open ? volumeColor.up : volumeColor.down };
  });
}

/** 简单均量：窗口内只计有数值的 K 线；窗口里一根都没有时为 null。 */
export function volumeMa(points: ReadonlyArray<VolumePoint>, length: number): Array<{ time: number; value: number | null }> {
  const n = Math.max(1, Math.round(length));
  const out: Array<{ time: number; value: number | null }> = [];
  for (let i = 0; i < points.length; i++) {
    let s = 0, k = 0;
    for (let j = Math.max(0, i - n + 1); j <= i; j++) { const v = points[j].value; if (v !== null) { s += v; k++; } }
    out.push({ time: points[i].time, value: points[i].value === null || k === 0 ? null : s / k });
  }
  return out;
}

/** 图例 / 状态栏用：null → 「—」，绝不显示 0.00。 */
export function formatVolume(v: number | null | undefined): string {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '—';
  const a = Math.abs(v);
  if (a >= 1e9) return `${(v / 1e9).toFixed(2)}B`;
  if (a >= 1e6) return `${(v / 1e6).toFixed(2)}M`;
  if (a >= 1e3) return `${(v / 1e3).toFixed(1)}K`;
  return String(Math.round(v));
}

function volumeIndicator(): NativeIndicator {
  let ctx: NativeIndicatorContext | null = null;
  let showMa = true;
  let maLen = MA_DEFAULT;
  let running = false;
  const read = (inp: Record<string, InputValue>) => {
    showMa = inp.showMa !== false;
    maLen = Number(inp.maLength ?? MA_DEFAULT) || MA_DEFAULT;
  };
  const compute = () => {
    if (!ctx || !running) return;
    const hv = hasVolume(ctx.symbol);
    if (!hv) { ctx.emit({ title: 'Volume · 无成交量', series: [] }); return; }
    const pts = volumePoints(ctx.bars(), true);
    const series: Parameters<NativeIndicatorContext['emit']>[0]['series'] = [{
      id: stableSeriesId({ instanceId: VOLUME_TYPE, kind: 'histogram', title: 'Volume', ordinal: 0 }),
      title: 'Volume', paneId: '', kind: 'histogram', points: pts,
      style: { color: volumeColor.up, width: 1, lineStyle: 'solid', base: 0 },
    }];
    if (showMa) {
      series.push({
        id: stableSeriesId({ instanceId: VOLUME_TYPE, kind: 'line', title: 'Volume MA', ordinal: 1 }),
        title: `MA ${maLen}`, paneId: '', kind: 'line', points: volumeMa(pts, maLen),
        style: { color: '#8B95A7', width: 1, lineStyle: 'solid' },
      });
    }
    ctx.emit({ title: 'Volume', series });
  };
  return {
    start(c, inp) { ctx = c; read(inp); running = true; compute(); },
    onBars: () => compute(),
    onViewport: () => {},
    setInputs(inp) { read(inp); compute(); },
    suspend() { running = false; },
    resume() { running = true; compute(); },
    stop() { running = false; ctx = null; },
  };
}

let registered = false;
/** 建图之前调用一次。 */
export function registerVolumeIndicator(): void {
  if (registered) return;
  registered = true;
  registerNativeIndicator({
    type: VOLUME_TYPE,
    title: '成交量 Volume（Ignition）',
    shortTitle: 'Volume',
    paneHint: 'new',
    overlay: false,
    inputsSchema: () => [
      { key: 'showMa', title: '均量线', type: 'bool', defval: true },
      { key: 'maLength', title: '均量周期', type: 'int', defval: MA_DEFAULT, min: 1, max: 500 },
    ],
    defaultInputs: () => ({ showMa: true, maLength: MA_DEFAULT }),
    create: volumeIndicator,
    isSupported: async (symbol, data) => (await data.symbolInfo(symbol))?.volume !== false,
  });
}
