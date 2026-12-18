import React, { useState } from 'react';
import { AmbushGrid } from './AmbushGrid';
import { PremarketGrid } from './premarket/PremarketGrid';

/** 埋伏页：「盘前计划」（premarket_gex，09:12 扫描）与「盘中 dealer-gex」（原埋伏标尺）两套并存，可切换，选择记在本地。 */
type Mode = 'premarket' | 'intraday';
const KEY = 'ign.ambush.mode';

export const AmbushPage: React.FC<{ onSymbol: (s: string) => void; focus?: string | null; onFocusDone?: () => void }> = ({ onSymbol, focus, onFocusDone }) => {
  const [mode, setModeS] = useState<Mode>(() => { try { return (localStorage.getItem(KEY) as Mode) || 'premarket'; } catch { return 'premarket'; } });
  const setMode = (m: Mode) => { setModeS(m); try { localStorage.setItem(KEY, m); } catch { /* ignore */ } };
  const cur: Mode = focus ? 'premarket' : mode;
  const lead = (
    <div className="seg" data-testid="ambush-mode">
      <button type="button" className={`chip sm ${cur === 'premarket' ? 'is-active' : ''}`} onClick={() => setMode('premarket')}>盘前计划</button>
      <button type="button" className={`chip sm ${cur === 'intraday' ? 'is-active' : ''}`} onClick={() => setMode('intraday')}>盘中 dealer-gex</button>
    </div>
  );
  return cur === 'premarket'
    ? <PremarketGrid lead={lead} focus={focus} onFocusDone={() => { setMode('premarket'); onFocusDone?.(); }} onChart={onSymbol} />
    : <AmbushGrid lead={lead} onSymbol={onSymbol} />;
};
