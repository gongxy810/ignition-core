import { describe, expect, it } from 'vitest';
import { feedBadge } from '../panel/feedBadge';

const mm = { status: 'connected', detail: '订阅 20 个标的（推送）' };

describe('顶栏 Feed 芯片', () => {
  it('看门狗恢复中：明确显示正在自动重连补洞，并列出哪个通道多久没数据', () => {
    const b = feedBadge({
      moomoo: mm,
      watchdog: {
        state: 'recovering', message: '正在自动重连补洞：SPY/QQQ K 线',
        channels: {
          kline_opend: { label: 'SPY/QQQ K 线', status: 'reconnecting', age_s: 95.4, limit_s: 90, fired: 1 },
          flow: { label: '期权逐笔', status: 'ok', age_s: 0.5, limit_s: 60, fired: 0 },
        },
      },
    });
    expect(b.label).toBe('正在自动重连补洞');
    expect(b.tone).toBe('warn');
    expect(b.title).toContain('SPY/QQQ K 线 已 95 秒没有新数据');
    expect(b.title).not.toContain('期权逐笔');
  });

  it('重建连接期间 OpenD 短暂断开，仍以补洞提示为准；否则断开显示红色', () => {
    expect(feedBadge({ moomoo: { status: 'connecting' }, watchdog: { state: 'recovering' } }).tone).toBe('warn');
    expect(feedBadge({ moomoo: { status: 'error', detail: 'x' }, watchdog: { state: 'ok' } })).toEqual({ tone: 'down', label: 'Feed', title: 'x' });
    expect(feedBadge(null).tone).toBe('down');
  });

  it('旧后端没有 watchdog 字段时照常显示；有待补录时提示', () => {
    expect(feedBadge({ moomoo: mm })).toEqual({ tone: 'up', label: 'Feed', title: mm.detail });
    expect(feedBadge({ moomoo: mm, orderflow: { write: { rows_pending: 12 } } }).label).toBe('Feed · 待补录');
  });
});
