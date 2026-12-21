import { describe, expect, it } from 'vitest';
import { CLEAN_OFF, defaults } from '../indicators/ictAio/inputs';
import { confScore, confSync, confluence, type Badge, type ConfDims } from '../indicators/ictAio/signals';
import { ceTouched, zone } from '../indicators/ictAio/structures';
import { overlaps, placeOutside, type Rect } from '../indicators/ictAio/avoid';
import { draw, visible, type Payload } from '../indicators/ictAio/render';
import { compute, liveScene } from '../indicators/ictAio/engine';
import { foreignLabels, publishLabels } from '../indicators/labelRegistry';

const bar = (i: number, open = 100, high = 101, low = 99, close = 100) => ({ time: 1797413400 + i * 300, open, high, low, close });
const base: ConfDims = { sweep: true, smt: true, ssmt: false, sync: false, fvg: false, cisd: true };

it('keeps live range references while gating structures and events on the confirmed prefix', () => {
  const bars = Array.from({ length: 20 }, (_, i) => bar(i));
  const req = { ticker: 'SPX', tf: 5, peers: {}, settings: defaults };
  const confirmed = compute({ ...req, bars })!;
  const preview = compute({ ...req, bars: [...bars, bar(20, 110, 115, 109, 114)] })!;
  const live = liveScene(preview, confirmed)!;
  expect(live.bars).toHaveLength(21);
  expect(live.sessions).toBe(preview.sessions);
  for (const key of ['zones', 'cisds', 'sweeps', 'eq', 'events'] as const) {
    expect(live[key]).toBe(confirmed[key]);
  }
});

describe('共振维度对齐 Pine v21.2', () => {
  it('六维各 1 分；Sweep、SMT/SSMT、CISD 为必备项', () => {
    expect(confScore(base)).toBe(3);
    expect(confScore({ ...base, ssmt: true, sync: true, fvg: true })).toBe(6);
    const run = (d: Partial<ConfDims>) => { const out: Badge[] = []; confluence(out, defaults, 1, { ...base, sync: true, fvg: true, ...d }, 5, Array.from({ length: 6 }, (_, i) => bar(i))); return out; };
    expect(run({})).toHaveLength(1);
    expect(run({ sweep: false })).toHaveLength(0);
    expect(run({ cisd: false })).toHaveLength(0);
    expect(run({ smt: false })).toHaveLength(0);
    expect(run({ smt: false, ssmt: true })[0].text).toBe('★多头共振(Sweep+SSMT+CISD+FVG)');
    expect(run({})[0]).toMatchObject({ text: '★多头共振(Sweep+SMT+CISD+FVG)', score: 5 });
    expect(run({})[0].tip).toContain('[5维]');
  });
  it('4H 同开按 18:00 锚点（10:00 / 14:00），另含 09:30–10:10', () => {
    for (const m of [570, 600, 610, 614, 840, 850]) expect(confSync(m, 5), String(m)).toBe(true);
    for (const m of [615, 720, 725, 855]) expect(confSync(m, 5), String(m)).toBe(false);
  });
  it('FVG 维度：M5 及以上缺口回踩 ≥35% 且收盘未穿越；与显示开关无关', () => {
    const z = zone(103, 102, 1, 0, 2, 5, 3);
    expect(ceTouched(z, bar(4, 103, 103.2, 102.6, 103), 4, 3)).toBe(true);
    expect(ceTouched(z, bar(4, 103, 103.2, 102.8, 103), 4, 3)).toBe(false);     // 只回踩 20%
    expect(ceTouched(z, bar(4, 103, 103.2, 101.5, 101.8), 4, 3)).toBe(false);   // 收盘穿越
    expect(ceTouched(zone(103, 102, 1, 0, 2, 3, 3), bar(4, 103, 103.2, 102.6, 103), 4, 3)).toBe(false);   // M3 不计
  });
  it('同向 40 根内只保留更高分；已失效的旧标记不再被覆盖复活', () => {
    const bars = Array.from({ length: 12 }, (_, i) => bar(i)); const out: Badge[] = [];
    confluence(out, defaults, 1, { ...base, fvg: true }, 5, bars); confluence(out, defaults, 1, base, 9, bars);
    expect(out).toHaveLength(1); expect(out[0].score).toBe(4);
    out[0].dead = true; confluence(out, defaults, 1, base, 10, bars);
    expect(out).toHaveLength(2);
  });
});

describe('共振去重：同柱 / 相邻柱 / 实时刷新', () => {
  const bars = Array.from({ length: 40 }, (_, i) => bar(i));
  const full: ConfDims = { ...base, fvg: true };
  it('多空交替入列（同柱多级别 CISD 同时命中）：同向仍只保留 1 条，不再每根追加', () => {
    const out: Badge[] = [];
    for (const i of [30, 31, 32]) { confluence(out, defaults, -1, full, i, bars); confluence(out, defaults, 1, full, i, bars); }   // 末尾永远是对侧
    expect(out.filter((x) => x.dir > 0)).toHaveLength(1);
    expect(out.filter((x) => x.dir < 0)).toHaveLength(1);
  });
  it('同一根 K 线重复触发：同柱同向最多 1 条，保留维度最高的一条', () => {
    const out: Badge[] = [];
    confluence(out, defaults, 1, base, 30, bars);
    confluence(out, defaults, 1, full, 30, bars);
    confluence(out, defaults, 1, base, 30, bars);
    expect(out).toHaveLength(1);
    expect(out[0].score).toBe(4);
  });
  it('大幅跳空后相邻柱反复满足条件：相邻 1–2 根不复用同一波 Sweep 重复打标', () => {
    const gap = Array.from({ length: 40 }, (_, i) => bar(i, i < 20 ? 100 : 110, i < 20 ? 101 : 111, i < 20 ? 99 : 109, i < 20 ? 100 : 110));
    const out: Badge[] = [];
    for (const i of [21, 22, 23]) { confluence(out, defaults, -1, full, i, gap); confluence(out, defaults, 1, full, i, gap); }
    expect(out.filter((x) => x.dir > 0)).toHaveLength(1);
    expect(new Set(out.map((x) => `${x.dir}|${x.i}`)).size).toBe(out.length);
  });
  it('已失效的同向旧标记之后允许重新出现，但仍只有一条存活', () => {
    const out: Badge[] = [];
    confluence(out, defaults, 1, full, 30, bars); out[0].dead = true;
    confluence(out, defaults, -1, full, 31, bars);
    confluence(out, defaults, 1, full, 32, bars); confluence(out, defaults, 1, full, 33, bars);
    expect(out.filter((x) => x.dir > 0 && !x.dead)).toHaveLength(1);
  });
  it('实时刷新幂等：同一批 K 线重复计算（最新柱跳动重算）得到完全相同的标记列表', () => {
    const live = Array.from({ length: 120 }, (_, i) => bar(i, 100 + Math.sin(i / 5) * 3, 102 + Math.sin(i / 5) * 3, 98 + Math.sin(i / 5) * 3, 100 + Math.sin(i / 5) * 3));
    const run = (b: typeof live) => compute({ bars: b, ticker: 'SPX', tf: 5, peers: {}, settings: defaults })!;
    const a = run(live), b = run(live.map((x) => ({ ...x })));
    expect(b.badges).toEqual(a.badges);
    expect(b.dual).toEqual(a.dual);
    const tick = live.map((x, i) => (i === live.length - 1 ? { ...x, close: x.close + 0.3, high: x.high + 0.3 } : x));
    const keys = (r: ReturnType<typeof run>) => r.badges.map((x) => `${x.dir}|${x.i}|${x.kind}`);
    expect(new Set(keys(run(tick))).size).toBe(keys(run(tick)).length);                 // 重算后没有同键重复
  });
});

describe('共振标签避让', () => {
  it('每次顺移 h+6，直到与所有障碍不重叠；放不下返回 null', () => {
    const obs: Rect[] = [{ x: 0, y: 105, w: 200, h: 20 }, { x: 50, y: 128, w: 60, h: 18 }];
    const r = placeOutside(20, 100, 120, 17, 1, obs, 0, 400)!;
    expect(obs.some((o) => overlaps(r, o))).toBe(false);
    expect((r.y - 108) % 23).toBe(0); expect(r.y).toBeGreaterThan(146);
    const up = placeOutside(20, 100, 120, 17, -1, [{ x: 0, y: 70, w: 200, h: 25 }], 0, 400)!;
    expect(up.y + up.h).toBeLessThan(70);
    expect(placeOutside(20, 100, 120, 17, 1, [{ x: 0, y: 0, w: 400, h: 400 }], 0, 400)).toBeNull();
  });
  it('实际绘制：多头在低点下方、空头在高点上方，不压 K 线 / 箱体 / 其他图层标签', () => {
    const bars = Array.from({ length: 60 }, (_, i) => bar(i, 100, 101, 99, 100));
    const scene = { ...compute({ bars, ticker: 'SPX', tf: 5, peers: {}, settings: { ...defaults, hudPosIn: '隐藏' } })!, levels: [], eq: [], smts: [], ssmt: [], sweeps: [], dual: [], cisds: [], zones: [], sessions: [], rr: undefined };
    const b = (dir: number): Badge => ({ i: 30, p: dir > 0 ? 99 : 101, dir, text: dir > 0 ? '★多头共振' : '★空头共振', tip: '', score: 3, kind: 0, invalid: 0 });
    scene.badges = [b(1), b(-1)];
    const key = 'SPX|5|regular'; publishLabels(key, 'lp', [{ time: bars[30].time * 1000, price: 99, text: 'NY AM L', px: 11, font: 'monospace', ax: 'center', ay: 'top' }]);
    expect(foreignLabels(key)).toHaveLength(1);
    const texts: Array<{ t: string; y: number }> = [];
    const g = new Proxy({} as Record<string, unknown>, { get: (o, k) => k === 'measureText' ? (s: string) => ({ width: s.length * 11 }) : k === 'fillText' ? (t: string, _x: number, y: number) => { texts.push({ t, y }); } : k in o ? o[k as string] : () => undefined, set: (o, k, v) => { o[k as string] = v; return true; } });
    const Y = (p: number) => 200 - (p - 100) * 20;
    draw(g as never, { bars: bars.map((x) => ({ ...x, time: x.time * 1000 })), cursor: null, bounds: { top: 0, height: 400 }, scale: {}, coords: { width: 900, logicalToX: (i: number) => i * 12, priceToY: Y } } as never, { scene, times: bars.map((x) => x.time * 1000), key } as unknown as Payload);
    const yUp = texts.find((x) => x.t === '★多头共振')!.y, yDn = texts.find((x) => x.t === '★空头共振')!.y;
    expect(yUp - 8).toBeGreaterThan(Y(99) + 3 + 11);      // 低点下方，且越过 NY AM L 标签
    expect(yDn + 8).toBeLessThan(Y(101));
    publishLabels(key, 'lp', []); expect(foreignLabels(key)).toHaveLength(0);
  });
});

describe('画面开关与底层计算解耦', () => {
  /** 固定种子的随机行情 + 三个走势相近但不同步的对照，足以产生 SMT / Sweep / CISD / EQ。 */
  const series = (n: number) => {
    let seed = 7; const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647 - 0.5;
    let p = 6900, q = 600, w = 250;
    const out = { main: [] as ReturnType<typeof bar>[], QQQ: [] as ReturnType<typeof bar>[], IWM: [] as ReturnType<typeof bar>[] };
    const mk = (i: number, o: number, c: number, v: number) => bar(i, o, Math.max(o, c) + Math.abs(rnd()) * v, Math.min(o, c) - Math.abs(rnd()) * v, c);
    for (let i = 0; i < n; i++) {
      const d = rnd() + Math.sin(i / 17) * 0.25, a = p, b = q, c = w;
      p += d * 9; q += (d * 0.8 + rnd() * 0.5) * 0.8; w += (d * 0.6 + rnd() * 0.8) * 0.35;
      out.main.push(mk(i, a, p, 5)); out.QQQ.push(mk(i, b, q, 0.45)); out.IWM.push(mk(i, c, w, 0.2));
    }
    return out;
  };
  it('SMT / R·EQ / × Sweep / Macro / M5 CISD 全关与全开：共振数量、维度及其他信号逐项相同，只有画面变空', () => {
    const { main, ...peers } = series(1500);
    const put = (v: boolean) => ({ ...defaults, ...Object.fromEntries(CLEAN_OFF.map((k) => [k, v])) });
    const run = (v: boolean) => compute({ bars: main, ticker: 'SPX', tf: 5, peers, settings: put(v) })!;
    const on = run(true), off = run(false);
    expect(on.badges.filter((b) => !b.kind).length).toBeGreaterThan(0);
    expect(off.badges.map((b) => [b.i, b.dir, b.score, b.tip])).toEqual(on.badges.map((b) => [b.i, b.dir, b.score, b.tip]));
    const { settings: _a, ...x } = on, { settings: _b, ...y } = off;
    expect(y).toEqual(x);
    const a = visible(on), b = visible(off);
    for (const k of ['smts', 'eq', 'sweeps'] as const) { expect(a[k].length, k).toBeGreaterThan(0); expect(b[k], k).toHaveLength(0); }
    expect(a.sessions.some((m) => !m.session)).toBe(true); expect(b.sessions.some((m) => !m.session)).toBe(false);
    expect(a.cisds.some((c) => c.tf === 5)).toBe(true); expect(b.cisds.some((c) => c.tf === 5)).toBe(false);
    expect(b.cisds).toEqual(a.cisds.filter((c) => c.tf >= 15));
  });
});
