import { registerNativeIndicator } from '@luxalgo/vela/plugin';
import type { NativeIndicatorContext, InputSchema } from '@luxalgo/vela/plugin';
export { timeToLogical } from './logical';

/**
 * ICT 指标的 Vela 注册：
 * - ignition_ict_lp：Liquidity Paradigm。来源许可不明，公开仓库不含其实现；本地存在 ./lpPlugin.ts 时才会被注册并默认加载。
 * - ignition_ict_nwog / _smt / _fvg：占位指标，注册但禁用（isSupported = false）。
 */

export const ICT_LP_TYPE = 'ignition_ict_lp';
export const ICT_T_TYPES = ['ignition_ict_nwog', 'ignition_ict_smt', 'ignition_ict_fvg'] as const;
export const ICT_TYPES = [ICT_LP_TYPE, ...ICT_T_TYPES];

// 可选插件：文件不存在时 glob 为空对象，类型检查与构建都不受影响。
const lpMods = import.meta.glob<{ registerLp: () => void }>('./lpPlugin.ts', { eager: true });
const lpRegister = Object.values(lpMods)[0]?.registerLp;
/** Liquidity Paradigm 是否可用（决定是否加入默认指标列表）。 */
export const LP_AVAILABLE = typeof lpRegister === 'function';

// ---------------------------------------------------------------- T1–T3（禁用占位）

const T_INFO: Record<(typeof ICT_T_TYPES)[number], string> = {
  ignition_ict_nwog: 'NWOG / NDOG [T1]',
  ignition_ict_smt: 'SMT [T2]',
  ignition_ict_fvg: 'HTF FVG / iFVG / VIB [T3]',
};
function disabledIndicator() {
  let ctx: NativeIndicatorContext | null = null;
  return {
    start(c: NativeIndicatorContext) { ctx = c; c.emit({}); },
    onBars() {}, onViewport() {}, setInputs() {}, suspend() {}, resume() {},
    stop() { ctx?.pushData(undefined); ctx = null; },
  };
}

let registered = false;
/** 建图之前调用一次。 */
export function registerIctIndicators(): void {
  if (registered) return;
  registered = true;
  lpRegister?.();
  for (const type of ICT_T_TYPES) {
    const tip: InputSchema = { key: 'pending', title: '等默认值截图', type: 'bool', defval: false, tooltip: '说明没写默认值：等用户发 TradingView 设置面板截图后启用（docs/source/ict 第 5 节）' };
    registerNativeIndicator({
      type,
      title: `${T_INFO[type]}（等默认值截图）`,
      paneHint: 'price',
      overlay: true,
      inputsSchema: () => [tip],
      defaultInputs: () => ({ pending: false }),
      create: disabledIndicator,
      isSupported: () => false,
    });
  }
}
