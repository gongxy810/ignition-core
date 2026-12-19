import React, { useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { api } from '../services/api';
import { liveSocket } from '../services/ws';
import { DASH, fmtPrice } from '../panel/format';
import { PanelActive, fmtInt, fmtUsdK, withTimeout, type FeedFilter } from '../panel/workbench';
import { FLUSH_MS, LABEL_COLOR, ROW_H, TINT, TapeBuffer, etMs, insertedAbove, rowTint, rowTitle, tagText, windowOf, type TapeBucket, type TapeResp, type TapeRow } from './model';

/**
 * 规格 2.1 §4 逐笔成交流：毫秒倒序、虚拟滚动、每 100 ms 微批渲染一次。
 * 历史与全日分布取 /api/orderflow/tape（每 10 s 校准一次），增量取 WS 主题 tape:{T}。
 */
const POLL_MS = 10_000;
const RETRY_MS = 2_000;
const pct = (b: TapeBucket, tot: number): string => (tot > 0 ? `${((b.prem / tot) * 100).toFixed(0)}%` : DASH);

const Row = React.memo(function Row({ r, top, onPick }: { r: TapeRow; top: number; onPick: (c: string) => void }) {
  const tint = rowTint(r);
  return (
    <div className="ts-row" role="row" data-uid={r.uid} data-tint={tint ?? undefined} title={rowTitle(r)}
      style={{ transform: `translateY(${top}px)`, background: tint ? TINT[tint] : undefined }}>
      <span>{etMs(r.ts)}</span>
      <button type="button" className="ts-ct" title="只看该合约" onClick={() => onPick(r.contract)}>
        <b className={r.right === 'C' ? 'up' : 'down'}>{r.right}</b> {r.expiry.slice(2)} · {r.strike}
      </button>
      <span className="r dim">{r.bid === null ? DASH : fmtPrice(r.bid)} × {r.ask === null ? DASH : fmtPrice(r.ask)}</span>
      <span className="r">{fmtPrice(r.price)}</span>
      <span className="r">{fmtInt(r.size)}</span>
      <span className={`r ${r.prem >= 50_000 ? 'hi' : ''}`}>{fmtUsdK(r.prem)}</span>
      <span className="c dim">{r.cond ?? DASH}</span>
      <span className="c">{r.label
        ? <b className="ts-side" style={{ color: LABEL_COLOR[r.label] }}>{r.label}</b>
        : <span className="dim">{r.multi_leg ? '多腿' : DASH}</span>}</span>
    </div>
  );
});

export const TimeSales: React.FC<{ ticker: string; filter?: FeedFilter }> = ({ ticker, filter = 'all' }) => {
  const [contract, setContract] = useState('');
  const [rows, setRows] = useState<TapeRow[]>([]);
  const [meta, setMeta] = useState<Omit<TapeResp, 'rows'> | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [scroll, setScroll] = useState(0);
  const [height, setHeight] = useState(200);
  const box = useRef<HTMLDivElement | null>(null);
  const buf = useRef(new TapeBuffer());
  const big = filter === 'big';
  const active = useContext(PanelActive);

  useEffect(() => { setContract(''); }, [ticker]);

  useEffect(() => {
    if (!active) return undefined;   // 主图页被切走：退订 tape 推送、停轮询；切回整段重拉
    let dead = false;
    let day: string | undefined;
    let retry = 0;
    const again = () => { window.clearTimeout(retry); retry = window.setTimeout(() => void load(), RETRY_MS); }; // 预热中 / 出错：尽快重试
    const b = buf.current;
    b.reset();
    setRows([]); setMeta(null); setErr(null);
    if (box.current) box.current.scrollTop = 0;
    const load = () => withTimeout(api.tape(ticker, { contract, limit: '1000', min_usd: big ? '50000' : '0' })).then((r) => {
      if (dead) return;
      if (day !== undefined && r.day !== undefined && r.day !== day) b.reset(); // 回放 → 当日
      day = r.day ?? day;
      b.push(r.rows);
      const { rows: _rows, ...m } = r;
      setMeta(m); setErr(null);
      if (r.status === 'warming') again();
    }, (e: unknown) => {
      if (dead) return;
      setErr(e instanceof Error && e.message === 'timeout' ? '请求超时（>3 s）' : '接口错误');
      again();
    });
    void load();
    const bare = contract.replace(/^O:/, '');
    const off = liveSocket.subscribe([`tape:${ticker}`]);
    const offItem = liveSocket.onItem((it) => {
      if (it.type !== 'tape' || it.ticker !== ticker) return;
      if (it.day !== day) { if (day !== undefined) void load(); return; } // 刚换日：先重取，避免两天混在一起
      b.push((it.rows as TapeRow[]).filter((r) => (!bare || r.contract.replace(/^O:/, '') === bare) && (!big || r.prem >= 50_000)));
    });
    const flush = window.setInterval(() => setRows(b.flush()), FLUSH_MS); // 没有新数据时引用不变，React 不重绘
    const poll = window.setInterval(() => void load(), POLL_MS);
    return () => { dead = true; off(); offItem(); window.clearInterval(flush); window.clearInterval(poll); window.clearTimeout(retry); };
  }, [ticker, contract, big, active]);

  const shown = useMemo(() => (filter === 'call' ? rows.filter((r) => r.right === 'C') : filter === 'put' ? rows.filter((r) => r.right === 'P') : rows), [rows, filter]);

  // 滚动离开顶部后，新成交插在上方时保持当前视线位置
  const prev = useRef<TapeRow[]>([]);
  useLayoutEffect(() => {
    const el = box.current;
    if (el && el.scrollTop > ROW_H && prev.current !== shown) {
      const n = insertedAbove(prev.current, shown, Math.floor(el.scrollTop / ROW_H));
      if (n > 0) { el.scrollTop += n * ROW_H; setScroll(el.scrollTop); }
    }
    prev.current = shown;
  }, [shown]);

  useEffect(() => {
    const el = box.current;
    if (!el || typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(() => setHeight(el.clientHeight || 200));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const { from, to } = windowOf(scroll, height, shown.length);
  const st = meta?.stats;
  const tot = st ? st.strict.buy.prem + st.strict.sell.prem + st.strict.mid.prem : 0;
  const tags = st ? Object.entries(st.by_tag).map(([k, v]) => `${tagText(k)}：${fmtInt(v.n)} 笔 · ${fmtUsdK(v.prem)}`).join('\n') : '';
  const empty = err && !rows.length ? `${err}，自动重试中` : meta === null ? '加载中…' : meta.status !== 'ok' ? meta.detail ?? '无数据源' : !shown.length ? '没有符合条件的成交' : null;

  return (
    <div className="ts" data-testid="time-sales">
      <div className="ts-bar">
        {st && (
          <span title={`全日分布（按权利金）\n${tags}`}>
            <b style={{ color: LABEL_COLOR.BUY }}>BUY {pct(st.strict.buy, tot)}</b>
            <b style={{ color: LABEL_COLOR.SELL }}>SELL {pct(st.strict.sell, tot)}</b>
            <b style={{ color: LABEL_COLOR.MID }}>MID {pct(st.strict.mid, tot)}</b>
            <span className="dim">全日 {fmtInt(st.total.n)} 笔 · 未判定 {fmtInt(st.excluded.n)} 笔</span>
          </span>
        )}
        {contract && <button type="button" className="chip sm is-active" title={meta?.window ?? undefined} onClick={() => setContract('')}>{contract.replace(/^O:/, '')} ✕</button>}
        {meta?.replay?.day && <span className="p-replay">回放 {meta.replay.day.slice(5)}</span>}
        <span className="spacer" />
        {!!meta?.notes?.length && <span className="dim ts-note" title={meta.notes.join('\n')}>聚合单源 · 降级说明</span>}
        <span className="dim mono">{shown.length} 条</span>
      </div>
      <div className="ts-row ts-head" role="row">
        <span>TIME (NY)</span><span>合约</span><span className="r">BID × ASK</span><span className="r">成交价</span><span className="r">张数</span>
        <span className="r">权利金</span><span className="c" title="当前数据源不提供 OPRA 条件码">条件码</span><span className="c">方向</span>
      </div>
      <div className="ts-body" ref={box} onScroll={(e) => setScroll(e.currentTarget.scrollTop)}>
        {empty ? <div className="pnl-empty">{empty}</div> : (
          <div style={{ height: shown.length * ROW_H, position: 'relative' }}>
            {shown.slice(from, to).map((r, i) => <Row key={r.uid} r={r} top={(from + i) * ROW_H} onPick={setContract} />)}
          </div>
        )}
      </div>
    </div>
  );
};
