/**
 * 右侧面板布局（STRIKE LADDER / IV SKEW / GEX BY STRIKE / 信号脉冲）：列宽、子面板高度比例、顺序、所在列、折叠。
 * 纯状态 + localStorage 持久化；React 侧用 useSideLayout 订阅。
 */
import { useEffect, useState } from 'react';

export type PanelId = 'ladder' | 'skew' | 'gex' | 'em' | 'radar';
export const PANEL_IDS: PanelId[] = ['ladder', 'skew', 'gex', 'em', 'radar'];
export const PANEL_TITLES: Record<PanelId, string> = { ladder: 'STRIKE LADDER', skew: 'IV SKEW', gex: 'GEX BY STRIKE', em: '预期波幅 4.2', radar: '信号脉冲' };
export interface Slot { id: PanelId; size: number; collapsed: boolean }
export interface SideLayout { widths: [number, number]; cols: [Slot[], Slot[]] }

export const SIDE_KEY = 'ignition-side-layout';
export const COL_MIN_W = 200;
export const COL_MAX_W = 900;
export const SLOT_MIN_PX = 60;
export const SIDE_DEFAULT: SideLayout = {
  widths: [312, 280],
  cols: [
    [{ id: 'ladder', size: 56, collapsed: false }, { id: 'skew', size: 44, collapsed: false }],
    [{ id: 'gex', size: 38, collapsed: false }, { id: 'em', size: 24, collapsed: false }, { id: 'radar', size: 38, collapsed: false }],
  ],
};

const clone = (l: SideLayout): SideLayout => JSON.parse(JSON.stringify(l)) as SideLayout;
const clampW = (w: number) => Math.round(Math.min(COL_MAX_W, Math.max(COL_MIN_W, w)));

/** 校验：每个面板恰好出现一次，否则回默认。 */
export function normalize(raw: unknown): SideLayout {
  try {
    const o = raw as SideLayout;
    if (!o || !Array.isArray(o.cols) || o.cols.length !== 2 || !Array.isArray(o.widths)) return clone(SIDE_DEFAULT);
    const seen = new Set<PanelId>();
    const cols = o.cols.map((c) => (Array.isArray(c) ? c : []).flatMap((s) => {
      if (!PANEL_IDS.includes(s?.id) || seen.has(s.id)) return [];
      seen.add(s.id);
      const size = Number(s.size);
      return [{ id: s.id, size: Number.isFinite(size) && size > 0 ? size : 50, collapsed: !!s.collapsed }];
    })) as [Slot[], Slot[]];
    // 旧布局缺新面板（如 4.2 预期波幅）：补到「信号脉冲」所在列的前面，不重置用户的自定义布局
    for (const id of PANEL_IDS.filter((x) => !seen.has(x))) {
      if (!['em'].includes(id)) return clone(SIDE_DEFAULT);
      const ci = cols[1].some((x) => x.id === 'radar') ? 1 : 0;
      const at = cols[ci].findIndex((x) => x.id === 'radar');
      cols[ci].splice(at < 0 ? cols[ci].length : at, 0, { id, size: 24, collapsed: false });
      seen.add(id);
    }
    if (seen.size !== PANEL_IDS.length) return clone(SIDE_DEFAULT);
    return { widths: [clampW(Number(o.widths[0]) || 312), clampW(Number(o.widths[1]) || 280)], cols };
  } catch { return clone(SIDE_DEFAULT); }
}

export function loadSide(): SideLayout {
  try { return normalize(JSON.parse(localStorage.getItem(SIDE_KEY) ?? 'null')); } catch { return clone(SIDE_DEFAULT); }
}

let state: SideLayout = loadSide();
const subs = new Set<() => void>();
export const sideLayout = () => state;
export function setSide(next: SideLayout): SideLayout {
  state = next;
  try { localStorage.setItem(SIDE_KEY, JSON.stringify(state)); } catch { /* ignore */ }
  subs.forEach((f) => f());
  return state;
}
export function useSideLayout(): SideLayout {
  const [, tick] = useState(0);
  useEffect(() => { const f = () => tick((n) => n + 1); subs.add(f); return () => { subs.delete(f); }; }, []);
  return state;
}

const find = (l: SideLayout, id: PanelId): [number, number] => {
  for (let c = 0; c < 2; c++) { const i = l.cols[c].findIndex((s) => s.id === id); if (i >= 0) return [c, i]; }
  return [-1, -1];
};

// ---------------- 纯操作（返回新布局）----------------
export function withWidth(l: SideLayout, col: 0 | 1, w: number): SideLayout {
  const n = clone(l); n.widths[col] = clampW(w); return n;
}

/** 拖动第 i 与 i+1 个面板之间的分隔条 dy 像素（totalPx = 两者当前合计高度）。保持两者权重和不变，每个 ≥ SLOT_MIN_PX。 */
export function withSplit(l: SideLayout, col: 0 | 1, i: number, dy: number, totalPx: number): SideLayout {
  const n = clone(l);
  const a = n.cols[col][i], b = n.cols[col][i + 1];
  if (!a || !b || totalPx <= 0) return l;
  const sum = a.size + b.size;
  const aPx = (a.size / sum) * totalPx;
  const nextA = Math.min(totalPx - SLOT_MIN_PX, Math.max(SLOT_MIN_PX, aPx + dy));
  a.size = (nextA / totalPx) * sum;
  b.size = sum - a.size;
  return n;
}

export function withMove(l: SideLayout, id: PanelId, dir: -1 | 1): SideLayout {
  const n = clone(l);
  const [c, i] = find(n, id);
  const j = i + dir;
  if (c < 0 || j < 0 || j >= n.cols[c].length) return l;
  [n.cols[c][i], n.cols[c][j]] = [n.cols[c][j], n.cols[c][i]];
  return n;
}

/** 换到另一列（追加到末尾）。 */
export function withOtherCol(l: SideLayout, id: PanelId): SideLayout {
  const n = clone(l);
  const [c, i] = find(n, id);
  if (c < 0) return l;
  const [s] = n.cols[c].splice(i, 1);
  n.cols[(1 - c) as 0 | 1].push(s);
  return n;
}

export function withCollapse(l: SideLayout, id: PanelId, on?: boolean): SideLayout {
  const n = clone(l);
  const [c, i] = find(n, id);
  if (c < 0) return l;
  n.cols[c][i].collapsed = on ?? !n.cols[c][i].collapsed;
  return n;
}

/** 放大：同列其他面板折叠，自己展开；再次放大（同列其他都已折叠）→ 全部展开。 */
export function withMaximize(l: SideLayout, id: PanelId): SideLayout {
  const n = clone(l);
  const [c] = find(n, id);
  if (c < 0) return l;
  const others = n.cols[c].filter((s) => s.id !== id);
  const already = others.length > 0 && others.every((s) => s.collapsed);
  for (const s of n.cols[c]) s.collapsed = already ? false : s.id !== id;
  return n;
}

export const resetSide = () => setSide(clone(SIDE_DEFAULT));
