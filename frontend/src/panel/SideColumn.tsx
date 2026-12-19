import React, { useRef } from 'react';
import {
  PANEL_TITLES, setSide, sideLayout, useSideLayout, withCollapse, withMaximize, withMove, withOtherCol, withSplit, withWidth,
  type PanelId,
} from './sideLayout';

/** 指针拖拽：回调拿到相对起点的 dx / dy；结束时恢复光标。 */
export function startDrag(e: React.PointerEvent, cursor: string, onMove: (dx: number, dy: number) => void, onEnd?: () => void): void {
  if (e.button !== 0) return;
  e.preventDefault();
  e.stopPropagation();
  const x0 = e.clientX, y0 = e.clientY;
  const el = e.currentTarget as HTMLElement;
  // 指针捕获 + 捕获阶段监听：拖过 Vela 画布 / 其他面板时事件不会被它们吞掉
  try { el.setPointerCapture(e.pointerId); } catch { /* ignore */ }
  const prev = document.body.style.cursor;
  document.body.style.cursor = cursor;
  document.body.classList.add('is-dragging');
  let raf = 0, dx = 0, dy = 0;
  const move = (ev: PointerEvent) => {
    dx = ev.clientX - x0; dy = ev.clientY - y0;
    if (!raf) raf = requestAnimationFrame(() => { raf = 0; onMove(dx, dy); });
  };
  const up = () => {
    window.removeEventListener('pointermove', move, true);
    window.removeEventListener('pointerup', up, true);
    window.removeEventListener('pointercancel', up, true);
    if (raf) { cancelAnimationFrame(raf); raf = 0; onMove(dx, dy); }
    try { el.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
    document.body.style.cursor = prev;
    document.body.classList.remove('is-dragging');
    onEnd?.();
  };
  window.addEventListener('pointermove', move, true);
  window.addEventListener('pointerup', up, true);
  window.addEventListener('pointercancel', up, true);
}

/**
 * 右侧一列：左缘拖拽改列宽；面板之间横向分隔条改高度比例；每个面板右上角悬浮小工具条
 * （上移 / 下移 / 换列 / 放大 / 折叠）。布局存 localStorage（sideLayout.ts）。
 */
const SideColumnImpl: React.FC<{ col: 0 | 1; render: Record<PanelId, () => React.ReactNode> }> = ({ col, render }) => {
  const l = useSideLayout();
  const slots = l.cols[col];
  const refs = useRef<Record<string, HTMLDivElement | null>>({});
  if (!slots.length) return null;

  const dragWidth = (e: React.PointerEvent) => {
    const w0 = sideLayout().widths[col];
    startDrag(e, 'col-resize', (dx) => setSide(withWidth(sideLayout(), col, w0 - dx)));
  };
  const dragSplit = (e: React.PointerEvent, i: number) => {
    const a = refs.current[slots[i].id], b = refs.current[slots[i + 1].id];
    const total = (a?.offsetHeight ?? 0) + (b?.offsetHeight ?? 0);
    const base = sideLayout();
    startDrag(e, 'row-resize', (_dx, dy) => setSide(withSplit(base, col, i, dy, total)));
  };
  const act = (fn: (x: ReturnType<typeof sideLayout>) => ReturnType<typeof sideLayout>) => setSide(fn(sideLayout()));

  return (
    <aside className={`ws-col col${col + 1}`} style={{ width: l.widths[col] }} data-testid={`side-col${col + 1}`}>
      <div className="col-grip" title="拖动调整侧栏宽度" onPointerDown={dragWidth} />
      {slots.map((s, i) => {
        const next = slots[i + 1];
        return (
          <React.Fragment key={s.id}>
            <div ref={(el) => { refs.current[s.id] = el; }} className={`slot ${s.collapsed ? 'is-collapsed' : ''}`}
              style={s.collapsed ? undefined : { flex: `${s.size} 1 0` }} data-slot={s.id}>
              <div className="slot-tools" role="toolbar" aria-label={`${PANEL_TITLES[s.id]} 布局`}>
                <button type="button" title="上移" disabled={i === 0} onClick={() => act((x) => withMove(x, s.id, -1))}>▲</button>
                <button type="button" title="下移" disabled={i === slots.length - 1} onClick={() => act((x) => withMove(x, s.id, 1))}>▼</button>
                <button type="button" title="移到另一列" onClick={() => act((x) => withOtherCol(x, s.id))}>⇄</button>
                <button type="button" title="放大（折叠同列其他面板；再点恢复）" onClick={() => act((x) => withMaximize(x, s.id))}>⤢</button>
                <button type="button" title={s.collapsed ? '展开' : '折叠'} onClick={() => act((x) => withCollapse(x, s.id))}>{s.collapsed ? '＋' : '－'}</button>
              </div>
              {s.collapsed
                ? <div className="slot-bar" onDoubleClick={() => act((x) => withCollapse(x, s.id, false))}>{PANEL_TITLES[s.id]}</div>
                : render[s.id]()}
            </div>
            {next && !s.collapsed && !next.collapsed && (
              <div className="row-grip" title="拖动调整上下面板高度" onPointerDown={(e) => dragSplit(e, i)} />
            )}
          </React.Fragment>
        );
      })}
    </aside>
  );
};

/** memo：父组件（App）重渲染而本组件 props 未变时跳过。 */
export const SideColumn = React.memo(SideColumnImpl);
