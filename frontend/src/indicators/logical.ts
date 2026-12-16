/** 时间（毫秒）→ Vela 逻辑下标：K 线之间按时间插值，最后一根之后按周期外推（Pine xloc.bar_time 的未来时刻）。 */
export function timeToLogical(times: ReadonlyArray<number>, t: number, tfMs: number): number {
  const n = times.length;
  if (!n) return NaN;
  if (t >= times[n - 1]) return n - 1 + (t - times[n - 1]) / tfMs;
  if (t <= times[0]) return (t - times[0]) / tfMs;
  let lo = 0, hi = n - 1;
  while (hi - lo > 1) { const mid = (lo + hi) >> 1; if (times[mid] <= t) lo = mid; else hi = mid; }
  return lo + (t - times[lo]) / (times[hi] - times[lo]);
}
