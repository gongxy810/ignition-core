import type { StructureResp } from '../panel/types';

/**
 * 规格 1.2 结构点位的主图叠加（可选，默认全关 → 主图默认视图不变）。
 * CW / PW / FLIP / MAG 已有现成徽章，这里只补缺的：VT、VFlip、0DTE 墙、Max Pain、Blind Spots。
 */
export type StructKey = 'VT' | 'VFLIP' | 'W0' | 'MP' | 'BL';
export type StructOpts = Record<StructKey, boolean>;
export const STRUCT_DEFS: ReadonlyArray<{ key: StructKey; label: string; color: string; hint: string }> = [
  { key: 'VT', label: 'Volatility Trigger', color: '#FA903E', hint: '计入波动率随价格联动后的 Gamma 翻转点' },
  { key: 'VFLIP', label: 'VFlip', color: '#FDE68A', hint: '按行权价累加净 GEX 的最低点，与 Zero Gamma 是两个口径' },
  { key: 'W0', label: '0DTE Walls', color: '#81C995', hint: '只用 24 小时内到期合约的 Call / Put Wall' },
  { key: 'MP', label: 'Max Pain', color: '#C4B5FD', hint: '最近到期日的最大痛点，不混合其他到期日' },
  { key: 'BL', label: 'Blind Spots', color: '#DC143C', hint: '关联资产关键点位映射到本标的后的重叠区，编号代表重叠强度' },
];
export const STRUCT_KEY = 'ignition-structure';

export function loadStructOpts(): StructOpts {
  const d: StructOpts = { VT: false, VFLIP: false, W0: false, MP: false, BL: false };
  try {
    const o = JSON.parse(localStorage.getItem(STRUCT_KEY) ?? '{}') as Partial<StructOpts> | null;
    for (const k of Object.keys(d) as StructKey[]) if (o?.[k] === true) d[k] = true;
  } catch { /* 默认全关 */ }
  return d;
}
export const structOpts: StructOpts = loadStructOpts();
export function setStruct(k: StructKey, on: boolean): StructOpts {
  structOpts[k] = on;
  try { localStorage.setItem(STRUCT_KEY, JSON.stringify(structOpts)); } catch { /* ignore */ }
  return { ...structOpts };
}

export const num = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null);

export interface StructLine { key: string; price: number; color: string; double?: boolean; steps?: Array<[number, number | null]> }
export interface StructBand { label: string; price: number; lo: number; hi: number }

/** 要画的横线；没有有效值的项不出现。0DTE 墙有分钟序列时附阶梯点（时刻 ms）。 */
export function structLines(s: StructureResp | null | undefined, o: StructOpts): StructLine[] {
  if (s?.status !== 'ok') return [];
  const out: StructLine[] = [];
  const add = (key: string, v: unknown, color: string, more: Partial<StructLine> = {}) => {
    const price = num(v);
    if (price !== null) out.push({ key, price, color, ...more });
  };
  const steps = (i: 1 | 2) => (s.walls_0dte_series ?? []).map((p) => [p[0] * 1000, num(p[i])] as [number, number | null]);
  if (o.VT) add('VT', s.volatility_trigger?.value, '#FA903E', { double: true });
  if (o.VFLIP) add('VFlip', s.vflip, '#FDE68A');
  if (o.W0) { add('CW0', s.call_wall_0dte, '#81C995', { steps: steps(1) }); add('PW0', s.put_wall_0dte, '#D93025', { steps: steps(2) }); }
  if (o.MP) add('MaxPain', s.max_pain?.nearest?.value, '#C4B5FD');
  return out;
}

/** Blind Spots：±0.05% 价格带。 */
export function structBands(s: StructureResp | null | undefined, o: StructOpts): StructBand[] {
  if (!o.BL) return [];
  return (s?.blind_spots?.levels ?? []).flatMap((b) => {
    const p = num(b.price);
    return p === null ? [] : [{ label: b.label, price: p, lo: p * 0.9995, hi: p * 1.0005 }];
  });
}

/** 菜单里每项的数值文本；没有 → null（显示「—」）。 */
export function structText(k: StructKey, s: StructureResp | null | undefined, f: (v: number) => string): string | null {
  const t = (v: unknown) => { const x = num(v); return x === null ? null : f(x); };
  if (k === 'BL') { const n = s?.blind_spots?.levels?.length ?? 0; return n ? `${n} 个` : null; }
  if (s?.status !== 'ok') return null;
  if (k === 'VT') return t(s.volatility_trigger?.value);
  if (k === 'VFLIP') return t(s.vflip);
  if (k === 'MP') { const m = s.max_pain?.nearest; const v = t(m?.value); return v && m ? `${v} · ${m.expiry.slice(5)}` : null; }
  const c = t(s.call_wall_0dte), p = t(s.put_wall_0dte);
  return c || p ? `${c ?? '—'} / ${p ?? '—'}` : null;
}
