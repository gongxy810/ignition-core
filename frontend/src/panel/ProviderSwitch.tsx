import React, { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  PROVIDERS, fetchProviderStatus, loadProvider, probeProvider, saveProvider, switchProvider,
  type ProviderForm, type ProviderName, type ProviderStatus,
} from './provider';

/**
 * 顶栏紧凑数据源切换：徽章显示当前生效源 + 连接状态；点开弹层选 Moomoo / IBKR / Webull、改地址端口、测试连接、切换。
 * 表单存 localStorage（密钥不存）；状态以后端 /api/provider/status 为准。
 */
const FIELDS: Record<ProviderName, Array<{ k: string; label: string; ph: string; secret?: boolean }>> = {
  moomoo: [{ k: 'host', label: 'OpenD 地址', ph: '127.0.0.1' }, { k: 'port', label: '端口', ph: '11111' }],
  ibkr: [
    { k: 'api_url', label: 'API URL（可空）', ph: 'https://127.0.0.1:5000/v1/api' },
    { k: 'host', label: '主机', ph: '127.0.0.1' }, { k: 'port', label: '端口', ph: '5000' },
    { k: 'client_id', label: 'Client ID', ph: '1' },
  ],
  webull: [
    { k: 'api_url', label: '代理地址', ph: 'http://127.0.0.1:8899' },
    { k: 'app_key', label: 'App Key（不存本地）', ph: '留空 = 不改', secret: true },
    { k: 'token', label: 'Token（不存本地）', ph: '留空 = 不改', secret: true },
  ],
};

const ago = (t?: number | null) => (t ? new Date(t * 1000).toLocaleTimeString('en-GB', { hour12: false }) : '—');

export const ProviderSwitch: React.FC = () => {
  const [saved] = useState(loadProvider);
  const [form, setForm] = useState<ProviderForm>(saved.form);
  const [pick, setPick] = useState<ProviderName>(saved.active);
  const [st, setSt] = useState<ProviderStatus | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string>('');
  const box = useRef<HTMLDivElement>(null);
  const pop = useRef<HTMLDivElement>(null);
  const [pos, setPos] = useState<{ left: number; top: number }>({ left: 0, top: 0 });
  const [err, setErr] = useState<string>('');

  const refresh = (probe = false) => fetchProviderStatus(probe)
    .then((x) => { setSt(x); setErr(''); })
    .catch((e: Error) => setErr(`后端状态读取失败（${e.name === 'AbortError' ? '超时' : e.message}）；表单为本地配置，仍可测试 / 切换`));
  // 弹层挂到 body（position: fixed），不受顶栏 .tb-row overflow:hidden 裁切；按徽章位置定位并限制在视口内
  const place = () => {
    const r = box.current?.getBoundingClientRect();
    if (!r) return;
    const W = 320;
    setPos({ left: Math.max(4, Math.min(r.left, window.innerWidth - W - 4)), top: r.bottom + 4 });
  };
  const toggle = () => {
    if (!open) { place(); void refresh(); }
    setOpen(!open);
  };
  useEffect(() => { void refresh(true); const id = window.setInterval(() => void refresh(), 30_000); return () => window.clearInterval(id); }, []);
  useEffect(() => {
    if (!open) return;
    const h = (e: MouseEvent) => {
      const t = e.target as Node;
      if (box.current?.contains(t) || pop.current?.contains(t)) return;
      setOpen(false);
    };
    const k = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    window.addEventListener('resize', place);
    document.addEventListener('mousedown', h);
    document.addEventListener('keydown', k);
    return () => { window.removeEventListener('resize', place); document.removeEventListener('mousedown', h); document.removeEventListener('keydown', k); };
  }, [open]);

  const active = st?.active;
  const probe = active ? st?.providers[active]?.probe : null;
  const ok = probe?.ok === true;
  const setField = (k: string, v: string) => setForm((f) => ({ ...f, [pick]: { ...f[pick], [k]: v } }));

  const run = async (fn: () => Promise<void>) => {
    setBusy(true); setMsg('');
    try { await fn(); } catch (e) { setMsg(`失败：${(e as Error).message}`); } finally { setBusy(false); }
  };
  const doProbe = () => run(async () => {
    const r = await probeProvider(pick);
    setSt(r.status);
    setMsg(`${r.probe.ok ? '✓' : '✗'} ${r.probe.detail}（${r.probe.latency_ms ?? '—'} ms）`);
  });
  const doSwitch = (force = false) => run(async () => {
    saveProvider({ active: pick, form });
    const s = await switchProvider(pick, form, force);
    setSt(s);
    setMsg(s.last_switch?.ok ? `已切换到 ${s.label}：${s.last_switch.detail}` : `${s.last_switch?.detail ?? '未切换'}`);
  });

  return (
    <div className="prov" ref={box}>
      <button type="button" className={`badge ${st ? (ok ? 'tone-up' : 'tone-down') : 'tone-mute'}`} data-testid="provider-badge"
        title={`行情 / 期权链数据源：${st?.label ?? '—'}；${probe?.detail || err || '未探测'}`} onClick={toggle} aria-expanded={open}>
        <i className="dot" />源 {st?.label ?? PROVIDERS.find((p) => p.key === saved.active)?.label ?? 'Moomoo'}
      </button>
      {open && createPortal(
        <div className="prov-pop" data-testid="provider-pop" ref={pop} style={{ left: pos.left, top: pos.top }}>
          {err && <div className="prov-err">{err}</div>}
          <div className="seg hiro-seg" role="group" aria-label="数据源">
            {PROVIDERS.map((p) => (
              <button key={p.key} type="button" className={`chip sm ${pick === p.key ? 'is-active' : ''}`}
                onClick={() => { setPick(p.key); setMsg(''); }}>{p.label}{active === p.key ? ' ●' : ''}</button>
            ))}
          </div>
          <div className="prov-form">
            {FIELDS[pick].map((f) => (
              <label key={f.k}><span>{f.label}</span>
                <input className="mono" type={f.secret ? 'password' : 'text'} placeholder={f.ph} autoComplete="off"
                  value={(form[pick] as Record<string, string>)[f.k] ?? ''} onChange={(e) => setField(f.k, e.target.value)} />
              </label>
            ))}
          </div>
          <div className="prov-act">
            <button type="button" className="chip sm" disabled={busy} onClick={() => void doProbe()}>测试连接</button>
            <button type="button" className="chip sm is-active" disabled={busy} onClick={() => void doSwitch(false)}>保存并切换</button>
            <button type="button" className="chip sm" disabled={busy} title="探测失败也强制切换（该源随后显示 unavailable）"
              onClick={() => void doSwitch(true)}>强制切换</button>
          </div>
          <div className="prov-st mono">
            <div>生效：<b className={ok ? 'up' : 'down'}>{st?.label ?? '—'}</b> · {probe ? `${probe.ok ? '已连接' : '未连接'} · ${probe.detail}` : '未探测'}</div>
            <div>最近切换：{st?.last_switch ? `${ago(st.last_switch.at)} ${st.last_switch.from}→${st.last_switch.to} ${st.last_switch.ok ? '成功' : '未切换'}${st.last_switch.forced ? '（强制）' : ''}` : '—'}</div>
            {active && active !== 'moomoo' && <div>轮询：{st?.poll.runs ?? 0} 次 · 最近 {ago(st?.poll.last_ok)}{st?.poll.last_error ? ` · ${st.poll.last_error}` : ''}</div>}
            {msg && <div className="prov-msg">{msg}</div>}
            <div className="dim">夜航社仅负责 flow / SPX·VIX 指数 / dealer-gex，不参与期权链</div>
          </div>
        </div>,
        document.body,
      )}
    </div>
  );
};
