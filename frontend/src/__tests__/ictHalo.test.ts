import { describe, expect, it } from 'vitest';
import src from '../indicators/ictAio/render.ts?raw';
import { HALO_COMPACT, HALO_STYLES, HALO_PAD_X, HALO_PAD_Y, drawHalo, drawHaloAnchor, haloFont, haloSize } from '../indicators/ictAio/halo';

/** 记录调用与 shadow 赋值的 Canvas 替身；save / restore 配对时还原 shadowBlur，便于检查是否泄漏。 */
function rec() {
  const log: string[] = [], stack: number[] = [];
  const st: Record<string, unknown> = { shadowBlur: 0 };
  const g = new Proxy({}, {
    get: (_t, k: string) => {
      if (k in st) return st[k];
      if (k === 'save') return () => { stack.push(st.shadowBlur as number); log.push('save'); };
      if (k === 'restore') return () => { st.shadowBlur = stack.pop() ?? 0; log.push('restore'); };
      return (...a: unknown[]) => { log.push(`${k}:${JSON.stringify(a)}`); };
    },
    set: (_t, k: string, v) => { st[k] = v; log.push(`set ${k}=${v}`); return true; },
  }) as unknown as CanvasRenderingContext2D;
  return { g, log, st };
}

describe('ICT-AIO · 强信号 Halo 胶囊', () => {
  it('配色与发光参数与规格一致', () => {
    expect(HALO_STYLES.bull).toEqual({ bg: 'rgba(6, 20, 16, 0.92)', border: '#34D399', glow: 'rgba(16, 185, 129, 0.85)', text: '#A7F3D0', textGlow: 'rgba(52, 211, 153, 0.75)' });
    expect(HALO_STYLES.bear).toMatchObject({ bg: 'rgba(24, 8, 14, 0.92)', border: '#FB7185', text: '#FFE4E6' });
    expect(HALO_STYLES.dual).toMatchObject({ bg: 'rgba(24, 18, 6, 0.92)', border: '#FBBF24', glow: 'rgba(245, 158, 11, 0.88)', text: '#FEF3C7' });
    expect(haloFont()).toBe('700 12.5px "Microsoft YaHei", sans-serif');
  });
  it('碰撞尺寸含 padding（左右 9、上下 4）', () => {
    const { w, h } = haloSize(60.2);
    expect(w).toBe(61 + HALO_PAD_X * 2);
    expect(h).toBe(13 + HALO_PAD_Y * 2);
  });
  it('外发光 blur 14、文字光晕 blur 6、边框 1.25；save / restore 配对且不泄漏 shadowBlur', () => {
    const { g, log, st } = rec();
    drawHalo(g, 10, 20, 80, 21, '★多头共振', 'bull');
    expect(log).toContain('set shadowBlur=14');
    expect(log).toContain('set shadowBlur=6');
    expect(log).toContain('set lineWidth=1.25');
    expect(log).toContain('set shadowColor=rgba(16, 185, 129, 0.85)');
    expect(log).toContain('set fillStyle=#A7F3D0');
    expect(log.filter((l) => l === 'save').length).toBe(log.filter((l) => l === 'restore').length);
    expect(st.shadowBlur).toBe(0);
  });
  it('锚点：半径 2.5 的同色发光小圆点，用完还原', () => {
    const { g, log, st } = rec();
    drawHaloAnchor(g, 5, 6, 'dual');
    expect(log.some((l) => l.startsWith('arc:[5,6,2.5'))).toBe(true);
    expect(log).toContain('set fillStyle=#FBBF24');
    expect(st.shadowBlur).toBe(0);
  });

  it('紧凑档：700 11.5px、圆角 4、内边距 7/3、边框 1.15、光晕 10 / 字晕 5、锚点半径 2', () => {
    expect(haloFont(true)).toBe('700 11.5px "Microsoft YaHei", sans-serif');
    expect(HALO_COMPACT).toMatchObject({ radius: 4, padX: 7, padY: 3, border: 1.15, blur: 10, textBlur: 5, dot: 2 });
    const { w, h } = haloSize(40.1, true);
    expect(w).toBe(41 + 14);
    expect(h).toBe(12 + 6);
    expect(h).toBeLessThan(haloSize(40.1).h);
  });
  it.each([['bull', '突破▲', 'rgba(6, 20, 16, 0.92)', '#34D399', '#A7F3D0'], ['bear', '突破▼', 'rgba(24, 8, 14, 0.92)', '#FB7185', '#FFE4E6'],
    ['bull', '诱导▲', 'rgba(6, 20, 16, 0.92)', '#34D399', '#A7F3D0'], ['bear', '诱导▼', 'rgba(24, 8, 14, 0.92)', '#FB7185', '#FFE4E6']] as const)(
    '%s「%s」紧凑 Halo 与共振同色，save / restore 配对不泄漏', (kind, txt, bg, border, fg) => {
      const { g, log, st } = rec();
      drawHalo(g, 10, 20, 50, 18, txt, kind, true);
      expect(log).toContain(`set fillStyle=${bg}`);
      expect(log).toContain(`set strokeStyle=${border}`);
      expect(log).toContain(`set fillStyle=${fg}`);
      expect(log).toContain('set shadowBlur=10');
      expect(log).toContain('set shadowBlur=5');
      expect(log).toContain('set lineWidth=1.15');
      expect(log.filter((l) => l === 'save').length).toBe(log.filter((l) => l === 'restore').length);
      expect(st.shadowBlur).toBe(0);
    });
  it('紧凑锚点半径 2', () => {
    const { g, log } = rec();
    drawHaloAnchor(g, 5, 6, 'bear', true);
    expect(log.some((l) => l.startsWith('arc:[5,6,2,'))).toBe(true);
  });
  it('层级：突破 / 诱导先画（在下）、★共振 / 双扫后画（在上）；占位先给 ★共振', () => {
    expect(src.indexOf('strong.push(o)')).toBeLessThan(src.indexOf('weak.push(o)'));
    expect(src.indexOf('weak.forEach(paint);strong.forEach(paint)')).toBeGreaterThan(src.indexOf('weak.push(o)'));
    expect(src).not.toMatch(/label\([^)]*'突破▲'/);
  });
});
