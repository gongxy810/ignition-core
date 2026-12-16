/**
 * 设计 token：深空炭黑主题，对齐 17.jpg（阶段 3 先给图表用；阶段 4 主面板复用同一套）。
 * 底色 #0B0E14 → 面板 #101520；涨 #10B981 / #22C55E；跌 #EF4444 / #F43F5E。
 */
export const workstation = {
  color: {
    page: '#0B0E14',      // 页面 / 图表底色（最深）
    panel: '#0F131C',     // 侧边栏 / 底部面板底色
    panelHi: '#141A26',   // 悬停 / 选中面板
    border: '#1C2333',    // 网格线、分隔
    rule: '#262F42',      // 边框、刻度轴
    fg: '#E2E8F0',        // 主文字
    fgDim: '#94A3B8',     // 次要文字
    fgMute: '#64748B',    // 禁用 / 置灰
    up: '#10B981',        // 涨（K 线、量柱）
    upHi: '#22C55E',      // 涨（强调、数值）
    down: '#EF4444',      // 跌（K 线、量柱）
    downHi: '#F43F5E',    // 跌（强调、数值）
    cyan: '#22D3EE',      // 强调色（选中、链接）
    amber: '#F59E0B',     // 警示
  },
  font: {
    mono: '"JetBrains Mono", ui-monospace, Consolas, monospace',
    sans: 'Inter, "Segoe UI", "Microsoft YaHei", system-ui, sans-serif',
  },
} as const;

/** 量柱用半透明色（与 K 线同色系，不抢主图）。 */
export const volumeColor = { up: '#10B98199', down: '#EF444499' } as const;
