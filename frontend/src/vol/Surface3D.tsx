import React, { useEffect, useMemo, useRef, useState } from 'react';
import { IV_RAMP, ivColor, num, pct, project, surfaceMesh, type Slice } from './model';

/** 全局曲面网格（canvas 2D 投影，画家算法）。拖动旋转，双击复位，悬停读最近网格点。 */
const HOME = { yaw: -0.65, pitch: 0.5 };

/** 外部视角预设（Front/Top/Side/Reset）；`n` 每点一次变化，保证重复点击同一按钮也能复位。 */
export interface CamPreset { name: 'front' | 'top' | 'side' | 'reset'; n: number }
const PRESET_CAM: Record<CamPreset['name'], { yaw: number; pitch: number }> = {
  front: { yaw: 0, pitch: 0.12 }, top: { yaw: -0.65, pitch: 1.45 }, side: { yaw: -1.5, pitch: 0.12 }, reset: HOME,
};

export const Surface3D: React.FC<{ slices: Slice[]; w: number; h: number; selected: string | null; preset?: CamPreset | null }> = ({ slices, w, h, selected, preset }) => {
  const cv = useRef<HTMLCanvasElement>(null);
  const [cam, setCam] = useState(HOME);
  useEffect(() => { if (preset) setCam(PRESET_CAM[preset.name]); }, [preset]);
  const [tip, setTip] = useState<{ x: number; y: number; text: string } | null>(null);
  const drag = useRef<{ x: number; y: number; cam: typeof HOME } | null>(null);
  const mesh = useMemo(() => surfaceMesh(slices), [slices]);
  const pts = useMemo(() => {
    if (!mesh) return null;
    const { xs, taus, iv, lo, hi } = mesh; const nx = xs.length; const ny = taus.length;
    return iv.map((row, j) => row.map((v, i) => project((2 * i) / (nx - 1) - 1, (2 * j) / (ny - 1) - 1, (2 * (v - lo)) / (hi - lo || 1) - 1, cam.yaw, cam.pitch, w, h)));
  }, [mesh, cam, w, h]);

  useEffect(() => {
    const el = cv.current; const c = el?.getContext?.('2d');
    if (!el || !c || !mesh || !pts) return;
    const dpr = window.devicePixelRatio || 1;
    el.width = w * dpr; el.height = h * dpr;
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    c.clearRect(0, 0, w, h);
    const { iv, lo, hi, xs, taus } = mesh; const nx = xs.length; const ny = taus.length;
    const P = (x: number, y: number, z: number) => project(x, y, z, cam.yaw, cam.pitch, w, h);
    const line = (a: number[], b: number[]) => { c.beginPath(); c.moveTo(a[0], a[1]); c.lineTo(b[0], b[1]); c.stroke(); };
    c.strokeStyle = 'rgba(148,163,184,0.22)'; c.lineWidth = 1;
    for (const t of [-1, -0.5, 0, 0.5, 1]) { line(P(t, -1, -1), P(t, 1, -1)); line(P(-1, t, -1), P(1, t, -1)); }
    const quads: Array<{ d: number; i: number; j: number; v: number }> = [];
    for (let j = 0; j + 1 < ny; j++) {
      for (let i = 0; i + 1 < nx; i++) {
        quads.push({ i, j, d: (pts[j][i][2] + pts[j][i + 1][2] + pts[j + 1][i][2] + pts[j + 1][i + 1][2]) / 4, v: (iv[j][i] + iv[j][i + 1] + iv[j + 1][i] + iv[j + 1][i + 1]) / 4 });
      }
    }
    quads.sort((a, b) => a.d - b.d);
    c.lineWidth = 0.6; c.strokeStyle = 'rgba(8,11,16,0.55)';
    for (const q of quads) {
      const a = pts[q.j][q.i]; const b = pts[q.j][q.i + 1]; const e = pts[q.j + 1][q.i + 1]; const f = pts[q.j + 1][q.i];
      c.beginPath(); c.moveTo(a[0], a[1]); c.lineTo(b[0], b[1]); c.lineTo(e[0], e[1]); c.lineTo(f[0], f[1]); c.closePath();
      c.fillStyle = ivColor((q.v - lo) / (hi - lo || 1)); c.globalAlpha = 0.92; c.fill(); c.globalAlpha = 1; c.stroke();
    }
    // ATM 标记：平值（d=0）沿期限方向的白色细线，加最近到期日一端的圆环
    const mid = (nx - 1) / 2;
    if (Number.isInteger(mid)) {
      c.strokeStyle = 'rgba(248,250,252,0.85)'; c.lineWidth = 1.2; c.beginPath();
      pts.forEach((row, j) => { const p = row[mid]; if (j) c.lineTo(p[0], p[1]); else c.moveTo(p[0], p[1]); });
      c.stroke();
      const f = pts[0][mid]; c.beginPath(); c.arc(f[0], f[1], 5, 0, Math.PI * 2); c.fillStyle = 'rgba(248,250,252,0.2)'; c.fill(); c.lineWidth = 1.6; c.stroke();
      c.font = '10px "JetBrains Mono", monospace'; c.fillStyle = '#F8FAFC'; c.textAlign = 'left'; c.fillText(`ATM ${pct(iv[0][mid])}`, f[0] + 9, f[1] - 6);
    }
    c.lineWidth = 1;
    c.font = '10px "JetBrains Mono", monospace'; c.fillStyle = '#94A3B8'; c.textAlign = 'center';
    for (const [t, l] of [[-1, '−2.5σ'], [0, '平值'], [1, '+2.5σ']] as const) { const p = P(t, -1.18, -1); c.fillText(l, p[0], p[1] + 4); }
    const ymax = Math.sqrt(taus[ny - 1]); const ymin = Math.sqrt(taus[0]);
    let prev = -9;
    c.textAlign = 'left';
    for (const s of slices) { // 到期日刻度：过密时跳过，选中的用亮色
      const y = (2 * (Math.sqrt(s.tau) - ymin)) / (ymax - ymin || 1) - 1;
      if (y - prev < 0.22) continue;
      prev = y;
      const p = P(1.16, y, -1);
      c.fillStyle = s.expiry === selected ? '#E2E8F0' : '#94A3B8';
      c.fillText(s.expiry.slice(5), p[0], p[1] + 4);
    }
  }, [mesh, pts, cam, w, h, slices, selected]);

  if (!mesh && slices.length === 1) {
    const s = slices[0]; const grid = s.skew.grid;
    const ys = grid.flatMap(p => p.iv == null ? [] : [p.iv]);
    const low = Math.min(...ys); const high = Math.max(...ys);
    const x = (i: number) => 44 + (w - 88) * i / 8;
    const y = (v: number) => 40 + (h - 76) * (high === low ? 0.5 : (high - v) / (high - low));
    let pen = false;
    const path = grid.map((g,i) => { if (g.iv == null) { pen = false; return ''; } const c = `${pen ? 'L' : 'M'}${x(i)},${y(g.iv)}`; pen = true; return c; }).join('');
    return <div data-testid="single-slice"><span className="vl-legend">只有 1 个到期日 · 显示固定 Δ 切片，不外推期限</span>
      <svg width={w} height={h}><path d={path} stroke="#38BDF8" strokeWidth={2} fill="none"/>
        {grid.map((g,i) => g.iv != null && <g key={g.delta}><circle cx={x(i)} cy={y(g.iv)} r={4} fill="#38BDF8"/><text textAnchor="middle" x={x(i)} y={y(g.iv)-10}>{pct(g.iv)}</text>
          <text textAnchor="middle" x={x(i)} y={h-10}>{g.delta === 0 ? 'ATM' : `${Math.round(Math.abs(g.delta)*100)}${g.delta < 0 ? 'P' : 'C'}`}</text></g>)}</svg></div>;
  }
  if (!mesh) return <div className="pnl-empty vl-empty">只有 {slices.length} 个到期日，无法构成曲面（至少需要 2 个）</div>;
  const move = (e: React.PointerEvent<HTMLCanvasElement>) => {
    const r = e.currentTarget.getBoundingClientRect(); const x = e.clientX - r.left; const y = e.clientY - r.top;
    const d = drag.current;
    if (d) {
      setCam({ yaw: d.cam.yaw + (x - d.x) * 0.01, pitch: Math.max(0.05, Math.min(1.45, d.cam.pitch + (y - d.y) * 0.008)) });
      return;
    }
    let best = 400; let bj = -1; let bi = -1;
    pts!.forEach((row, j) => row.forEach((p, i) => { const q = (p[0] - x) ** 2 + (p[1] - y) ** 2; if (q < best) { best = q; bj = j; bi = i; } }));
    if (bj < 0) { setTip(null); return; }
    setTip({ x: Math.min(x + 12, w - 210), y: Math.max(4, y - 30), text: `${num(mesh.taus[bj] * 252, 1)} 交易日 · ${num(mesh.xs[bi], 2, true)}σ · IV ${pct(mesh.iv[bj][bi])}` });
  };
  return (
    <div className="vl-3d" data-testid="surface3d">
      <canvas ref={cv} style={{ width: w, height: h }} onPointerMove={move} onPointerLeave={() => setTip(null)} onDoubleClick={() => setCam(HOME)}
        onPointerDown={(e) => {
          const r = e.currentTarget.getBoundingClientRect();
          drag.current = { x: e.clientX - r.left, y: e.clientY - r.top, cam };
          setTip(null); e.currentTarget.setPointerCapture?.(e.pointerId);
        }}
        onPointerUp={() => { drag.current = null; }} />
      <div className="vl-ramp mono"><span>{pct(mesh.lo)}</span><i style={{ background: IV_RAMP }} /><span>{pct(mesh.hi)}</span></div>
      {tip && <div className="vl-tip mono" style={{ left: tip.x, top: tip.y }}>{tip.text}</div>}
    </div>
  );
};
