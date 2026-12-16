/** 浮动卡片（MOC）位置 / 尺寸：相对图表区左上角的像素；持久化到 localStorage（全局共享）。 */
export interface Box { x: number; y: number; w: number; h: number }
export const MOC_BOX_KEY = 'ignition-moc-box';
export const MOC_MIN_W = 200;
export const MOC_MIN_H = 110;

/** 限制在容器内：尺寸不小于最小值、不大于容器；位置保证整卡可见（拖不出视口死角）。 */
export function clampBox(b: Box, cw: number, ch: number, minW = MOC_MIN_W, minH = MOC_MIN_H): Box {
  const w = Math.max(minW, Math.min(b.w, Math.max(minW, cw)));
  const h = Math.max(minH, Math.min(b.h, Math.max(minH, ch)));
  const x = Math.max(0, Math.min(b.x, cw - w));
  const y = Math.max(0, Math.min(b.y, ch - h));
  return { x: Math.round(x), y: Math.round(y), w: Math.round(w), h: Math.round(h) };
}

export function loadBox(key = MOC_BOX_KEY): Box | null {
  try {
    const o = JSON.parse(localStorage.getItem(key) ?? 'null') as Partial<Box> | null;
    if (!o || ![o.x, o.y, o.w, o.h].every((v) => typeof v === 'number' && Number.isFinite(v))) return null;
    return o as Box;
  } catch { return null; }
}
export function saveBox(b: Box | null, key = MOC_BOX_KEY): void {
  try { if (b) localStorage.setItem(key, JSON.stringify(b)); else localStorage.removeItem(key); } catch { /* ignore */ }
}
