import React from 'react';
import type { AmbushCardData } from './types';
import { PriceRuler } from './PriceRuler';

/** 埋伏结构卡片：5 层（顶栏 / 副标题 / 三列价位框 / 价格标尺 / 标签 + 状态）。缺数据显示「—」，没有的标签不显示。 */
const DASH = '—';
const px = (v: number | null | undefined, d = 2) => (typeof v === 'number' && Number.isFinite(v) ? `$${v.toFixed(d)}` : DASH);
const pct = (v: number | null | undefined) => (typeof v === 'number' && Number.isFinite(v) ? `${v >= 0 ? '+' : ''}${v.toFixed(1)}%` : DASH);

const STATUS_TONE: Record<string, string> = { 已站上枢轴: 'up', 已跌破枢轴: 'down', 临近触发位: 'warn', 等待触发: 'dim' };

export const AmbushCard: React.FC<{ c: AmbushCardData; onSymbol?: (s: string) => void }> = ({ c, onSymbol }) => {
  const long = c.direction === 'LONG';
  const ok = c.status_code === 'ok' && c.direction !== null && c.entry !== null;
  const rr = c.rr === null ? DASH : `${c.rr.toFixed(1)}R`;
  const rrGood = c.rr !== null && c.rr >= 1;
  const tags = c.tags ?? {};
  const gradeCls = c.grade === 'A+' ? 'g-ap' : c.grade === 'A' ? 'g-a' : 'g-b';
  return (
    <article className={`ab-card ${ok ? (long ? 'is-long' : 'is-short') : 'is-none'}`} data-testid={`ambush-${c.symbol}`}>
      {/* 1 顶栏 */}
      <div className="ab-top">
        {ok && <span className={`ab-dir ${long ? 'is-long' : 'is-short'}`}>{long ? '▲ 做多' : '▼ 做空'}</span>}
        <button type="button" className={`ab-sym ${c.in_tickers ? 'is-link' : ''}`} title={c.in_tickers ? '切到主图查看' : '不在主图 TICKERS 中'}
          onClick={() => c.in_tickers && onSymbol?.(c.symbol)}>{c.symbol}</button>
        {c.grade && <span className={`ab-grade ${gradeCls}`}>{c.grade}</span>}
        {ok && <span className={`ab-rr ${rrGood ? 'is-good' : ''}`}>R:R {rr}</span>}
        <span className="spacer" />
        <span className="ab-px">{px(c.spot)} ({pct(c.change_pct)})</span>
      </div>
      {/* 2 内嵌结构盒子：副标题 / 三列价位 / 标尺 */}
      <div className="ab-inner">
        <div className="ab-sub">
          <span>现价 {px(c.spot)} · 埋伏结构标尺</span>
          {ok && <b className={`ab-rr-t ${rrGood ? 'is-good' : ''}`}>R:R {rr}</b>}
        </div>
        {ok ? <>
          <div className="ab-boxes">
            <div className="ab-box is-sl"><span>止损 SL</span><b className="sl">{px(c.sl)}</b></div>
            <div className="ab-box is-focus"><span>枢轴入场</span><b className="en">{px(c.entry)}</b></div>
            <div className="ab-box is-tp"><span>目标 TP1 / TP2</span>
              <b className="tp">{c.tp2 === null ? px(c.tp1) : `${px(c.tp1, Math.abs(c.tp1 ?? 0) >= 100 ? 1 : 2)} / ${px(c.tp2, Math.abs(c.tp2) >= 100 ? 1 : 2)}`}</b></div>
          </div>
          <PriceRuler input={{ direction: c.direction as 'LONG' | 'SHORT', spot: c.spot, entry: c.entry as number, sl: c.sl, tp1: c.tp1, tp2: c.tp2 }} />
        </> : <div className="ab-empty">{c.detail ?? '无结构数据'}</div>}
      </div>
      {ok && <>
        {/* 3 标签行 */}
        <div className="ab-tags">
          {tags.gex_regime && <span className="ab-tag" title={`做市商分布：${c.gex_source ?? 'dealer-gex'}${c.gex_asof ? ` · ${c.gex_asof}` : ''}`}>{tags.gex_regime}</span>}
          {typeof tags.dark_pool === 'number' && tags.dark_pool > 0 && <span className="ab-tag">暗池共振×{tags.dark_pool}</span>}
          {tags.ifvg && <span className="ab-tag" title={`${tags.ifvg.side === 'bull' ? '看涨' : '看跌'}反转 FVG ${tags.ifvg.bottom.toFixed(2)}–${tags.ifvg.top.toFixed(2)}`}>IFVG</span>}
          {tags.greeks_grade && <span className="ab-tag">{tags.greeks_grade}</span>}
          {tags.option_contract && <span className="ab-contract">{tags.option_contract}</span>}
        </div>
        {/* 4 底部状态行 */}
        <div className="ab-foot">
          <span title="主 A = 顺方向延续，次 B = 反向（扫描器展示规则，非规格信号）">主A {c.scenario_primary_pct ?? DASH}% · 次B {c.scenario_secondary_pct ?? DASH}%</span>
          <b className={`st-${STATUS_TONE[c.status ?? ''] ?? 'dim'}`}>{c.status ?? DASH}</b>
        </div>
      </>}
    </article>
  );
};
