import { useSyncExternalStore } from 'react';

/** Flow Pulse / Liq-Flex 指标的加载状态（指标实例写入，顶栏按钮读取）：loading → ok(n) / error。 */
export type MicroKey = 'pulse' | 'liq';
export interface MicroState { phase: 'idle' | 'loading' | 'ok' | 'error'; count: number; note?: string }
const IDLE: MicroState = { phase: 'idle', count: 0 };
let state: Record<MicroKey, MicroState> = { pulse: IDLE, liq: IDLE };
const subs = new Set<() => void>();

export function setMicroState(k: MicroKey, s: MicroState): void {
  const p = state[k];
  if (p.phase === s.phase && p.count === s.count && p.note === s.note) return;
  state = { ...state, [k]: s };
  subs.forEach((f) => f());
}
export const getMicroState = (): Record<MicroKey, MicroState> => state;
export function useMicroState(): Record<MicroKey, MicroState> {
  return useSyncExternalStore((f) => { subs.add(f); return () => { subs.delete(f); }; }, getMicroState);
}
/** 按钮后缀：开启后才显示；loading「…」/ 有信号「n」/ 无信号「0」/ 失败「!」。 */
export function microSuffix(on: boolean, s: MicroState): { text: string; title: string } {
  if (!on) return { text: '', title: '' };
  if (s.phase === 'loading' || s.phase === 'idle') return { text: '…', title: '加载中' };
  if (s.phase === 'error') return { text: '!', title: s.note ?? '读取失败，10 秒后重试' };
  return s.count > 0 ? { text: String(s.count), title: `${s.count} 个标记` } : { text: '0', title: s.note ?? '0 信号（盘后 / 回放日 / 暂无触发）' };
}
