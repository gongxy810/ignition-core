import React, { useEffect, useState } from 'react';
import type { VelaWorkspace } from '@luxalgo/vela/workspace';
import type { TickerInfo } from '../chart/types';
import type { WsStatus } from '../services/ws';
import { IctAioSettingsModal } from '../indicators/ictAio/IctAioSettingsModal';
import { AIO_TYPE } from '../indicators/ictAio/plugin';
import { TF_BUTTONS, toggleIndicator, resetView, setPriceStyle, setTimeframe, showFullSession, useChartState } from './chartControl';
import { DASH, etNow, fmtPrice, fmtUsdM, gammaRegime, gexLookupFrom, impliedMove, levelItems, sessionPhase } from './format';
import { HiroBar } from './HiroBar';
import { TideControls } from './TideControls';
import { TIDE_TYPE } from '../indicators/marketTide';
import { LIQFLEX_TYPE, PULSE_TYPE } from '../indicators/microLayers';
import { MicroControls } from './MicroControls';
import { KEYLEVELS_TYPE } from '../indicators/keyLevels';
import { ProviderSwitch } from './ProviderSwitch';
import { StructureMenu } from './StructureMenu';
import { resetSide } from './sideLayout';
import { saveBox } from './floatBox';
import { VixTag } from './VixTag';
import { feedBadge } from './feedBadge';
import type { GlobalPanel, TickerPanel } from './panelStore';

/**
 * 顶部第 3 层：流向汇总与主图工具栏（双行，合计 ~50px）。标题 / 标的 Tab 在 Header.tsx（第 1、2 层）。
 * 上行：NET / CALL / PUT（HIRO 当日，规格 2.3）· γ 状态 · 时段 · Feed · 折线/K线 · 周期 · 复位视图 · 实时连接。
 * 下行：指标开关（EMA 9/13/24/48/200 … 流向柱）· 价位胶囊（CW PW FLIP MAG SUP RES IM，缺值「—」）。
 * 只放有真实数据或真实功能的项；没有数据源的项不造按钮、不画假值。
 */
interface Props {
  tickers: TickerInfo[];
  ticker: string;
  onTicker: (t: string) => void;
  ws: VelaWorkspace | null;
  wsStatus: WsStatus;
  panel: TickerPanel;
  global: GlobalPanel;
}

const WS_LABEL: Record<WsStatus, string> = { open: '实时', connecting: '连接中', closed: '断开' };

function useClock(): ReturnType<typeof etNow> {
  const [n, setN] = useState(() => etNow());
  useEffect(() => { const id = window.setInterval(() => setN(etNow()), 15_000); return () => window.clearInterval(id); }, []);
  return n;
}


const TopBarImpl: React.FC<Props> = ({ tickers, ticker, ws, wsStatus, panel, global }) => {
  const st = useChartState(ws);
  const [editAio,setEditAio] = useState<null | boolean>(null);
  const aioOn = st?.indicators.has(AIO_TYPE) ?? false;
  const tideOn = st?.indicators.has(TIDE_TYPE) ?? false;
  const pulseOn = st?.indicators.has(PULSE_TYPE) ?? false;
  const liqOn = st?.indicators.has(LIQFLEX_TYPE) ?? false;
  const klOn = st?.indicators.has(KEYLEVELS_TYPE) ?? false;
  const clock = useClock();
  const phase = sessionPhase(clock.minute, clock.weekend);
  const regime = gammaRegime(panel.levels);
  const info = tickers.find((t) => t.ticker === ticker);
  const feed = feedBadge(global.feed);
  const hiro = panel.flow?.status === 'ok' ? panel.flow.hiro : undefined;
  const tone = (v: unknown) => (typeof v !== 'number' ? 'dim' : v >= 0 ? 'up' : 'down');
  const items = levelItems(panel.levels, panel.em, gexLookupFrom(panel.exposures?.by_strike, panel.levels?.nodes));
  const im = impliedMove(panel.em);
  const nodes = panel.levels?.nodes?.length ?? 0;
  const capsKeys = ['CW', 'PW', 'FLIP', 'MAG', 'SUP', 'RES'] as const;

  return (
    <header className="topbar2" data-testid="topbar">
      {/* ---------- 第一行 ---------- */}
      <div className="tb-row">
        <span className="flow-sum mono" title="HIRO 当日累计（规格 2.3，Δ 加权美元）">
          NET <b className={tone(hiro?.total_usd)}>{fmtUsdM(hiro?.total_usd)}</b>
          {' '}CALL <b className={tone(hiro?.call_usd)}>{fmtUsdM(hiro?.call_usd)}</b>
          {' '}PUT <b className={tone(hiro?.put_usd)}>{fmtUsdM(hiro?.put_usd)}</b>
        </span>
        <VixTag />
        <span className={`badge tone-${phase.tone}`} data-testid="phase">ET {clock.hhmm} · {phase.label}</span>
        {regime && <span className={`badge ${regime === 'pos' ? 'tone-up' : 'tone-down'}`}>{regime === 'pos' ? '正γ' : '负γ'}</span>}
        <span className={`badge tone-${feed.tone}`} data-testid="feed-badge" title={feed.title}>
          <i className="dot" />{feed.label}
        </span>
        <ProviderSwitch />
        {info && !info.live && <span className="badge tone-mute">离线 · 仅历史</span>}

        <span className="sep" />
        <div className="seg" role="group" aria-label="线型">
          <button type="button" className={`chip ${st?.style === 'line' ? 'is-active' : ''}`} disabled={!ws}
            onClick={() => ws && setPriceStyle(ws, 'line')}>折线</button>
          <button type="button" className={`chip ${st && st.style !== 'line' ? 'is-active' : ''}`} disabled={!ws}
            onClick={() => ws && setPriceStyle(ws, 'candles')}>K线</button>
        </div>
        <div className="seg" role="group" aria-label="周期">
          {TF_BUTTONS.map((b) => (
            <button key={b.label} type="button" data-testid={`tf-${b.label}`} disabled={!ws}
              className={`chip mono ${b.tf && st?.tf === b.tf ? 'is-active' : ''}`}
              onClick={() => { if (!ws) return; if (b.preset) showFullSession(ws); else if (b.tf) setTimeframe(ws, b.tf); }}>
              {b.label}
            </button>
          ))}
        </div>
        <div className="spacer" />
        <button type="button" className="chip" disabled={!ws} onClick={() => ws && resetView(ws)}>复位视图</button>
        <button type="button" className="chip" data-testid="reset-layout" title="右侧面板宽度 / 高度 / 顺序 / 折叠与 MOC 卡片位置恢复默认"
          onClick={() => { resetSide(); saveBox(null); window.dispatchEvent(new Event('ignition-moc-reset')); }}>重置布局</button>
        <span className={`ws-status ws-${wsStatus}`} data-testid="ws-status"><i />{WS_LABEL[wsStatus]}</span>
      </div>

      {/* ---------- 第二行 ---------- */}
      <div className="tb-row">
        <HiroBar flow={panel.flow} />
        <TideControls ws={ws} on={tideOn} ticker={ticker} />
        <MicroControls ws={ws} pulseOn={pulseOn} liqOn={liqOn} ticker={ticker} />
        <div className="seg">
          <button type="button" className={`chip toggle ${klOn ? 'is-on' : ''}`} disabled={!ws} data-testid="keylevels-toggle" aria-pressed={klOn}
            title="Key Levels & Zones：PDH/PDL/PDC · PMH/PML · ORH/ORL · HOD/LOD 及 ATR Zone（设置：图例里该指标的 ⚙）"
            onClick={() => ws && toggleIndicator(ws, KEYLEVELS_TYPE)}>Key Levels</button>
        </div>
        <div className="seg aio-controls">
          <button type="button" className={`chip toggle ${aioOn?'is-on':''}`} disabled={!ws} data-testid="ict-aio-toggle" aria-pressed={aioOn} onClick={()=>ws&&toggleIndicator(ws,AIO_TYPE)}>ICT-AIO</button>
          <button type="button" className="chip" disabled={!ws} data-testid="ict-aio-settings" onClick={()=>{ if(ws){ setEditAio(aioOn);toggleIndicator(ws,AIO_TYPE,true); } }}>⚙ 设置</button>
        </div>
        {editAio!==null&&<IctAioSettingsModal ticker={ticker} close={ok=>{if(ws&&!ok&&!editAio)toggleIndicator(ws,AIO_TYPE,false);setEditAio(null);}}/>}
        <div className="spacer" />
        <div className="caps" data-testid="level-caps">
          {capsKeys.map((k) => {
            const it = items.find((i) => i.key === k)!;
            return (
              <span key={k} className={`cap ${it.value === null ? 'is-empty' : ''}`} style={{ ['--c' as string]: it.color }}
                title={it.hint + (it.fallback ? '（回退值）' : '')}>
                <b>{k}</b><span className="mono">{fmtPrice(it.value)}</span>
              </span>
            );
          })}
          <span className={`cap ${im === null ? 'is-empty' : ''}`} style={{ ['--c' as string]: '#94A3B8' }} title="当日 1σ 隐含波动（Expected Move）">
            <b>IM</b><span className="mono">{im === null ? DASH : `±${im.toFixed(2)}`}</span>
          </span>
          {ticker === 'SPX' && (
            <span className={`cap ${nodes ? '' : 'is-empty'}`} style={{ ['--c' as string]: '#C084FC' }} title="Dealer GEX 节点数">
              <b>NODE</b><span className="mono">{nodes || DASH}</span>
            </span>
          )}
          <StructureMenu data={panel.structure ?? null} />
        </div>
      </div>
    </header>
  );
};

/** memo：父组件（App）重渲染而本组件 props 未变时跳过。 */
export const TopBar = React.memo(TopBarImpl);
