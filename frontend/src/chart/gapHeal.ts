/**
 * 断档自愈：相邻两个时间点（美东墙钟秒）间隔超过 maxGapSec，且落在同一交易日 09:30–16:00 内 → 视为缺口，
 * 调一次历史补拉；同一缺口最多补拉 MAX_TRIES 次、两次至少间隔 RETRY_MS（后端回补可能还在进行）。
 * 只决定「何时补拉」，不改数据；画线是否断开由叠加层按同样的阈值处理。
 */

export const GAP_SEC = 120;
const MAX_TRIES = 2;
const RETRY_MS = 60_000;

const RTH_OPEN = 9 * 3600 + 30 * 60, RTH_CLOSE = 16 * 3600;

/** 全部缺口 [前一点, 后一点]（墙钟秒，升序输入）。跨日与常规时段外不算。 */
export function gapsOf(times: ReadonlyArray<number>, maxGapSec = GAP_SEC): Array<[number, number]> {
  const out: Array<[number, number]> = [];
  for (let i = 1; i < times.length; i++) {
    const a = times[i - 1], b = times[i];
    if (b - a <= maxGapSec) continue;
    const day = Math.floor(a / 86400);
    if (Math.floor(b / 86400) !== day) continue;
    const sod = (t: number) => t - day * 86400;
    if (sod(b) <= RTH_OPEN || sod(a) >= RTH_CLOSE) continue;
    out.push([a, b]);
  }
  return out;
}

export const firstGap = (times: ReadonlyArray<number>, maxGapSec = GAP_SEC): [number, number] | null =>
  gapsOf(times, maxGapSec)[0] ?? null;

/** 每个缺口的补拉次数 / 上次时间；key 由调用方区分（标的 + 数据种类）。 */
export class GapHealer {
  private tried = new Map<string, { n: number; at: number }>();
  constructor(private now: () => number = () => Date.now()) {}

  /** 有该补的缺口 → 登记并返回 true（调用方随即补拉一次）。 */
  shouldHeal(key: string, times: ReadonlyArray<number>, maxGapSec = GAP_SEC): boolean {
    const now = this.now();
    for (const [a] of gapsOf(times, maxGapSec)) {
      const k = `${key}:${a}`;
      const t = this.tried.get(k);
      if (t && (t.n >= MAX_TRIES || now - t.at < RETRY_MS)) continue;
      this.tried.set(k, { n: (t?.n ?? 0) + 1, at: now });
      return true;
    }
    return false;
  }
}

export const gapHealer = new GapHealer();
