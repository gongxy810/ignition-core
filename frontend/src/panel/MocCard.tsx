import React, { useEffect, useRef, useState } from 'react';
import { clampBox, loadBox, saveBox, type Box } from './floatBox';
import { startDrag } from './SideColumn';
import type { MocResp } from './types';
import { DASH, fmtShares, fmtUsdM } from './format';

/**
 * 右下角浮动卡片「SPY · 参考 MOC」（17.jpg 右下）。
 * 总纲 一.4：MOC 没有单独付费数据源 → 保留完整结构，各项干净显示「—」，顶部徽章「无数据源」；不编造、不画删除线。
 * 有数据（status=ok）时按 side / imbalance / groups / summary 填充。
 */
const GROUPS = ['SPX Core (10)', 'DIA / Dow', 'SPY ARCA'];

export const MocCard: React.FC<{ moc: MocResp | null; ticker?: string }> = ({ moc, ticker = 'SPY' }) => {
  const ok = moc?.status === 'ok';
  const side = ok ? moc?.side ?? null : null;
  const sideTxt = side === 'buy' ? '买盘 BUY' : side === 'sell' ? '卖盘 SELL' : ok ? DASH : '无数据源';
  const group = (name: string) => (ok ? moc?.groups?.find((g) => g.name === name) : undefined);
  const summary = ok ? (typeof moc?.summary === 'string' ? moc.summary : moc?.summary?.text) : undefined;
  // 拖拽移动 / 右下角缩放。saved = 用户自定义位置（只在拖动 / 缩放结束时写 localStorage，刷新 / 重载不改它）；
  // 显示时按图表区当前尺寸临时限幅，容器未布局（0 尺寸）时不限幅、更不回写。
  const ref = useRef<HTMLElement>(null);
  const [saved, setSaved] = useState<Box | null>(() => loadBox());
  const [live, setLive] = useState<Box | null>(null);  // 拖动中的临时值
  const [size, setSize] = useState<[number, number]>([0, 0]);
  useEffect(() => {
    const p = ref.current?.parentElement;
    if (!p) return;
    const f = () => setSize([p.clientWidth, p.clientHeight]);
    f();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', f);
      return () => window.removeEventListener('resize', f);
    }
    const ro = new ResizeObserver(f);
    ro.observe(p);
    return () => ro.disconnect();
  }, []);
  const laidOut = size[0] > 0 && size[1] > 0;
  const raw = live ?? saved;
  const box = raw && laidOut ? clampBox(raw, size[0], size[1]) : raw;
  const current = (): Box => {
    const el = ref.current!;
    return box ?? { x: el.offsetLeft, y: el.offsetTop, w: el.offsetWidth, h: el.offsetHeight };
  };
  const drag = (e: React.PointerEvent, cursor: string, f: (b0: Box, dx: number, dy: number) => Box) => {
    const b0 = current();
    let last = b0;
    startDrag(e, cursor, (dx, dy) => {
      const p = ref.current?.parentElement;
      last = clampBox(f(b0, dx, dy), p?.clientWidth || Infinity, p?.clientHeight || Infinity);
      setLive(last);
    }, () => { setSaved(last); setLive(null); saveBox(last); });
  };
  const onMove = (e: React.PointerEvent) => {
    if ((e.target as HTMLElement).closest('button')) return;
    drag(e, 'move', (b0, dx, dy) => ({ ...b0, x: b0.x + dx, y: b0.y + dy }));
  };
  const onResize = (kind: 'se' | 'e' | 's') => (e: React.PointerEvent) => {
    e.stopPropagation();
    drag(e, kind === 'se' ? 'nwse-resize' : kind === 'e' ? 'ew-resize' : 'ns-resize',
      (b0, dx, dy) => ({ ...b0, w: kind === 's' ? b0.w : b0.w + dx, h: kind === 'e' ? b0.h : b0.h + dy }));
  };
  const reset = () => { setSaved(null); setLive(null); saveBox(null); };
  useEffect(() => { const f = () => reset(); window.addEventListener('ignition-moc-reset', f); return () => window.removeEventListener('ignition-moc-reset', f); }, []);
  const style: React.CSSProperties | undefined = box
    ? { left: box.x, top: box.y, width: box.w, height: box.h, right: 'auto', bottom: 'auto' } : undefined;
  return (
    <aside ref={ref} className={`moc-card ${ok ? '' : 'is-empty'} ${box ? 'is-placed' : ''}`} style={style}
      data-testid="moc-card" aria-label="参考 MOC">
      <div className="moc-head" onPointerDown={onMove} onDoubleClick={reset} title="拖动移动；双击恢复默认位置 / 大小">
        <span className="moc-title">{ticker} · 参考 MOC</span>
        <span className={`moc-side ${side ? `side-${side}` : ''}`}>{sideTxt}</span>
        {box && <button type="button" className="moc-reset" title="恢复默认位置 / 大小" onClick={reset}>⟲</button>}
      </div>
      <div className="moc-main">
        <span>{side === 'sell' ? '卖单' : side === 'buy' ? '买单' : '失衡'}</span>
        <span className="mono">{ok ? fmtUsdM(moc?.imbalance_usd) : DASH}</span>
        <span className="mono dim">{ok && moc?.imbalance_shares != null ? `(${fmtShares(moc.imbalance_shares)})` : ''}</span>
      </div>
      <div className="moc-groups">
        {GROUPS.map((g) => {
          const x = group(g);
          return (
            <div className="moc-row" key={g}>
              <span>{g}</span>
              <span className="mono">{x ? fmtUsdM(x.imbalance_usd) : DASH}</span>
            </div>
          );
        })}
      </div>
      <div className="moc-summary">{summary || (ok ? DASH : '无数据源 · 收盘失衡数据未接入')}</div>
      <div className="moc-edge moc-edge-e" onPointerDown={onResize('e')} />
      <div className="moc-edge moc-edge-s" onPointerDown={onResize('s')} />
      <div className="moc-grip" title="拖动缩放" data-testid="moc-grip" onPointerDown={onResize('se')} />
    </aside>
  );
};
