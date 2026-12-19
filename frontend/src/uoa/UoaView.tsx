import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { api } from '../services/api';
import { liveSocket } from '../services/ws';
import { DASH, fmtPrice } from '../panel/format';
import { fmtInt, fmtUsdK, withTimeout } from '../panel/workbench';
import { etMs } from '../tape/model';
import {
  BIAS_COLOR, CARD_EST_H, FILTERS, FLUSH_MS, LEG_EST_H, MAX_CARDS, UoaStore, badgeOf, cardOffsets, describe, pass, ringOf, visibleRange, voiWidth,
  type OpenClose, type UoaCard, type UoaFilter, type UoaLeg, type UoaMsg, type UoaResp,
} from './model';

/**
 * 规格 2.2 §4 异动扫描台：多腿折叠卡片视图（默认折叠，点父行展开子腿）。
 * 快照取 /api/scanner/uoa（每 15 s 校准），增量取 WS 主题 uoa:*，每 100 ms 合并渲染一次。
 */
const POLL_MS = 15_000;
const RETRY_MS = 2_000;
const MINS = [[25_000, '≥$25K'], [100_000, '≥$100K'], [500_000, '≥$500K'], [1_000_000, '≥$1M']] as const;
const signed = (v: number): string => `${v < 0 ? '-' : '+'}${fmtUsdK(Math.abs(v))}`;

const Ring: React.FC<{ oc: OpenClose | null }> = ({ oc }) => {
  const r = ringOf(oc);
  const len = 2 * Math.PI * 12;
  return (
    <span className={`uo-ring is-${r.tone}`} title={r.title} data-testid="ring">
      <svg viewBox="0 0 30 30" width="30" height="30" aria-hidden="true">
        <circle cx="15" cy="15" r="12" className="bg" />
        {r.pct !== null && <circle cx="15" cy="15" r="12" className="fg" strokeDasharray={`${len * r.pct} ${len}`} transform="rotate(-90 15 15)" />}
      </svg>
      <b>{r.text}</b>{r.pct !== null && <em>{Math.round(r.pct * 100)}%</em>}
    </span>
  );
};

const Voi: React.FC<{ v: number | null }> = ({ v }) => (
  <span className="uo-voi" title="当日累计成交量 ÷ 隔夜持仓（5 倍满格）">
    <i style={{ width: `${voiWidth(v)}%` }} /><b>{v === null ? DASH : `${v.toFixed(v < 10 ? 1 : 0)}×`}</b>
  </span>
);

const LegRow: React.FC<{ l: UoaLeg }> = ({ l }) => (
  <div className="uo-leg" data-testid="uoa-leg">
    <span className={!l.d ? 'dim' : l.d > 0 ? 'up' : 'down'}>{!l.d ? DASH : l.d > 0 ? '买' : '卖'}</span>
    <span title={l.contract}><b className={l.right === 'C' ? 'up' : 'down'}>{l.right}</b> {l.expiry.slice(2)} · {l.strike}</span>
    <span className="r">{fmtInt(l.size)} 张</span>
    <span className="r">@ {l.price === null ? DASH : fmtPrice(l.price)}</span>
    <span className="r">{fmtUsdK(l.prem)}</span>
    <span className="r dim">Δ {l.delta === null ? DASH : l.delta.toFixed(2)}</span>
    <span className="r dim">IV {l.iv === null ? DASH : `${(l.iv * 100).toFixed(1)}%`}</span>
    <span className="r dim">OI {l.oi === null ? DASH : fmtInt(l.oi)}</span>
    <Voi v={l.vol_oi} />
    <Ring oc={l.open_close} />
  </div>
);

const Card = React.memo(function Card({ c, open, onToggle, onSize }: { c: UoaCard; open: boolean; onToggle: (id: string) => void; onSize?: (id: string, h: number) => void }) {
  const b = badgeOf(c);
  const ref = useRef<HTMLDivElement | null>(null);
  useLayoutEffect(() => {   // 实测高度（含 3px 间距）回报给虚拟列表；展开 / 折叠后重新测
    const el = ref.current;
    if (el && onSize && el.offsetHeight) onSize(c.id, el.offsetHeight + 3);
  }, [c, open, onSize]);
  return (
    <div ref={ref} className={`uo-card ${open ? 'is-open' : ''}`} data-id={c.id}>
      <button type="button" className="uo-row" aria-expanded={open} onClick={() => onToggle(c.id)}>
        <span className="uo-caret">{open ? '▾' : '▸'}</span>
        <span className="mono">{etMs(c.ts)}</span>
        <b className="mono">{c.ticker}</b>
        <span><i className={`uo-badge ${b.capsule ? 'is-capsule' : ''}`} style={{ color: b.color, borderColor: b.color }} title={c.note ?? undefined}>{b.text}</i></span>
        <span className="mono uo-desc">{describe(c)}</span>
        <span className="mono r dim">{fmtInt(c.size)} 张{c.fills > 1 ? ` · ${c.fills} 笔` : ''}{c.exch_cnt !== null && c.exch_cnt > 1 ? ` · ${c.exch_cnt} 所` : ''}</span>
        <span className="mono r" title={`总权利金 ${fmtUsdK(c.prem)}；净额以买方付出为正`}>
          {c.net_prem === null ? <span className="dim" title="成交方向不明，只给总额">{fmtUsdK(c.prem)} 总额</span> : signed(c.net_prem)}</span>
        <span className="c">{c.bias
          ? <i className="uo-bias" data-testid="bias" style={{ color: BIAS_COLOR[c.bias], borderColor: BIAS_COLOR[c.bias] }} title={`组合净 Delta ${fmtInt(c.net_delta ?? 0)} 股`}>{c.bias}</i>
          : <span className="dim">{DASH}</span>}</span>
        <Voi v={c.vol_oi} />
        <Ring oc={c.open_close} />
      </button>
      {open && (
        <div className="uo-legs">
          {c.legs.length ? c.legs.map((l) => <LegRow key={`${l.contract}${l.d}`} l={l} />) : <div className="dim uo-note">上游未提供子腿明细</div>}
          {c.note && <div className="dim uo-note">{c.note}</div>}
        </div>
      )}
    </div>
  );
});

export const UoaView: React.FC = () => {
  const [flt, setFlt] = useState<UoaFilter>('all');
  const [min, setMin] = useState<number>(25_000);
  const [ticker, setTicker] = useState('');
  const [fold, setFold] = useState(true); // 默认折叠
  const [toggled, setToggled] = useState<ReadonlySet<string>>(new Set()); // 与默认状态相反的卡片
  const [cards, setCards] = useState<UoaCard[]>([]);
  const [meta, setMeta] = useState<Omit<UoaResp, 'cards'> | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const known = useRef<Set<string>>(new Set());
  // 虚拟滚动（无依赖，参照 TAPE）：只渲染可见卡片 + 上下各 6 张，其余用占位高度撑开滚动条
  const listRef = useRef<HTMLDivElement | null>(null);
  const sizes = useRef(new Map<string, number>());
  const [scroll, setScroll] = useState(0);
  const [viewH, setViewH] = useState(0);
  const [sizeVer, setSizeVer] = useState(0);
  const onSize = useCallback((id: string, h: number) => {
    if (sizes.current.get(id) !== h) { sizes.current.set(id, h); setSizeVer((v) => v + 1); }
  }, []);
  useEffect(() => {
    const el = listRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(() => setViewH(el.clientHeight));
    ro.observe(el);
    setViewH(el.clientHeight);
    return () => ro.disconnect();
  }, []);

  useEffect(() => {
    let dead = false;
    let retry = 0;
    let busy = false;
    const st = new UoaStore();
    setCards([]); setMeta(null); setErr(null);
    const load = () => {
      if (busy) return;
      busy = true;
      st.begin();
      const again = () => { window.clearTimeout(retry); retry = window.setTimeout(load, RETRY_MS); };
      const types = FILTERS.find((x) => x.k === flt)!.types.join(',');
      void withTimeout(api.uoa({ ticker, types, min_usd: String(min), limit: String(MAX_CARDS) })).then((r) => {
        busy = false;
        if (dead) return;
        st.snapshot(r.day, r.cards);
        const { cards: _c, ...m } = r;
        setMeta(m); setErr(null);
        if (r.loading) again();
      }, (e: unknown) => {
        busy = false;
        if (dead) return;
        st.fail();
        setErr(e instanceof Error && e.message === 'timeout' ? '请求超时（>3 s）' : '接口错误');
        again();
      });
    };
    load();
    const off = liveSocket.subscribe(['uoa:*']);
    const offItem = liveSocket.onItem((it) => {
      if (it.type !== 'uoa' || (ticker && it.ticker !== ticker)) return;
      const m = it as unknown as UoaMsg;
      if (!st.push({ day: m.day, removed: m.removed, cards: m.cards.filter((c) => pass(c, flt, min)) })) load();
    });
    const tick = window.setInterval(() => setCards(st.flush()), FLUSH_MS); // 没有变化时引用不变，React 不重绘
    const poll = window.setInterval(load, POLL_MS);
    return () => { dead = true; off(); offItem(); window.clearInterval(tick); window.clearInterval(poll); window.clearTimeout(retry); };
  }, [flt, min, ticker]);

  const tickers = useMemo(() => { for (const c of cards) known.current.add(c.ticker); return [...known.current].sort(); }, [cards]);
  const toggle = useCallback((id: string) => setToggled((s) => { const n = new Set(s); if (!n.delete(id)) n.add(id); return n; }), []);
  const isOpen = useCallback((c: UoaCard) => toggled.has(c.id) === fold, [toggled, fold]);
  const offsets = useMemo(() => cardOffsets(cards.map((c) => c.id), (id, i) => sizes.current.get(id)
    ?? CARD_EST_H + (isOpen(cards[i]) ? Math.max(1, cards[i].legs.length) * LEG_EST_H + 8 : 0)),
  // eslint-disable-next-line react-hooks/exhaustive-deps
  [cards, isOpen, sizeVer]);
  const { from, to } = visibleRange(offsets, scroll, viewH);
  useEffect(() => {   // 测高缓存只留当前列表里的卡片
    if (sizes.current.size > 2 * MAX_CARDS) { const ids = new Set(cards.map((c) => c.id)); for (const k of sizes.current.keys()) if (!ids.has(k)) sizes.current.delete(k); }
  }, [cards]);
  const onScroll = useCallback((e: React.UIEvent<HTMLDivElement>) => setScroll(e.currentTarget.scrollTop), []);
  const mode = (f: boolean) => { setFold(f); setToggled(new Set()); };
  const empty = cards.length ? null
    : err ? `${err}，自动重试中`
      : meta === null ? '加载中…'
        : meta.loading ? meta.detail ?? '正在从本地成交重构异动'
          : flt === 'multi' ? '当前数据源只推送单腿成交，没有条件码，无法还原多腿组合' : '没有符合条件的异动';

  return (
    <div className="uo" data-testid="uoa">
      <div className="ab-bar">
        <div className="seg">{FILTERS.map((f) => <button key={f.k} type="button" className={`chip sm ${flt === f.k ? 'is-active' : ''}`} onClick={() => setFlt(f.k)}>{f.l}</button>)}</div>
        <div className="seg">{MINS.map(([v, l]) => <button key={v} type="button" className={`chip sm ${min === v ? 'is-active' : ''}`} onClick={() => setMin(v)}>{l}</button>)}</div>
        <select className="uo-sel" aria-label="标的" value={ticker} onChange={(e) => setTicker(e.target.value)}>
          <option value="">全部标的</option>{tickers.map((t) => <option key={t} value={t}>{t}</option>)}
        </select>
        <div className="seg">
          <button type="button" className={`chip sm ${fold ? 'is-active' : ''}`} onClick={() => mode(true)}>折叠</button>
          <button type="button" className={`chip sm ${fold ? '' : 'is-active'}`} onClick={() => mode(false)}>展开子腿</button>
        </div>
        {meta?.replay?.day && <span className="p-replay">回放 {meta.replay.day.slice(5)}</span>}
        <span className="spacer" />
        <span className="dim ts-note" title="公开成交不含账户信息，看不到交易者在场外是否持有反向现货。请与 HIRO 和次日持仓变化一起核对，不要凭单笔异动判断方向。">场外对冲不可见</span>
        {!!meta?.notes?.length && <span className="dim ts-note" title={meta.notes.join('\n')}>降级说明</span>}
        <span className="dim mono">{cards.length < (meta?.total ?? 0) ? `最近 ${cards.length} / ${fmtInt(meta?.total ?? 0)}` : cards.length} 条</span>
      </div>
      <div className="uo-row uo-head">
        <span /><span>TIME (NY)</span><span>标的</span><span>执行</span><span>合约 / 组合</span><span className="r">数量</span>
        <span className="r">净权利金</span><span className="c">净 DELTA</span><span>VOL / OI</span><span>开仓概率</span>
      </div>
      <div className="uo-list" ref={listRef} onScroll={onScroll} data-testid="uoa-list">
        {empty ? <div className="pnl-empty">{empty}</div> : (
          <>
            {from > 0 && <div style={{ height: offsets[from] }} aria-hidden="true" />}
            {cards.slice(from, to).map((c) => <Card key={c.id} c={c} open={isOpen(c)} onToggle={toggle} onSize={onSize} />)}
            {to < cards.length && <div style={{ height: offsets[cards.length] - offsets[to] }} aria-hidden="true" />}
          </>
        )}
      </div>
    </div>
  );
};
