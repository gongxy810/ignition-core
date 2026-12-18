import React from 'react';
import { PriceRuler, type RulerTick } from '../PriceRuler';
import type { PmItem } from './types';
import { copyText, fmt, REGIME_CN, TIER_CN } from './model';

/** 盘前计划卡片：沿用埋伏卡片 3 列暗黑样式（ab-*），加雷达徽章 / FLIP·MAG 刻度 / 合约条 / 偏向与状态。 */
const DASH = '—';
const px = (v: number | null | undefined) => (typeof v === 'number' && Number.isFinite(v) ? `$${fmt(v)}` : DASH);
const STATUS_TONE: Record<string, string> = { 已触发: 'up', '已越首目标·不追': 'warn', 等待触发: 'dim' };

export const PremarketCard: React.FC<{ it: PmItem; onOpen: (s: string) => void }> = ({ it, onOpen }) => {
  const c = it.card;
  if (!c || it.spot == null) {
    return (
      <article className="ab-card is-none" data-testid={`pm-${it.symbol}`}>
        <div className="ab-top"><button type="button" className="ab-sym">{it.symbol}</button></div>
        <div className="ab-inner"><div className="ab-empty">{it.error ?? '无结构数据'}</div></div>
      </article>
    );
  }
  const long = c.direction === 'LONG';
  const gradeCls = c.grade === 'A+' ? 'g-ap' : c.grade === 'A' ? 'g-a' : 'g-b';
  const rrGood = (c.rr_t2 ?? 0) >= 1;
  const n = it.nodes!;
  const ticks: RulerTick[] = [];
  if (n.FLIP != null) ticks.push({ label: 'FLIP', price: n.FLIP, color: '#3B82F6' });
  if (n.MAG != null) ticks.push({ label: it.flags?.mag_label === 'NODE' ? 'NODE' : 'MAG', price: n.MAG, color: '#A855F7' });
  const spot = it.live_price ?? it.spot;
  const fb = it.quote_source === 'FALLBACK';
  return (
    <article className={`ab-card ${long ? 'is-long' : 'is-short'}`} data-testid={`pm-${it.symbol}`}>
      <div className="ab-top">
        <span className={`ab-dir ${long ? 'is-long' : 'is-short'}`}>{long ? '▲ 做多' : '▼ 做空'}</span>
        <button type="button" className="ab-sym is-link" title="打开详情" onClick={() => onOpen(it.symbol)}>{it.symbol}</button>
        {c.grade && <span className={`ab-grade ${gradeCls}`}>{c.grade}</span>}
        {c.radar.rocket && <span className="pm-radar is-up" title={c.radar.rocket.reasons.join(' · ')}>🚀 {c.radar.rocket.score}</span>}
        {c.radar.drop && <span className="pm-radar is-down" title={c.radar.drop.reasons.join(' · ')}>🔻 {c.radar.drop.score}</span>}
        {fb && <span className="pm-radar is-warn" title="没有当日盘前成交，参考价用前收；雷达不评分">FALLBACK</span>}
        <span className="spacer" />
        <span className="ab-px" title={it.live_price != null ? '实时' : `参考价（${it.quote_source}）`}>{px(spot)}</span>
      </div>
      <div className="ab-inner">
        <div className="ab-sub">
          <span>{it.expiry} · {REGIME_CN[it.regime?.label ?? ''] ?? DASH} · {TIER_CN[it.vol?.tier ?? ''] ?? DASH}</span>
          <b className={`ab-rr-t ${rrGood ? 'is-good' : ''}`}>R:R {fmt(c.rr_t1, 1)} / {fmt(c.rr_t2, 1)}</b>
        </div>
        <div className="ab-boxes">
          <div className="ab-box is-sl"><span>止损 SL</span><b className="sl">{px(c.sl)}</b></div>
          <div className="ab-box is-focus"><span>触发入场</span><b className="en">{px(c.entry)}</b></div>
          <div className="ab-box is-tp"><span>目标 TP1 / TP2</span><b className="tp">{px(c.tp1)} / {px(c.tp2)}</b></div>
        </div>
        {c.entry != null && <PriceRuler input={{ direction: c.direction, spot, entry: c.entry, sl: c.sl, tp1: c.tp1, tp2: c.tp2, ticks }} />}
      </div>
      <div className="ab-tags">
        <span className="ab-tag" title="Call Wall / Put Wall">CW {fmt(n.CALL)} · PW {fmt(n.PUT)}</span>
        {it.flags?.pw_inverted && <span className="ab-tag pm-flag">PW 倒挂</span>}
        {it.flags?.above_cw && <span className="ab-tag pm-flag">越 CW</span>}
        {it.flags?.no_reliable_flip && <span className="ab-tag">无可靠 Flip</span>}
        {c.narrow_magnet && <span className="ab-tag pm-flag">⚠️ 磁吸狭窄</span>}
        {it.contract_label && (
          <button type="button" className="ab-contract pm-copy" title={`点击复制${it.contract && !it.contract.liquidity_checked ? '（盘前无报价，价差未校验）' : ''}`}
            onClick={() => void copyText(it.contract_label!)}>{it.contract_label}</button>
        )}
      </div>
      <div className="ab-foot">
        <span title="条件偏向：多 / 区间 / 空">多 {c.bias.bull} · 区间 {c.bias.range} · 空 {c.bias.bear}</span>
        <b className={`st-${STATUS_TONE[it.status ?? ''] ?? 'dim'}`}>{it.status ?? '等待触发'}</b>
      </div>
    </article>
  );
};
