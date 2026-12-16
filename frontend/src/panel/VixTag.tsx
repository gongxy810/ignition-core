import React, { useEffect, useState } from 'react';
import { liveSocket } from '../services/ws';

/** 顶栏 VIX 实时读数：夜航社 index-price（/v1/stream 同一条连接，0 units），经本地 /ws `quote:VIX` 推送。 */
export function vixFromItem(it: { type?: string; ticker?: string; quote?: Record<string, unknown> }): number | null {
  if (it.type !== 'quote' || it.ticker !== 'VIX') return null;
  const v = Number(it.quote?.last_price);
  return Number.isFinite(v) && v > 0 ? v : null;
}

export const VixTag: React.FC = () => {
  const [v, setV] = useState<{ px: number; prev: number | null } | null>(null);
  useEffect(() => {
    const off = liveSocket.subscribe(['quote:VIX']);
    const offItem = liveSocket.onItem((it) => {
      const px = vixFromItem(it as never);
      if (px !== null) setV((o) => ({ px, prev: o?.px ?? null }));
    });
    return () => { off(); offItem(); };
  }, []);
  const tone = v?.prev == null ? '' : v.px > v.prev ? 'down' : v.px < v.prev ? 'up' : '';
  return (
    <span className="badge vix-tag mono" data-testid="vix" title="VIX（夜航社 index-price 实时推送）">
      VIX <b className={tone}>{v ? v.px.toFixed(2) : '—'}</b>
    </span>
  );
};
