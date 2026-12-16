import { createTheme, registerTheme } from '@luxalgo/vela';
import { workstation } from '../styles/tokens';

/**
 * 主图的 Vela 主题：以 Vela dark 为底，底色 / 网格 / 文字 / 涨跌色取自 styles/tokens（17.jpg 深空炭黑）。
 * 注册成「Ignition」，在图表设置 → Canvas → Theme 里与内置 Dark / Light 并列。
 */
const c = workstation.color;

export const IGNITION_THEME = createTheme({
  base: 'dark',
  colors: {
    background: c.page,
    text: c.fg,
    grid: c.border,
    border: c.rule,
    up: c.up,
    down: c.down,
    accent: c.cyan,
  },
});

let done = false;
export function registerIgnitionTheme(): void {
  if (done) return;
  done = true;
  registerTheme({ id: 'ignition', label: 'Ignition', theme: IGNITION_THEME });
}
