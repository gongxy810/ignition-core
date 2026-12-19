import React, { useCallback, useRef, useState } from 'react';
import { api } from '../services/api';
import { TimeSales } from '../tape/TimeSales';
import type { SignalsResp } from './types';
import { DASH, fmtPrice, noSignalText, signalBadge, signalDay } from './format';
import { etClock, filterFeed, fmtInt, fmtUsdK, latestFirst, sideLabel, useLiveKick, usePollState, pollMsg, type FeedFilter } from './workbench';

/**
 * 底部 FEED · PLAYBOOK（14_2 / 12_2 / 8_2）。可折叠、拖拽调高（高度记在 localStorage）。
 * FEED：/api/feed（module2 §2.1 四级分类器方向、权利金、Δ）；PLAYBOOK：/api/signals 事件（含规格状态与口径）。
 */
const H_KEY = 'ignition-feed-h';
/** 大单流最多渲染的行数（DOM 上限；接口本身也只取最近 150 笔）。 */
export const FEED_MAX_ROWS = 200;
const FILTERS: Array<{ k: FeedFilter; l: string }> = [{ k: 'all', l: '全部' }, { k: 'call', l: '仅 Call' }, { k: 'put', l: '仅 Put' }, { k: 'big', l: '>$50K' }];

const FeedPlaybookImpl: React.FC<{ ticker: string; signals: SignalsResp | null }> = ({ ticker, signals }) => {
  const [tab, setTab] = useState<'feed' | 'tape' | 'playbook'>('feed');
  const [flt, setFlt] = useState<FeedFilter>('all');
  const [open, setOpen] = useState(true);
  const [h, setH] = useState<number>(() => { try { return Number(localStorage.getItem(H_KEY)) || 210; } catch { return 210; } });
  const kick = useLiveKick(`flow:${ticker}`);
  const fq = usePollState(() => api.feed(ticker, 150), [ticker], 5_000, kick);
  const feed = fq.v;
  const drag = useRef<{ y: number; h: number } | null>(null);

  const onDown = useCallback((e: React.PointerEvent) => {
    drag.current = { y: e.clientY, h };
    (e.target as HTMLElement).setPointerCapture(e.pointerId);
  }, [h]);
  const onMove = useCallback((e: React.PointerEvent) => {
    if (!drag.current) return;
    setH(Math.max(120, Math.min(window.innerHeight * 0.6, drag.current.h + drag.current.y - e.clientY)));
  }, []);
  const onUp = useCallback(() => {
    drag.current = null;
    try { localStorage.setItem(H_KEY, String(Math.round(h))); } catch { /* ignore */ }
  }, [h]);

  const rows = filterFeed(feed?.rows ?? [], flt).slice(0, FEED_MAX_ROWS);
  const events = latestFirst(signals?.events, 100);
  const dets = signals?.detectors ?? {};

  return (
    <section className={`feedpb ${open ? '' : 'is-closed'}`} style={{ height: open ? h : 28 }} data-testid="feed-playbook">
      {open && <div className="feedpb-grip" onPointerDown={onDown} onPointerMove={onMove} onPointerUp={onUp} title="拖拽调高" />}
      <header className="pnl-h">
        <div className="seg">
          <button type="button" className={`chip sm ${tab === 'feed' ? 'is-active' : ''}`} onClick={() => setTab('feed')}>FEED</button>
          <button type="button" className={`chip sm ${tab === 'tape' ? 'is-active' : ''}`} onClick={() => setTab('tape')} title="逐笔成交流 Time & Sales">TAPE</button>
          <button type="button" className={`chip sm ${tab === 'playbook' ? 'is-active' : ''}`} onClick={() => setTab('playbook')}>PLAYBOOK</button>
        </div>
        {tab !== 'playbook' && (
          <div className="seg">
            {FILTERS.map((f) => <button key={f.k} type="button" className={`chip sm ${flt === f.k ? 'is-active' : ''}`} onClick={() => setFlt(f.k)}>{f.l}</button>)}
          </div>
        )}
        {tab !== 'tape' && (feed?.replay?.day || signals?.replay?.day) && <span className="p-replay">回放 {(feed?.replay?.day ?? signals?.replay?.day ?? '').slice(5)}</span>}
        <span className="spacer" />
        {tab !== 'tape' && <span className="dim mono">{tab === 'feed' ? `${rows.length} 条` : `${signalDay(signals)?.slice(5) ?? '今日'} ${events.length} 条`}</span>}
        <button type="button" className="chip sm" onClick={() => setOpen(!open)} title={open ? '折叠' : '展开'}>{open ? '▾' : '▴'}</button>
      </header>
      {open && tab === 'tape' && <TimeSales ticker={ticker} filter={flt} />}
      {open && tab !== 'tape' && (tab === 'feed' ? (
        <div className="tbl-wrap">
          <table className="tbl" title={feed?.basis}>
            <thead><tr><th>TIME (NY)</th><th>EXP / STRIKE / PRICE</th><th>方向/类型</th><th className="r">VOL</th><th className="r">BID / ASK</th><th className="r">PREM ($)</th><th className="r">DELTA</th><th className="r">IV</th></tr></thead>
            <tbody>
              {feed === null ? <tr><td colSpan={8} className="pnl-empty">{pollMsg(fq.state, fq.err)}</td></tr>
                : feed.status !== 'ok' ? <tr><td colSpan={8} className="pnl-empty">{feed.detail ?? '无数据源'}</td></tr>
                  : rows.map((r) => {
                    const sd = sideLabel(r);
                    return (
                      <tr key={r.uid} className={r.right === 'C' ? 'is-c' : 'is-p'}>
                        <td className="mono">{r.time}</td>
                        <td className="mono"><b className={r.right === 'C' ? 'up' : 'down'}>{r.right}</b> {r.expiry.slice(5)} · {r.strike} · ${fmtPrice(r.price)}</td>
                        <td><span className={`tone-${sd.tone}`}>{sd.text}</span>{r.multi_leg && <span className="dim"> · 多腿</span>}{r.big && <span className="tone-warn"> · 大单</span>}</td>
                        <td className="mono r">{fmtInt(r.size)}</td>
                        <td className="mono r dim">{r.bid === null ? DASH : fmtPrice(r.bid)} / {r.ask === null ? DASH : fmtPrice(r.ask)}</td>
                        <td className={`mono r ${r.prem >= 50_000 ? 'hi' : ''}`}>{fmtUsdK(r.prem)}</td>
                        <td className="mono r">{r.delta === null ? DASH : r.delta.toFixed(2)}</td>
                        <td className="mono r dim">{r.iv === null ? DASH : `${(r.iv * 100).toFixed(1)}%`}</td>
                      </tr>
                    );
                  })}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="tbl-wrap">
          <table className="tbl">
            <thead><tr><th>NY 时间</th><th>触发信号</th><th>方向</th><th>状态/口径</th><th>触发详情</th></tr></thead>
            <tbody>
              {!events.length ? <tr><td colSpan={5} className="pnl-empty">{noSignalText(signals)}</td></tr> : events.map((e, i) => {
                const b = signalBadge(e.signal, e.payload);
                const det = (dets as Record<string, { status?: string }>)[e.detector];
                const basis = e.payload?.basis ?? (e.detector === 'flow_events' ? '非规格信号' : '规格 5.x');
                const ref = e.payload?.entry_ref ?? e.payload?.wall;
                return (
                  <tr key={`${e.ts}-${e.signal}-${i}`}>
                    <td className="mono">{etClock(e.ts)}</td>
                    <td><span className={`sig tone-${b.tone}`}>{b.text}</span></td>
                    <td className={b.tone === 'up' ? 'up' : b.tone === 'down' ? 'down' : 'dim'}>{b.tone === 'up' ? '看多' : b.tone === 'down' ? '看空' : '中性'}</td>
                    <td className="dim">{det?.status === 'insufficient_sample' ? '样本不足 · ' : ''}{basis}</td>
                    <td className="mono dim">{b.title}{typeof ref === 'number' ? ` @ ${fmtPrice(ref)}` : ''}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ))}
    </section>
  );
};

/** memo：父组件（App）重渲染而本组件 props 未变时跳过。 */
export const FeedPlaybook = React.memo(FeedPlaybookImpl);
