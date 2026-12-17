import React from 'react';
import type { VelaWorkspace } from '@luxalgo/vela/workspace';
import { microSuffix, useMicroState } from '../flow/microStatus';
import { LIQFLEX_TYPE, PULSE_TYPE } from '../indicators/microLayers';
import { toggleIndicator } from './chartControl';
import { PulsePanel } from './PulsePanel';

/**
 * 主图顶栏 Flow Pulse / Liq-Flex 开关。每个开关 = 主图是否挂载对应原生指标（挂载才轮询后端，关闭零开销；
 * 开关状态随 Vela 工作区一起记忆；Flow Pulse 默认开、Liq/Flex 默认关）；两者与 Market Tide、HIRO 线互相独立。
 */
export const MicroControls: React.FC<{ ws: VelaWorkspace | null; pulseOn: boolean; liqOn: boolean; ticker: string }> = ({ ws, pulseOn, liqOn, ticker }) => {
  const st = useMicroState();
  const ps = microSuffix(pulseOn, st.pulse); const ls = microSuffix(liqOn, st.liq);
  return (
  <div className="seg micro-controls">
    <button type="button" className={`chip toggle ${pulseOn ? 'is-on' : ''}`} disabled={!ws} data-testid="pulse-toggle" aria-pressed={pulseOn}
      title="Flow Pulse：⚡点火 / ↺反转 / ★↻反转 / ⚠（15 分钟同向折叠）；C▲▲ C▼OTM / ◇Call平仓空 / ▲P潮拐头 可在右侧芯片里关闭"
      onClick={() => ws && toggleIndicator(ws, PULSE_TYPE)}>Flow Pulse{ps.text && <span className="mono dim" data-testid="pulse-state" title={ps.title}> {ps.text}</span>}</button>
    {pulseOn && <PulsePanel key={ticker} ws={ws} ticker={ticker} />}
    <button type="button" className={`chip toggle ${liqOn ? 'is-on' : ''}`} disabled={!ws} data-testid="liqflex-toggle" aria-pressed={liqOn}
      title="Liq/Flex：◆Call贵 / ★Put空竭 / C▼Calls竭 / ◇Put真空（缺 L1 挂单量不画多头支撑）"
      onClick={() => ws && toggleIndicator(ws, LIQFLEX_TYPE)}>Liq/Flex{ls.text && <span className="mono dim" data-testid="liqflex-state" title={ls.title}> {ls.text}</span>}</button>
  </div>
  );
};
