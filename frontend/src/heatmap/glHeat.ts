import { NEG, POS, POS_HI, POS_KNEE, TRACE_GAMMA, TRACE_NEG, TRACE_POS, TRACE_STOPS, ZERO, encodeColumn, encodeTexture, paletteColor, priceRange, type HeatFrame, type Palette } from './model';

/**
 * 热力图 WebGL 渲染：每格一个纹素，着色器内映射发散色盘。
 * 时间轴最近邻（每列是独立截面）；连续场在价格轴上插值，离散行权价块不插值。缺失格透明，露出底层斜纹。
 * 没有 WebGL（或上下文丢失）→ 2D 画布回退，色盘同式。
 */
const VS = 'attribute vec2 p; varying vec2 uv; void main(){ uv = p * 0.5 + 0.5; gl_Position = vec4(p, 0.0, 1.0); }';
const v3 = (c: readonly number[]) => `vec3(${c.map((x) => (x / 255).toFixed(6)).join(',')})`;
const f1 = (x: number) => x.toFixed(4);
/** 分段线性色标 → GLSL：u ∈ [0,1] 落在 TRACE_STOPS 的哪一段就在相邻两色之间 mix。 */
const rampGlsl = (name: string, cs: readonly (readonly number[])[]) => {
  const segs = TRACE_STOPS.slice(0, -1).map((s0, k) => {
    const s1 = TRACE_STOPS[k + 1];
    return `if (u < ${f1(s1)}) return mix(${v3(cs[k])}, ${v3(cs[k + 1])}, (u - ${f1(s0)}) / ${f1(s1 - s0)});`;
  });
  return `vec3 ${name}(float u){ ${segs.join(' ')} return ${v3(cs[cs.length - 1])}; }`;
};
// 纹理用 LINEAR / NEAREST（由 draw 设置）：R = 量化值，A = 该格有无数据（线性插值后 < 0.5 视为无数据）
const FS = `precision highp float; varying vec2 uv; uniform sampler2D t; uniform vec2 size; uniform float cover; uniform float trace; uniform vec2 yrange;
${rampGlsl('rampPos', TRACE_POS)}
${rampGlsl('rampNeg', TRACE_NEG)}
void main(){
  float px = uv.x * cover;
  if (px >= size.x) discard;
  float py = mix(yrange.x, yrange.y, uv.y);
  if (py < 0.0 || py > 1.0) discard;
  vec4 s = texture2D(t, vec2(px / size.x, py));
  if (s.a < 0.5) discard;
  float v = clamp(s.r * 255.0 / 127.0 - 1.0, -1.0, 1.0);
  vec3 col;
  if (trace > 0.5) {
    float u = pow(abs(v), ${TRACE_GAMMA.toFixed(2)});
    col = v < 0.0 ? rampNeg(u) : rampPos(u);
  } else {
    col = v < 0.0 ? mix(${v3(ZERO)}, ${v3(NEG)}, -v)
      : v < ${POS_KNEE.toFixed(3)} ? mix(${v3(ZERO)}, ${v3(POS)}, v / ${POS_KNEE.toFixed(3)})
      : mix(${v3(POS)}, ${v3(POS_HI)}, (v - ${POS_KNEE.toFixed(3)}) / ${(1 - POS_KNEE).toFixed(3)});
  }
  gl_FragColor = vec4(col, 1.0);
}`;

export interface HeatRenderer { readonly kind: 'webgl' | '2d'; draw(f: HeatFrame | null, smooth: boolean, minutes: number, palette?: Palette, range?: [number, number]): void; dispose(): void }

function build(gl: WebGLRenderingContext): { prog: WebGLProgram; tex: WebGLTexture; buf: WebGLBuffer } | null {
  const sh = (type: number, src: string) => {
    const s = gl.createShader(type)!;
    gl.shaderSource(s, src); gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) { console.warn('热力图着色器编译失败', gl.getShaderInfoLog(s)); return null; }
    return s;
  };
  const a = sh(gl.VERTEX_SHADER, VS); const b = sh(gl.FRAGMENT_SHADER, FS);
  const prog = gl.createProgram(); const tex = gl.createTexture(); const buf = gl.createBuffer();
  if (!a || !b || !prog || !tex || !buf) return null;
  gl.attachShader(prog, a); gl.attachShader(prog, b); gl.linkProgram(prog);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) return null;
  gl.bindBuffer(gl.ARRAY_BUFFER, buf);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
  return { prog, tex, buf };
}

export function createHeatRenderer(canvas: HTMLCanvasElement): HeatRenderer {
  const gl = (() => { try { return canvas.getContext('webgl', { alpha: true, antialias: false, premultipliedAlpha: true, preserveDrawingBuffer: true }); } catch { return null; } })();
  let res = gl ? build(gl) : null;
  if (gl && res) {
    let last: [HeatFrame | null, boolean, number, Palette, [number, number] | undefined] = [null, false, 391, 'trace', undefined];
    // 已上传到纹理的那份数据：同一份矩阵（C 数组同一引用、尺寸相同）只补传 rev 变化的列（texSubImage2D），否则整张重传
    let up: { C: Float32Array; n: number; nc: number; rev: Uint32Array } | null = null;
    const draw = (f: HeatFrame | null, smooth: boolean, minutes: number, palette: Palette = 'trace', range?: [number, number]) => {
      last = [f, smooth, minutes, palette, range];
      if (gl.isContextLost() || !res) return;
      gl.viewport(0, 0, canvas.width, canvas.height);
      gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT);
      if (!f) return;
      gl.useProgram(res.prog);
      gl.bindTexture(gl.TEXTURE_2D, res.tex);
      gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, 0);
      if (up && up.C === f.C && up.n === f.n && up.nc === f.nc) {
        for (let c = 0; c < f.nc; c++) {
          if (up.rev[c] === f.rev[c]) continue;
          gl.texSubImage2D(gl.TEXTURE_2D, 0, c, 0, 1, f.n, gl.RGBA, gl.UNSIGNED_BYTE, encodeColumn(f, c));
          up.rev[c] = f.rev[c];
        }
      } else {
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, f.nc, f.n, 0, gl.RGBA, gl.UNSIGNED_BYTE, encodeTexture(f));
        up = { C: f.C, n: f.n, nc: f.nc, rev: f.rev.slice() };
      }
      // 连续场：LINEAR（时间 / 价格两个方向平滑，消除竖向条纹）；离散行权价块：NEAREST（不插值）
      const filter = smooth ? gl.LINEAR : gl.NEAREST;
      for (const [k, v] of [[gl.TEXTURE_MIN_FILTER, filter], [gl.TEXTURE_MAG_FILTER, filter], [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE]]) gl.texParameteri(gl.TEXTURE_2D, k, v);
      const u = (n: string) => gl.getUniformLocation(res!.prog, n);
      const full = priceRange(f), view = range ?? full;
      gl.uniform2f(u('yrange'), (view[0] - full[0]) / (full[1] - full[0]), (view[1] - full[0]) / (full[1] - full[0]));
      gl.uniform1i(u('t'), 0); gl.uniform2f(u('size'), f.nc, f.n);
      gl.uniform1f(u('cover'), minutes / f.colW); gl.uniform1f(u('trace'), palette === 'trace' ? 1 : 0);
      gl.bindBuffer(gl.ARRAY_BUFFER, res.buf);
      const p = gl.getAttribLocation(res.prog, 'p');
      gl.enableVertexAttribArray(p); gl.vertexAttribPointer(p, 2, gl.FLOAT, false, 0, 0);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    };
    const lost = (e: Event) => e.preventDefault();
    const restored = () => { res = build(gl); up = null; draw(...last); };
    canvas.addEventListener('webglcontextlost', lost);
    canvas.addEventListener('webglcontextrestored', restored);
    return {
      kind: 'webgl', draw,
      dispose: () => {
        canvas.removeEventListener('webglcontextlost', lost); canvas.removeEventListener('webglcontextrestored', restored);
        if (res) { gl.deleteTexture(res.tex); gl.deleteBuffer(res.buf); gl.deleteProgram(res.prog); }
      },
    };
  }
  const ctx = gl ? null : canvas.getContext('2d');
  let seen: { C: Float32Array; n: number; nc: number; rev: Uint32Array; w: number; h: number; minutes: number; palette: Palette; lo: number; hi: number } | null = null;
  return {
    kind: '2d', dispose: () => undefined,
    draw: (f, _smooth, minutes, palette = 'trace', range) => {
      if (!ctx) return;
      if (!f) { ctx.clearRect(0, 0, canvas.width, canvas.height); seen = null; return; }
      const full = priceRange(f), view = range ?? full;
      const w = (canvas.width * f.colW) / minutes; const h = canvas.height * f.step / (view[1] - view[0]);
      // 同一份矩阵、画布尺寸未变：只清除并重画 rev 变化的列
      const same = seen && seen.C === f.C && seen.n === f.n && seen.nc === f.nc && seen.w === canvas.width && seen.h === canvas.height && seen.minutes === minutes && seen.palette === palette && seen.lo === view[0] && seen.hi === view[1];
      const cols: number[] = [];
      for (let c = 0; c < f.nc; c++) if (!same || seen!.rev[c] !== f.rev[c]) cols.push(c);
      if (!same) ctx.clearRect(0, 0, canvas.width, canvas.height);
      for (const c of cols) {
        if (same) ctx.clearRect(Math.floor(c * w), 0, Math.ceil(w), canvas.height);
        for (let r = 0; r < f.n; r++) {
          const v = f.C[r * f.nc + c];
          if (!Number.isFinite(v)) continue;
          ctx.fillStyle = `rgb(${paletteColor(v, palette).join(',')})`;
          ctx.fillRect(Math.floor(c * w), Math.floor(canvas.height * (view[1] - (f.lo + (r + .5) * f.step)) / (view[1] - view[0])), Math.ceil(w), Math.ceil(h));
        }
      }
      seen = { C: f.C, n: f.n, nc: f.nc, rev: f.rev.slice(), w: canvas.width, h: canvas.height, minutes, palette, lo: view[0], hi: view[1] };
    },
  };
}
