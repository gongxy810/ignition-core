import React, { useMemo, useState } from 'react';
import { api } from '../services/api';
import { pollMsg, useLiveKick, usePollState } from '../panel/workbench';
import { AmbushCard } from './AmbushCard';
import type { AmbushCardData } from './types';

/** 埋伏结构标尺页：筛选（全部 / 做多 / 做空 / 仅 A+）+ 排序（R:R / 评级）+ 3 列卡片网格。 */
type Flt = 'all' | 'long' | 'short' | 'aplus';
type Sort = 'rr' | 'grade';
const GRADE_RANK: Record<string, number> = { 'A+': 3, A: 2, B: 1 };

export function sortCards(cards: AmbushCardData[], flt: Flt, sort: Sort): AmbushCardData[] {
  const f = cards.filter((c) => flt === 'all' || (flt === 'long' && c.direction === 'LONG') || (flt === 'short' && c.direction === 'SHORT')
    || (flt === 'aplus' && c.grade === 'A+'));
  // 完整 dealer-gex 结构的卡片始终在前
  const key = (c: AmbushCardData) => (c.status_code === 'ok' ? 1e6 : 0) + (sort === 'rr' ? c.rr ?? -1 : (GRADE_RANK[c.grade ?? ''] ?? 0) * 100 + (c.rr ?? 0));
  return [...f].sort((a, b) => key(b) - key(a));
}

export const AmbushGrid: React.FC<{ onSymbol: (s: string) => void; lead?: React.ReactNode }> = ({ onSymbol, lead }) => {
  const kick = useLiveKick('scanner:ALL', 800);  // 后台每扫完 1 只经 /ws 推送 → 立即重取
  const q = usePollState(() => api.ambush(), [], 15_000, kick);  // 纯内存快照；15 s 兜底轮询
  const r = q.v;
  const [flt, setFlt] = useState<Flt>('all');
  const [sort, setSort] = useState<Sort>('rr');
  const cards = useMemo(() => sortCards(r?.cards ?? [], flt, sort), [r, flt, sort]);
  const at = r?.computed_at ? new Date(r.computed_at).toLocaleTimeString('en-US', { timeZone: 'America/New_York', hourCycle: 'h23' }) : '—';
  return (
    <div className="ab-page" data-testid="ambush-grid">
      <div className="ab-bar">
        {lead}
        <div className="seg">
          {([['all', '全部'], ['long', '▲ 做多'], ['short', '▼ 做空'], ['aplus', '仅看 A+']] as const).map(([k, l]) => (
            <button key={k} type="button" className={`chip sm ${flt === k ? 'is-active' : ''}`} onClick={() => setFlt(k)}>{l}</button>))}
        </div>
        <span className="spacer" />
        <div className="seg">
          <button type="button" className={`chip sm ${sort === 'rr' ? 'is-active' : ''}`} onClick={() => setSort('rr')}>按 R:R</button>
          <button type="button" className={`chip sm ${sort === 'grade' ? 'is-active' : ''}`} onClick={() => setSort('grade')}>按评级</button>
        </div>
        <span className="dim mono" title={r?.gex_quota ? `dealer-gex 配额 ${r.gex_quota.used}/${r.gex_quota.cap} · 每 ${r.gex_quota.interval_s}s · ${r.dark_pool ?? ''}` : ''}>
          {r?.from_snapshot ? '上次落盘快照' : r?.live ? '盘中' : '休市快照'} · 刷新 {at} ET{r?.partial ? ` · 扫描中 ${r.cards.filter((c) => !c.pending).length}/${r.cards.length}` : ''}</span>
      </div>
      {r === null || !r.cards?.length ? (
        <div className="pnl-empty ab-empty">
          <div>{r === null ? pollMsg(q.state, q.err) : r.detail ?? '扫描池为空（检查 .env SCANNER_TICKERS）'}</div>
          {(q.state === 'error' || q.state === 'timeout' || (r !== null && !r.cards?.length)) &&
            <button type="button" className="chip sm" onClick={q.reload}>手动重试</button>}
        </div>
      ) : (
        <div className="ab-grid">
          {cards.map((c) => (c.pending && c.spot === undefined
            ? <div key={c.symbol} className="ab-card ab-skel"><b className="mono">{c.symbol}</b><span className="dim">后台扫描中…</span></div>
            : <div key={c.symbol} className={c.pending ? 'ab-stale' : ''} title={c.pending ? '后台扫描中，暂显示上一轮结果' : undefined}>
              <AmbushCard c={c} onSymbol={onSymbol} /></div>))}
          {!cards.length && <div className="pnl-empty">无符合筛选的标的</div>}
        </div>
      )}
    </div>
  );
};
