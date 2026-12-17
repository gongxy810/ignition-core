/** 跨图层标签登记：各指标画在各自的画布上，互相看不到对方的标签。这里按「标的|周期|时段」登记数据坐标的标签，
 *  需要避让的图层用自己的坐标换算成像素框（平移 / 缩放后不会过期）。 */
export interface ForeignLabel { time: number; price: number; text: string; px: number; font: string; ax: 'left' | 'center' | 'right'; ay: 'top' | 'middle' | 'bottom' }
const store = new Map<string, Map<string, ForeignLabel[]>>();
export function publishLabels(key: string, layer: string, labels: ForeignLabel[]): void {
  const m = store.get(key) ?? new Map<string, ForeignLabel[]>();
  if (labels.length) m.set(layer, labels); else m.delete(layer);
  if (m.size) store.set(key, m); else store.delete(key);
}
export const foreignLabels = (key: string | undefined): ForeignLabel[] => (key ? [...(store.get(key)?.values() ?? [])].flat() : []);
