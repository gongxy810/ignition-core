import { NEG, POS, POS_HI, POS_KNEE, ZERO, diverging, encodeTexture, type HeatFrame } from './model';

/**
 * 热力图 WebGL 渲染：每格一个纹素，着色器内映射发散色盘。
 * 时间轴最近邻（每列是独立截面）；连续场在价格轴上插值，离散行权价块不插值。缺失格透明，露出底层斜纹。
 * 没有 WebGL（或上下文丢失）→ 2D 画布回退，色盘同式。
 */
const VS = 'attribute vec2 p; varying vec2 uv; void main(){ uv = p * 0.5 + 0.5; gl_Position = vec4(p, 0.0, 1.0); }';
const v3 = (c: readonly number[]) => `vec3(${c.map((x) => (x / 255).toFixed(6)).join(',')})`;
const FS = `precision highp float; varying vec2 uv; uniform sampler2D t; uniform vec2 size; uniform float cover; uniform float smoothY;
vec2 at(float r, float c){ vec4 s = texture2D(t, vec2((c + 0.5) / size.x, (r + 0.5) / size.y)); return vec2(s.r * 255.0 / 127.0 - 1.0, s.a); }
void main(){
  float c = floor(uv.x * cover);
  if (c >= size.x) discard;
  float r = uv.y * size.y - 0.5;
  float r0 = clamp(floor(r), 0.0, size.y - 1.0), r1 = min(r0 + 1.0, size.y - 1.0);
  vec2 a = at(floor(clamp(uv.y * size.y, 0.0, size.y - 0.001)), c);
  if (a.y < 0.5) discard;
  float v = a.x;
  if (smoothY > 0.5) v = mix(at(r0, c).x, at(r1, c).x, clamp(r - r0, 0.0, 1.0));
  v = clamp(v, -1.0, 1.0);
  vec3 col = v < 0.0 ? mix(${v3(ZERO)}, ${v3(NEG)}, -v)
    : v < ${POS_KNEE.toFixed(3)} ? mix(${v3(ZERO)}, ${v3(POS)}, v / ${POS_KNEE.toFixed(3)})
    : mix(${v3(POS)}, ${v3(POS_HI)}, (v - ${POS_KNEE.toFixed(3)}) / ${(1 - POS_KNEE).toFixed(3)});
  gl_FragColor = vec4(col, 1.0);
}`;

export interface HeatRenderer { readonly kind: 'webgl' | '2d'; draw(f: HeatFrame | null, smooth: boolean, minutes: number): void; dispose(): void }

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
    let last: [HeatFrame | null, boolean, number] = [null, false, 391];
    const draw = (f: HeatFrame | null, smooth: boolean, minutes: number) => {
      last = [f, smooth, minutes];
      if (gl.isContextLost() || !res) return;
      gl.viewport(0, 0, canvas.width, canvas.height);
      gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT);
      if (!f) return;
      gl.useProgram(res.prog);
      gl.bindTexture(gl.TEXTURE_2D, res.tex);
      gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, 0);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, f.nc, f.n, 0, gl.RGBA, gl.UNSIGNED_BYTE, encodeTexture(f));
      for (const [k, v] of [[gl.TEXTURE_MIN_FILTER, gl.NEAREST], [gl.TEXTURE_MAG_FILTER, gl.NEAREST], [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE]]) gl.texParameteri(gl.TEXTURE_2D, k, v);
      const u = (n: string) => gl.getUniformLocation(res!.prog, n);
      gl.uniform1i(u('t'), 0); gl.uniform2f(u('size'), f.nc, f.n);
      gl.uniform1f(u('cover'), minutes / f.colW); gl.uniform1f(u('smoothY'), smooth ? 1 : 0);
      gl.bindBuffer(gl.ARRAY_BUFFER, res.buf);
      const p = gl.getAttribLocation(res.prog, 'p');
      gl.enableVertexAttribArray(p); gl.vertexAttribPointer(p, 2, gl.FLOAT, false, 0, 0);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    };
    const lost = (e: Event) => e.preventDefault();
    const restored = () => { res = build(gl); draw(...last); };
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
  return {
    kind: '2d', dispose: () => undefined,
    draw: (f, _smooth, minutes) => {
      if (!ctx) return;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      if (!f) return;
      const w = (canvas.width * f.colW) / minutes; const h = canvas.height / f.n;
      for (let r = 0; r < f.n; r++) for (let c = 0; c < f.nc; c++) {
        const v = f.C[r * f.nc + c];
        if (!Number.isFinite(v)) continue;
        ctx.fillStyle = `rgb(${diverging(v).join(',')})`;
        ctx.fillRect(Math.floor(c * w), Math.floor(canvas.height - (r + 1) * h), Math.ceil(w), Math.ceil(h));
      }
    },
  };
}
