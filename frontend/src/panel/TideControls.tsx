import React, { useState } from 'react';
import type { VelaWorkspace } from '@luxalgo/vela/workspace';
import { TIDE_TYPE, setTideOpts, tideOpts } from '../indicators/marketTide';
import { defaultMinUsd, type TideMode, type TideOpts } from '../indicators/marketTideSpread';
import { toggleIndicator } from './chartControl';

/**
 * 主图顶栏 Market Tide 开关 + 折叠设置。开关 = 主图是否挂载 Market Tide 指标（挂载才拉 /api/flow/panel，关闭即零开销；
 * 是否开启由 Vela 工作区随图表一起记忆，默认关）。设置存 localStorage（ignition-tide-v1），改动即时重绘。
 */
export const TideControls: React.FC<{ ws: VelaWorkspace | null; on: boolean; ticker: string }> = ({ ws, on, ticker }) => {
  const [o, setO] = useState<TideOpts>(() => ({ ...tideOpts }));
  const set = (p: Partial<TideOpts>) => setO(setTideOpts(p));
  const auto = defaultMinUsd(ticker) / 1e6;
  return (
    <div className="seg tide-controls">
      <button type="button" className={`chip toggle ${on ? 'is-on' : ''}`} disabled={!ws} data-testid="tide-toggle" aria-pressed={on}
        title="Market Tide：NCP 绿 / NPP 红叠加到主图，并标记红绿线极端张口" onClick={() => ws && toggleIndicator(ws, TIDE_TYPE)}>Market Tide</button>
      <details className="tide-pop" data-testid="tide-settings">
        <summary className="chip" title="Market Tide 设置">⚙ Tide</summary>
        <div className="tide-panel">
          <label><span>门槛模式</span>
            <select value={o.mode} onChange={(e) => set({ mode: e.target.value as TideMode })} aria-label="门槛模式">
              <option value="pctSigma">分位 ∧ 均值+σ</option><option value="pct">仅分位</option><option value="z">仅 Z-score</option>
            </select></label>
          <label><span>分位门槛 P</span>
            <input type="number" min={50} max={99.9} step={1} value={o.pct} aria-label="分位门槛" onChange={(e) => set({ pct: e.target.valueAsNumber })} /></label>
          <label><span>σ 倍数</span>
            <input type="number" min={0} max={6} step={0.1} value={o.sigma} aria-label="σ 倍数" onChange={(e) => set({ sigma: e.target.valueAsNumber })} /></label>
          <label><span>最小张口 $M</span>
            <input type="number" min={0} step={1} placeholder={`自动 ${auto}`} value={o.minM ?? ''} aria-label="最小张口金额"
              onChange={(e) => set({ minM: e.target.value === '' ? null : e.target.valueAsNumber })} /></label>
          <label className="row"><input type="checkbox" checked={o.oppositeOnly} onChange={(e) => set({ oppositeOnly: e.target.checked })} />
            <span>仅标记异号剪刀差（NCP·NPP&lt;0）</span></label>
          <label className="row"><input type="checkbox" checked={o.bands} onChange={(e) => set({ bands: e.target.checked })} />
            <span>显示极值区间背景竖带</span></label>
          <button type="button" className="chip" onClick={() => set({ mode: 'pctSigma', pct: 85, sigma: 1.2, minM: null, oppositeOnly: false, bands: true })}>恢复默认</button>
        </div>
      </details>
    </div>
  );
};
