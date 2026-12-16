import { describe, expect, it } from 'vitest';
import { FLOW_MIN_SPAN, flowSpan } from '../indicators/overlays';

describe('HIRO 右轴缩放', () => {
  it('开盘可见 → 区间含 0 基线（单边 / 双边标的一致）', () => {
    expect(flowSpan([-7.8e9, -1e7], [-7.8e9, 0], true)).toEqual([-7.8e9, 0]);
    expect(flowSpan([-0.5e9, 0.4e9], [-0.5e9, 0.4e9], true)).toEqual([-0.5e9, 0.4e9]);
  });
  it('放大到一小段：最小跨度 = 全天的固定比例，小波动不被拉满', () => {
    const [lo, hi] = flowSpan([-7.1, -7.0], [-8, 0], false);
    expect(hi - lo).toBeCloseTo(8 * FLOW_MIN_SPAN);
    expect((hi + lo) / 2).toBeCloseTo(-7.05);
  });
  it('可见段本身够大 → 保持按可见区间缩放；空区间原样返回', () => {
    expect(flowSpan([-6, -2], [-8, 0], false)).toEqual([-6, -2]);
    expect(flowSpan([Infinity, -Infinity], [0, 0], false)).toEqual([Infinity, -Infinity]);
  });
});
