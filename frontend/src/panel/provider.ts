/**
 * 行情 / 期权链数据源（Moomoo / IBKR / Webull）：表单配置存 localStorage，切换调后端 /api/provider/switch。
 * 夜航社不是可选源（flow / index-price / dealer-gex 仍走夜航社）。
 */
export type ProviderName = 'moomoo' | 'ibkr' | 'webull';
export const PROVIDERS: Array<{ key: ProviderName; label: string }> = [
  { key: 'moomoo', label: 'Moomoo' }, { key: 'ibkr', label: 'IBKR' }, { key: 'webull', label: 'Webull' },
];

export interface ProviderForm {
  moomoo: { host: string; port: string };
  ibkr: { api_url: string; host: string; port: string; client_id: string };
  webull: { api_url: string; app_key: string; token: string };
}
export interface ProviderSaved { active: ProviderName; form: ProviderForm }

export const PROVIDER_KEY = 'ignition-provider';
export const PROVIDER_DEFAULTS: ProviderSaved = {
  active: 'moomoo',
  form: {
    moomoo: { host: '127.0.0.1', port: '11111' },
    ibkr: { api_url: '', host: '127.0.0.1', port: '5000', client_id: '1' },
    webull: { api_url: '', app_key: '', token: '' },
  },
};

const isName = (v: unknown): v is ProviderName => v === 'moomoo' || v === 'ibkr' || v === 'webull';

export function loadProvider(): ProviderSaved {
  const d = structuredClone(PROVIDER_DEFAULTS);
  try {
    const o = JSON.parse(localStorage.getItem(PROVIDER_KEY) ?? '{}') as Partial<ProviderSaved>;
    if (isName(o.active)) d.active = o.active;
    for (const k of Object.keys(d.form) as ProviderName[]) {
      const src = (o.form as Record<string, Record<string, unknown>> | undefined)?.[k] ?? {};
      const dst = d.form[k] as Record<string, string>;
      for (const f of Object.keys(dst)) if (typeof src[f] === 'string') dst[f] = src[f] as string;
    }
  } catch { /* 默认 */ }
  return d;
}

/** 密钥（Webull app_key / token）不落 localStorage：只存地址类字段。 */
export function saveProvider(p: ProviderSaved): void {
  const safe = structuredClone(p);
  safe.form.webull.app_key = '';
  safe.form.webull.token = '';
  try { localStorage.setItem(PROVIDER_KEY, JSON.stringify(safe)); } catch { /* ignore */ }
}

/** 表单 → 后端 config（空的密钥字段不发，避免把后端已配置的密钥清空）。 */
export function toConfig(name: ProviderName, form: ProviderForm): Record<string, string | number> {
  if (name === 'moomoo') return { host: form.moomoo.host.trim(), port: Number(form.moomoo.port) || 11111 };
  if (name === 'ibkr') {
    const f = form.ibkr;
    return { api_url: f.api_url.trim(), host: f.host.trim(), port: Number(f.port) || 5000, client_id: Number(f.client_id) || 1 };
  }
  const w = form.webull;
  const c: Record<string, string> = { api_url: w.api_url.trim() };
  if (w.app_key.trim()) c.app_key = w.app_key.trim();
  if (w.token.trim()) c.token = w.token.trim();
  return c;
}

export interface ProbeResult { ok: boolean; detail: string; provider: string; at: number; latency_ms?: number }
export interface ProviderStatus {
  active: ProviderName; label: string;
  providers: Record<ProviderName, { label: string; config: Record<string, unknown>; probe: ProbeResult | null }>;
  last_switch: { at: number; from: string; to: string; ok: boolean; forced: boolean; detail: string } | null;
  poll: { runs: number; last_ok: number | null; last_error: string | null };
}

async function call<T>(url: string, init?: RequestInit, timeoutMs = 20_000): Promise<T> {
  const ac = new AbortController();
  const id = window.setTimeout(() => ac.abort(), timeoutMs);
  try {
    const r = await fetch(url, { ...init, signal: ac.signal });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error((body as { detail?: string }).detail ?? `HTTP ${r.status}`);
    return body as T;
  } finally { window.clearTimeout(id); }
}

export const fetchProviderStatus = (probe = false) => call<ProviderStatus>(`/api/provider/status${probe ? '?probe=true' : ''}`);
export const probeProvider = (provider: ProviderName) =>
  call<{ probe: ProbeResult; status: ProviderStatus }>('/api/provider/probe', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ provider }) });
export const switchProvider = (provider: ProviderName, form: ProviderForm, force = false) =>
  call<ProviderStatus>('/api/provider/switch', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, config: toConfig(provider, form), force }) });
