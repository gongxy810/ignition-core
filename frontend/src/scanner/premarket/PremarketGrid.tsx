import React, { useEffect, useMemo, useState } from 'react';
import { api } from '../../services/api';
import { pollMsg, usePollState } from '../../panel/workbench';
import { PremarketCard } from './PremarketCard';
import { PremarketDrawer } from './PremarketDrawer';
import type { PmItem } from './types';
import { copyText, filterItems, fmt, INDEXES, type PmFilter, sortItems } from './model';

/** 埋伏页「盘前计划」模式：指数切换条 + 筛选 + 3 列卡片 + 详情抽屉。 */
const FILTERS: Array<[PmFilter, string]> = [['all', '全部'], ['long', '▲ 做多'], ['short', '▼ 做空'], ['aplus', '仅看 A+'], ['rocket', '🚀'], ['drop', '🔻']];

const IndexBar: React.FC<{ items: PmItem[]; onOpen: (s: string) => void }> = ({ items, onOpen }) => (
  <div className="pm-idx" data-testid="pm-index-bar">
    {INDEXES.map((s) => {
      const it = items.find((i) => i.symbol === s);
      const c = it?.card;
      const st = it?.risk_state;
      return (
        <button key={s} type="button" className="pm-idx-i" onClick={() => onOpen(s)} title="打开详情">
          <i className={`pm-light ${st === 'ON' ? 'is-on' : st === 'OFF' ? 'is-off' : ''}`} />
          <b>{s}</b>
          <span className="mono">{fmt(it?.live_price ?? it?.spot)}</span>
          <span className="mono up">on ≥ {fmt(c?.risk_on)}</span>
          <span className="mono down">off ≤ {fmt(c?.risk_off)}</span>
        </button>
      );
    })}
  </div>
);

export const PremarketGrid: React.FC<{ lead?: React.ReactNode; focus?: string | null; onFocusDone?: () => void; onChart: (t: string) => void }> = ({ lead, focus, onFocusDone, onChart }) => {
  const q = usePollState(() => api.premarket(), [], 15_000);
  const r = q.v?.result ?? null;
  const [flt, setFlt] = useState<PmFilter>('all');
  const [hideNarrow, setHideNarrow] = useState(false);
  const [sort, setSort] = useState<'rr' | 'grade'>('grade');
  const [open, setOpen] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  useEffect(() => { if (focus) { setOpen(focus); onFocusDone?.(); } }, [focus, onFocusDone]);
  const items = useMemo(() => sortItems(filterItems(r?.items ?? [], flt, hideNarrow), sort), [r, flt, hideNarrow, sort]);
  const running = !!q.v?.state.running;
  const flash = (m: string) => { setMsg(m); window.setTimeout(() => setMsg(null), 2500); };
  const rerun = async () => {
    if (!window.confirm('重新抓取 35 只标的的期权链（约 2 分钟，占用 OpenD 链额度，不推 Discord）。确定？')) return;
    flash('扫描中…');
    try {
      const x = await api.premarketRun();
      flash(x.ok ? '已更新' : `失败：${x.error ?? ''}`);
    } catch (e) { flash(String(e).includes('409') ? '已有扫描在运行' : '请求失败'); }
    q.reload();
  };
  const copyAll = async () => {
    try { flash((await copyText(await api.premarketTv('ALL'))) ? '已复制全量 TV 配置' : '复制失败'); } catch { flash('还没有扫描结果'); }
  };
  const cur = open ? r?.items.find((i) => i.symbol === open) : undefined;
  const gen = r?.generated_at ? new Date(r.generated_at).toLocaleTimeString('en-US', { timeZone: 'America/New_York', hourCycle: 'h23' }) : '—';
  return (
    <div className="ab-page" data-testid="premarket-grid">
      <div className="ab-bar">
        {lead}
        <div className="seg">
          {FILTERS.map(([k, l]) => <button key={k} type="button" className={`chip sm ${flt === k ? 'is-active' : ''}`} onClick={() => setFlt(k)}>{l}</button>)}
          <button type="button" className={`chip sm ${hideNarrow ? 'is-active' : ''}`} onClick={() => setHideNarrow((x) => !x)}>⚠️ 排除磁吸狭窄</button>
        </div>
        <span className="spacer" />
        <div className="seg">
          <button type="button" className={`chip sm ${sort === 'grade' ? 'is-active' : ''}`} onClick={() => setSort('grade')}>按评级</button>
          <button type="button" className={`chip sm ${sort === 'rr' ? 'is-active' : ''}`} onClick={() => setSort('rr')}>按 R:R</button>
        </div>
        <button type="button" className="chip sm" disabled={running} onClick={() => void rerun()}>{running ? '扫描中…' : '刷新'}</button>
        <button type="button" className="chip sm" onClick={() => void copyAll()}>📋 复制全量TV配置</button>
        <span className="dim mono">{msg ?? `${r?.date ?? '—'} · 生成 ${gen} ET${q.v?.live_at ? ' · 实时' : ''}`}</span>
      </div>
      {r && <IndexBar items={r.items} onOpen={setOpen} />}
      {!r ? (
        <div className="pnl-empty ab-empty">
          <div>{q.v ? (q.v.state.last_error ? `上次扫描失败：${q.v.state.last_error}` : '今日盘前扫描尚未运行（交易日 09:12 ET 自动开跑）') : pollMsg(q.state, q.err)}</div>
        </div>
      ) : (
        <div className="ab-grid">
          {items.map((it) => <PremarketCard key={it.symbol} it={it} onOpen={setOpen} />)}
          {!items.length && <div className="pnl-empty">无符合筛选的标的</div>}
        </div>
      )}
      {cur && <PremarketDrawer it={cur} onClose={() => setOpen(null)} onChart={onChart} />}
    </div>
  );
};
