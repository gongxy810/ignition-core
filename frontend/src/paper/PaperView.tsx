import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import './paper.css';

type Config = {
  ticker: string; right: 'AUTO' | 'CALL' | 'PUT'; dte: number; selection: 'delta' | 'price';
  target_delta: number; target_price_min: number; target_price_max: number; budget_per_trade: number;
  sl_pct: number; tp_pct: number; trail_pct: number | null; force_close_et: string;
  fill_mode: 'mid'; max_open_per_ticker: 1; cooldown_s: number; signal_names: string[]; sources: SignalSource[];
};
type SignalSource = 'module5' | 'flow_marker';
type TradeSource = SignalSource | 'manual';
type Trade = {
  id: number; ticker: string; right: string; strike: number; expiry: string; qty: number; cost: number;
  entry_at: number; entry_price: number; mark: number; mark_stale?: boolean; exit_price: number | null;
  closed_at: number | null; exit_reason: string | null; signal: string; source?: TradeSource;
  pnl_usd: number; roi_pct: number; planned_rr: number; realized_r: number;
};
type Stats = {
  trades: number; win_rate_pct: number | null; avg_planned_rr: number | null;
  avg_realized_r: number | null; profit_factor: number | null; gross_profit: number;
  cumulative_pnl_usd: number; cumulative_roi_pct: number | null;
};
type Snapshot = {
  config: Config; enabled: boolean; positions: Trade[]; history: Trade[]; stats: Stats;
  stats_by_source?: Record<TradeSource, Stats>;
};

/** 信号来源：module5 = 模块 5 检测器；flow_marker = 主图流向事件 FLOW_*；manual = 测试单。 */
const SOURCE_LABEL: Record<TradeSource, string> = { module5: '模块 5', flow_marker: '流向事件 FLOW_*', manual: '手动测试' };

const PAGE = 50;
const BASE = (import.meta.env.VITE_API_BASE as string | undefined) ?? '';
const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const et = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'America/New_York', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
const decimal = (n: number | null, suffix = '') => n == null ? '—' : n.toFixed(2) + suffix;

async function request<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(BASE + '/api/paper/' + path, {
    method, signal, headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const result = await response.json().catch(() => null);
    throw Error(typeof result?.detail === 'string' ? result.detail : `请求失败（HTTP ${response.status}）`);
  }
  return response.json();
}

const reasons: Record<string, string> = { manual: '手动', eod: '尾盘强平', sl: '止损', tp: '止盈', trail: '追踪止损' };

function TradeTable({ trades, onClose, busy = false }: { trades: Trade[]; onClose?: (id: number) => void; busy?: boolean }) {
  return <div className="paper-table"><table>
    <thead><tr>{['合约', '开仓 ET', '张数', '成本', '开仓价', onClose ? '现价' : '平仓价',
      '盈亏', '收益率', '计划 R:R', onClose ? '当前 R' : '实际 R', onClose ? '操作' : '平仓 ET / 原因']
      .map(title => <th key={title} scope="col">{title}</th>)}</tr></thead>
    <tbody>{trades.length === 0 ? <tr><td colSpan={11}>暂无记录</td></tr> : trades.map(t =>
      <tr key={t.id}>
        <td>{t.ticker} {t.expiry} {t.strike} {t.right}<small>{t.signal === 'manual_test' ? '手动测试' : t.signal}
          {t.source && t.source !== 'manual' ? ` · ${SOURCE_LABEL[t.source]}` : ''}</small></td>
        <td>{et.format(t.entry_at * 1000)}</td><td>{t.qty}</td><td>{usd.format(t.cost)}</td>
        <td>{decimal(t.entry_price)}</td><td>{decimal(onClose ? t.mark : t.exit_price)}{onClose && t.mark_stale ? ' · 报价过期' : ''}</td>
        <td className={t.pnl_usd >= 0 ? 'paper-positive' : 'paper-negative'}>{usd.format(t.pnl_usd)}</td>
        <td>{decimal(t.roi_pct, '%')}</td><td>{decimal(t.planned_rr, ':1')}</td><td>{decimal(t.realized_r, 'R')}</td>
        <td>{onClose ? <button type="button" disabled={busy} onClick={() => onClose(t.id)}>模拟平仓</button>
          : `${t.closed_at == null ? '—' : et.format(t.closed_at * 1000)} · ${reasons[t.exit_reason ?? ''] ?? '—'}`}</td>
      </tr>)}</tbody>
  </table></div>;
}

export function PaperView({ tickers }: { tickers: string[] }) {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [draft, setDraft] = useState<Config | null>(null);
  const [signals, setSignals] = useState('');
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [loadError, setLoadError] = useState('');
  const [notice, setNotice] = useState('');
  const [page, setPage] = useState(0);
  const [source, setSource] = useState<TradeSource | ''>('');
  const [revision, refresh] = useState(0);

  useEffect(() => {
    let running = false;
    const controller = new AbortController();
    const load = async () => {
      if (running || document.hidden) return;
      running = true;
      try {
        const next = await request<Snapshot>(`state?limit=${PAGE}&offset=${page * PAGE}${source ? `&source=${source}` : ''}`,
          'GET', undefined, controller.signal);
        if (!controller.signal.aborted) { setSnapshot(next); setLoadError(''); }
      } catch (e) {
        if (!controller.signal.aborted) setLoadError(String(e));
      } finally { running = false; }
    };
    void load();
    const timer = window.setInterval(load, 2000);
    document.addEventListener('visibilitychange', load);
    return () => { controller.abort(); window.clearInterval(timer); document.removeEventListener('visibilitychange', load); };
  }, [page, revision, source]);

  useEffect(() => {
    if (!snapshot || dirty) return;
    setDraft(snapshot.config);
    setSignals(snapshot.config.signal_names.join(', '));
  }, [snapshot, dirty]);

  const change = <K extends keyof Config,>(key: K, value: Config[K]) => {
    setDirty(true);
    setDraft(current => current && { ...current, [key]: value });
  };
  const act = async (path: string, method: string, body: unknown, message: string) => {
    setBusy(true); setError(''); setNotice('');
    try {
      const result = await request<Snapshot>(path, method, body);
      if (path === 'config') {
        const names = signals.split(',').map(x => x.trim()).filter(Boolean);
        setSnapshot(old => old && draft ? { ...old, config: { ...draft, signal_names: names } } : old);
        setDirty(false);
      }
      if (path === 'enabled') setSnapshot(old => old && { ...old, enabled: result.enabled });
      refresh(x => x + 1);
      setNotice(message);
    } catch (e) { setError(String(e)); }
    finally { setBusy(false); }
  };
  const save = (e: FormEvent) => {
    e.preventDefault();
    if (draft) void act('config', 'PUT', { ...draft, signal_names: signals.split(',').map(x => x.trim()).filter(Boolean) }, '策略已保存');
  };
  type NumberKey = 'dte' | 'target_delta' | 'target_price_min' | 'target_price_max' | 'budget_per_trade' | 'sl_pct' | 'tp_pct' | 'trail_pct' | 'cooldown_s';
  const num = (key: NumberKey, title: string, min: number, step = 1, max?: number) =>
    <label>{title}<input type="number" min={min} max={max} step={step} required={key !== 'trail_pct'}
      value={draft?.[key] ?? ''} onChange={e => change(key, key === 'trail_pct' && !e.target.value ? null : Number(e.target.value))} /></label>;

  return <main className="paper-page">
    <header><div><h1>Paper Bot</h1><p>模拟期权交易 · 仅使用已有期权链快照</p></div>
      {snapshot && <button type="button" disabled={busy || (dirty && !snapshot.enabled)} onClick={() => void act(
        'enabled', 'PUT', { enabled: !snapshot.enabled }, snapshot.enabled ? '自动开仓已停止，持仓风控继续' : '自动开仓已启动',
      )}>{snapshot.enabled ? '停止自动开仓' : '启动自动开仓'}</button>}
    </header>
    {(error || loadError) && <p role="alert" className="paper-negative">{error || loadError}</p>}
    {notice && <p role="status">{notice}</p>}
    {draft && snapshot ? <>
      <section><h2>策略配置 <small>{snapshot.enabled ? '自动运行中' : '自动开仓已停止'}</small></h2>
        <form onSubmit={save}>
          <fieldset disabled={busy}>
            <label>标的<select value={draft.ticker} onChange={e => change('ticker', e.target.value)}>
              {Array.from(new Set([draft.ticker, ...tickers])).map(t => <option key={t}>{t}</option>)}
            </select></label>
            <label>自动方向<select value={draft.right} onChange={e => change('right', e.target.value as Config['right'])}>
              <option value="AUTO">跟随多空信号</option><option>CALL</option><option>PUT</option></select></label>
            {num('dte', 'DTE（日历日）', 0, 1, 365)}
            <label>选合约方式<select value={draft.selection} onChange={e => change('selection', e.target.value as Config['selection'])}>
              <option value="delta">绝对 Delta</option><option value="price">期权价格区间</option></select></label>
            {draft.selection === 'delta' ? num('target_delta', '目标绝对 Delta', .01, .01, 1)
              : <>{num('target_price_min', '最低价格（美元）', .01, .01)}{num('target_price_max', '最高价格（美元）', .01, .01)}</>}
            {num('budget_per_trade', '单笔预算（美元）', .01, .01)}
            {num('sl_pct', '止损（%）', .01, .01, 99.99)}
            {num('tp_pct', '止盈（%）', .01, .01)}
            {num('trail_pct', '追踪止损（%，留空关闭）', .01, .01, 99.99)}
            {num('cooldown_s', '同信号冷却（秒）', 0, 1, 86400)}
            <label>0DTE 强平（ET）<input type="time" min="09:30" required value={draft.force_close_et}
              onChange={e => change('force_close_et', e.target.value)} /></label>
            <fieldset className="paper-sources"><legend>信号来源</legend>
              {(['module5', 'flow_marker'] as SignalSource[]).map(src => <label key={src}>
                <input type="checkbox" checked={(draft.sources ?? []).includes(src)} onChange={e => change('sources',
                  e.target.checked ? [...(draft.sources ?? []), src] : (draft.sources ?? []).filter(x => x !== src))} />
                {SOURCE_LABEL[src]}</label>)}
            </fieldset>
            <label>信号名称（逗号分隔，FLOW_* 为前缀匹配）<input placeholder="留空接收全部方向信号" value={signals}
              onChange={e => { setDirty(true); setSignals(e.target.value); }} /></label>
          </fieldset>
          <footer><button type="submit" disabled={busy || !dirty}>保存配置</button>
            <button type="button" disabled={busy || dirty} onClick={() => void act('test-order', 'POST', { right: 'CALL' }, '模拟 Call 已开仓')}>测试买入 Call</button>
            <button type="button" disabled={busy || dirty} onClick={() => void act('test-order', 'POST', { right: 'PUT' }, '模拟 Put 已开仓')}>测试买入 Put</button>
          </footer>
        </form>
      </section>
      <section><h2>绩效汇总 <select aria-label="按信号来源筛选" value={source}
        onChange={e => { setPage(0); setSource(e.target.value as TradeSource | ''); }}>
        <option value="">全部来源</option>
        {(Object.keys(SOURCE_LABEL) as TradeSource[]).map(src => <option key={src} value={src}>{SOURCE_LABEL[src]}</option>)}
      </select></h2><dl className="paper-metrics">
        {[['成交笔数', snapshot.stats.trades], ['胜率', decimal(snapshot.stats.win_rate_pct, '%')],
          ['平均计划 R:R', decimal(snapshot.stats.avg_planned_rr, ':1')], ['平均实际 R', decimal(snapshot.stats.avg_realized_r, 'R')],
          ['Profit Factor', snapshot.stats.profit_factor == null && snapshot.stats.gross_profit > 0 ? '∞' : decimal(snapshot.stats.profit_factor)],
          ['累计盈亏', usd.format(snapshot.stats.cumulative_pnl_usd)], ['累计收益率', decimal(snapshot.stats.cumulative_roi_pct, '%')]]
          .map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
        {snapshot.stats_by_source && <div className="paper-table"><table aria-label="按来源对比">
          <thead><tr>{['来源', '笔数', '胜率', '平均实际 R', 'Profit Factor', '累计盈亏'].map(h => <th key={h} scope="col">{h}</th>)}</tr></thead>
          <tbody>{(Object.keys(SOURCE_LABEL) as TradeSource[]).map(src => {
            const st = snapshot.stats_by_source![src];
            return st && <tr key={src}><td>{SOURCE_LABEL[src]}</td><td>{st.trades}</td><td>{decimal(st.win_rate_pct, '%')}</td>
              <td>{decimal(st.avg_realized_r, 'R')}</td>
              <td>{st.profit_factor == null && st.gross_profit > 0 ? '∞' : decimal(st.profit_factor)}</td>
              <td className={st.cumulative_pnl_usd >= 0 ? 'paper-positive' : 'paper-negative'}>{usd.format(st.cumulative_pnl_usd)}</td></tr>;
          })}</tbody></table></div>}
      </section>
      <section><h2>当前持仓</h2><TradeTable trades={snapshot.positions} busy={busy}
        onClose={id => void act('close', 'POST', { trade_id: id }, '模拟持仓已平仓')} /></section>
      <section><h2>历史成交</h2><TradeTable trades={snapshot.history} />
        {snapshot.stats.trades > PAGE && <footer>
          <button type="button" aria-label="历史上一页" disabled={page === 0} onClick={() => setPage(p => p - 1)}>上一页</button>
          <span>第 {page + 1} 页</span>
          <button type="button" aria-label="历史下一页" disabled={(page + 1) * PAGE >= snapshot.stats.trades} onClick={() => setPage(p => p + 1)}>下一页</button>
        </footer>}
      </section>
    </> : !loadError && <p role="status">正在读取模拟账户…</p>}
  </main>;
}
