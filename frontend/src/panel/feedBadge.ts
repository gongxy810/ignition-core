import type { FeedHealthResp } from './types';

export interface FeedBadge { tone: 'up' | 'down' | 'warn'; label: string; title: string }

/** 顶栏 Feed 芯片：看门狗重连 / 补洞中 > 连接断开 > 逐笔待补录 > 正常。 */
export function feedBadge(feed: FeedHealthResp | null | undefined): FeedBadge {
  const mm = feed?.moomoo;
  const detail = mm?.detail ?? 'Moomoo OpenD';
  const wd = feed?.watchdog;
  if (wd?.state === 'recovering') {
    const ages = Object.values(wd.channels ?? {})
      .filter((c) => c.status === 'reconnecting' && c.age_s !== null)
      .map((c) => `${c.label} 已 ${Math.round(c.age_s!)} 秒没有新数据`);
    return { tone: 'warn', label: '正在自动重连补洞', title: [wd.message, ...ages, detail].filter(Boolean).join('\n') };
  }
  if (mm?.status !== 'connected') return { tone: 'down', label: 'Feed', title: detail };
  const pending = feed?.orderflow?.write?.rows_pending ?? 0;
  if (pending > 0) return { tone: 'warn', label: 'Feed · 待补录', title: `${pending} 行逐笔待写入数据库（锁释放后自动补录）\n${detail}` };
  return { tone: 'up', label: 'Feed', title: detail };
}
