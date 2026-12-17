import React, { useEffect, useRef, useState } from 'react';
import type { VelaWorkspace } from '@luxalgo/vela/workspace';
import { buildingText, pulseChip, pulseHistory, type PulseResp } from '../flow/microModel';
import { BUILD_POLL_MS, beep, pulseStore, usePulse } from '../flow/pulseStore';
import { api } from '../services/api';
import { focusTime } from './chartControl';

const failText = (r: PulseResp) => `计算失败：${r.error ?? '未知原因'}`;

/** Flow Pulse 状态芯片（点开 = 四门说明 + 文字 / 提示音开关 + 当日或历史日的脉冲列表，点一行主图跳到该时刻）。 */
export const PulsePanel: React.FC<{ ws: VelaWorkspace | null; ticker: string }> = ({ ws, ticker }) => {
  const { live, prefs } = usePulse();
  const [at, setAt] = useState<{ left: number; top: number } | null>(null);
  const [days, setDays] = useState<string[]>([]);
  const [day, setDay] = useState('');                       // '' = 最新交易日（跟随轮询）
  const [hist, setHist] = useState<PulseResp | null>(null);
  const [err, setErr] = useState('');
  const btn = useRef<HTMLButtonElement>(null);
  const box = useRef<HTMLDivElement>(null);
  const open = at !== null;
  const now = live?.ticker === ticker ? live : null;
  const chip = pulseChip(now);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    void api.klineDays(ticker).then((d) => { if (alive) setDays([...d].sort().reverse().slice(0, 10)); }, () => {});
    const away = (e: Event) => { const n = e.target as Node; if (!box.current?.contains(n) && !btn.current?.contains(n)) setAt(null); };
    const esc = (e: KeyboardEvent) => { if (e.key === 'Escape') setAt(null); };
    document.addEventListener('pointerdown', away, true); document.addEventListener('keydown', esc);
    return () => { alive = false; document.removeEventListener('pointerdown', away, true); document.removeEventListener('keydown', esc); };
  }, [open, ticker]);

  useEffect(() => {
    setHist(null); setErr('');
    if (!open || !day) return;
    let alive = true, timer = 0;
    const go = () => void api.pulse(ticker, day).then((r) => {
      if (!alive) return;
      setHist(r); setErr(r.status === 'error' ? failText(r) : '');
      if (r.status === 'building') timer = window.setTimeout(go, BUILD_POLL_MS);
      else if (r.status === 'error') timer = window.setTimeout(go, 15_000);
    }, () => { if (alive) { setErr('读取失败，正在重试'); timer = window.setTimeout(go, 5000); } });
    go();
    return () => { alive = false; window.clearTimeout(timer); };
  }, [open, day, ticker]);

  const shown = day ? hist : now;
  const rows = pulseHistory(shown, prefs.extra, prefs.strong);
  const problem = day ? err : now?.status === 'error' ? failText(now) : '';
  const empty = problem ? problem : !shown || shown.status === 'building' ? `${buildingText(shown)}…`
    : shown.status === 'no_data' ? '该日没有落库的逐笔期权流' : shown.status === 'no_session' ? '非交易日' : prefs.strong ? '该日没有高置信度信号' : '该日没有点火 / 反转';
  const toggle = () => {
    if (open) { setAt(null); return; }
    const r = btn.current!.getBoundingClientRect();
    setAt({ left: Math.max(8, Math.min(r.left, window.innerWidth - 324)), top: r.bottom + 4 });
  };
  return (
    <>
      <button ref={btn} type="button" className={`chip pulse-chip is-${chip?.tone ?? 'neutral'}`} data-testid="pulse-chip" aria-expanded={open}
        title={chip?.title || '正在读取'} onClick={toggle}>
        <b>{chip?.state ?? '…'}{chip?.icon}</b>
        {chip?.gates && <span className="mono">{chip.score} <span className="dim">{chip.gates.join('/')}</span></span>}
        {chip?.gap && <span className="dim">{chip.gap}</span>}
        <span className="dim">▾</span>
      </button>
      {at && (
        <div ref={box} className="pulse-panel" style={at} data-testid="pulse-panel">
          {chip?.title && <div className="pp-now">{chip.title}</div>}
          <div className="pp-opts">
            <label><input type="checkbox" checked={prefs.text} onChange={(e) => pulseStore.setPrefs({ text: e.target.checked })} />主图文字</label>
            <label title="★ 共振 2 声 · 普通 1 声 · ⚠ 冲突静音"><input type="checkbox" checked={prefs.sound}
              onChange={(e) => { pulseStore.setPrefs({ sound: e.target.checked }); if (e.target.checked) beep(1); }} />提示音</label>
            <label><input type="checkbox" checked={prefs.extra} onChange={(e) => pulseStore.setPrefs({ extra: e.target.checked })} />含翼部与净流拐点</label>
            <label title="★ 共振，或点火 ≥ 70 分 / 反转 ≥ 55 分；不含 ⚠ 冲突、翼部与净流拐点"><input type="checkbox" checked={prefs.strong}
              onChange={(e) => pulseStore.setPrefs({ strong: e.target.checked })} />仅高置信度</label>
            <label title="同向信号与上一次相隔不足该时长就并成一个，主图只画最新一次">折叠窗口
              <select aria-label="折叠窗口" value={prefs.fold} onChange={(e) => pulseStore.setPrefs({ fold: e.target.value === '30' ? 30 : 15 })}>
                <option value={15}>15m</option><option value={30}>30m</option>
              </select></label>
            <select aria-label="交易日" value={day} onChange={(e) => setDay(e.target.value)}>
              <option value="">最新{now?.day ? ` ${now.day.slice(5)}` : ''}</option>
              {days.filter((d) => d !== now?.day).map((d) => <option key={d} value={d}>{d.slice(5)}</option>)}
            </select>
          </div>
          <div className="pulse-list" data-testid="pulse-list">
            {rows.length ? rows.map((r) => (
              <button key={`${r.timeMs}|${r.text}`} type="button" title={`${r.title}\n点击定位到 ${r.hm} ET`} onClick={() => ws && focusTime(ws, r.timeMs)}>
                <span className="mono">{r.hm}</span><span className={`is-${r.tone}`}>{r.text}</span><span className="mono dim">{r.detail}</span>
              </button>)) : <div className="pnl-empty">{empty}</div>}
          </div>
        </div>)}
    </>
  );
};
