/** 强信号（★多头 / ★空头共振、双扫）的 Halo 光晕胶囊：只负责尺寸与 Canvas 2D 绘制，不含任何计算逻辑。
 *  每次绘制都用 save / restore 包裹，shadowBlur 不会泄漏到其他图层。 */
export type HaloKind = 'bull' | 'bear' | 'dual';
export interface HaloStyle { bg: string; border: string; glow: string; text: string; textGlow: string }

export const HALO_STYLES: Record<HaloKind, HaloStyle> = {
  bull: { bg: 'rgba(6, 20, 16, 0.92)', border: '#34D399', glow: 'rgba(16, 185, 129, 0.85)', text: '#A7F3D0', textGlow: 'rgba(52, 211, 153, 0.75)' },
  bear: { bg: 'rgba(24, 8, 14, 0.92)', border: '#FB7185', glow: 'rgba(244, 63, 94, 0.85)', text: '#FFE4E6', textGlow: 'rgba(251, 113, 133, 0.75)' },
  dual: { bg: 'rgba(24, 18, 6, 0.92)', border: '#FBBF24', glow: 'rgba(245, 158, 11, 0.88)', text: '#FEF3C7', textGlow: 'rgba(251, 191, 36, 0.75)' },
};
export const HALO_FONT_PX = 12.5, HALO_RADIUS = 5, HALO_PAD_X = 9, HALO_PAD_Y = 4, HALO_BORDER = 1.25, HALO_BLUR = 14, HALO_TEXT_BLUR = 6, HALO_DOT_R = 2.5;
/** 紧凑档（突破 / 诱导）：同款质感，更小更省地方，2m 密集波段里不易互相撞框。 */
export interface HaloMetrics { font: number; radius: number; padX: number; padY: number; border: number; blur: number; textBlur: number; dot: number }
export const HALO_FULL: HaloMetrics = { font: HALO_FONT_PX, radius: HALO_RADIUS, padX: HALO_PAD_X, padY: HALO_PAD_Y, border: HALO_BORDER, blur: HALO_BLUR, textBlur: HALO_TEXT_BLUR, dot: HALO_DOT_R };
export const HALO_COMPACT: HaloMetrics = { font: 11.5, radius: 4, padX: 7, padY: 3, border: 1.15, blur: 10, textBlur: 5, dot: 2 };
const metric = (compact?: boolean) => (compact ? HALO_COMPACT : HALO_FULL);
export const haloFont = (compact?: boolean) => `700 ${metric(compact).font}px "Microsoft YaHei", sans-serif`;
/** 含 padding 的胶囊宽高（碰撞避让用同一组数）。 */
export const haloSize = (textWidth: number, compact?: boolean) => { const m = metric(compact); return { w: Math.ceil(textWidth) + m.padX * 2, h: Math.ceil(m.font) + m.padY * 2 }; };

function capsulePath(g: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, r: number): void {
  g.beginPath();
  if (typeof g.roundRect === 'function') g.roundRect(x, y, w, h, r);
  else g.rect(x, y, w, h);
}

/** 胶囊：外发光 + 底色 + 边框，再单独画带轻微光晕的文字。 */
export function drawHalo(g: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, txt: string, kind: HaloKind, compact?: boolean): void {
  const st = HALO_STYLES[kind], m = metric(compact);
  g.save();
  capsulePath(g, x, y, w, h, m.radius);
  g.shadowColor = st.glow; g.shadowBlur = m.blur;
  g.fillStyle = st.bg; g.fill();
  g.lineWidth = m.border; g.strokeStyle = st.border; g.setLineDash([]); g.stroke();
  g.restore();
  g.save();
  g.font = haloFont(compact); g.textAlign = 'left'; g.textBaseline = 'middle';
  g.shadowColor = st.textGlow; g.shadowBlur = m.textBlur;
  g.fillStyle = st.text; g.fillText(txt, x + m.padX, y + h / 2 + 0.5);
  g.restore();
}

/** K 线尖端的同色发光小圆点。 */
export function drawHaloAnchor(g: CanvasRenderingContext2D, x: number, y: number, kind: HaloKind, compact?: boolean): void {
  const st = HALO_STYLES[kind];
  g.save();
  g.shadowColor = st.glow; g.shadowBlur = 8;
  g.fillStyle = st.border;
  g.beginPath(); g.arc(x, y, metric(compact).dot, 0, Math.PI * 2); g.fill();
  g.restore();
}
