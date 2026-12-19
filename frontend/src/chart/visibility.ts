/**
 * 主图视图是否可见（App 切到热力图 / Flow / Vol 等页时为 false）。
 * 主图保持挂载不重建，但隐藏期间：叠加层不重算、副图指标不轮询、面板 WS 订阅暂停；切回时立即补算 / 补拉一次。
 */
type Fn = (visible: boolean) => void;
let visible = true;
const subs = new Set<Fn>();

export const chartVisible = (): boolean => visible;

export function setChartVisible(v: boolean): void {
  if (v === visible) return;
  visible = v;
  subs.forEach((f) => { try { f(v); } catch (e) { console.warn('chart visibility listener', e); } });
}

export function onChartVisible(fn: Fn): () => void {
  subs.add(fn);
  return () => { subs.delete(fn); };
}
