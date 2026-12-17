/** API client for Solo AI Risk Desk (/api/v1/risk). */

const BASE = '/api/v1/risk';
const UNSAFE_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

function getCookie(name) {
  const prefix = `${name}=`;
  const parts = document.cookie ? document.cookie.split(';') : [];
  for (const part of parts) {
    const trimmed = part.trim();
    if (trimmed.startsWith(prefix)) {
      return decodeURIComponent(trimmed.slice(prefix.length));
    }
  }
  return '';
}

export async function apiFetch(path, options = {}) {
  const method = String(options.method || 'GET').toUpperCase();
  const extraHeaders = {};
  if (UNSAFE_METHODS.has(method)) {
    const csrf = getCookie('solo_risk_csrf');
    if (csrf) extraHeaders['X-CSRF-Token'] = csrf;
  }
  const resp = await fetch(`${BASE}${path}`, {
    credentials: 'same-origin',
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...extraHeaders,
      ...(options.headers || {}),
    },
  });

  if (resp.status === 401 || resp.status === 403) {
    if (resp.status === 401) window.dispatchEvent(new CustomEvent('risk-auth-required'));
    throw new Error(resp.status === 401 ? '需要登录总控台' : 'CSRF 或权限校验失败，请重新登录');
  }
  if (!resp.ok) {
    let msg = `请求失败 (${resp.status})`;
    try {
      const err = await resp.json();
      if (err.detail) msg = err.detail;
    } catch (_) {
      // ignore json parse failure
    }
    throw new Error(msg);
  }
  return resp.json();
}

export const RiskApi = {
  authStatus: () => apiFetch('/auth/status'),
  login: (password) => apiFetch('/auth/login', { method: 'POST', body: JSON.stringify({ password }) }),
  logout: () => apiFetch('/auth/logout', { method: 'POST' }),

  getWatchlist: () => apiFetch('/watchlist'),
  addWatchlist: (data) => apiFetch('/watchlist', { method: 'POST', body: JSON.stringify(data) }),
  updateWatchlist: (symbol, data) => apiFetch(`/watchlist/${encodeURIComponent(symbol)}`, { method: 'PATCH', body: JSON.stringify(data) }),
  deleteWatchlist: (symbol) => apiFetch(`/watchlist/${encodeURIComponent(symbol)}`, { method: 'DELETE' }),

  runRadar: (payload = {}) => apiFetch('/radar/run', { method: 'POST', body: JSON.stringify(payload) }),
  fetchFeed: (payload) => apiFetch('/feeds/fetch', { method: 'POST', body: JSON.stringify(payload) }),
  runDeepDive: (payload) => apiFetch('/deep-dive/run', { method: 'POST', body: JSON.stringify(payload) }),
  runAllDeepDive: () => apiFetch('/watchlist/deep-dive-all', { method: 'POST' }),

  getRuns: (limit = 20, mode = '') => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (mode) params.set('mode', mode);
    return apiFetch(`/runs?${params.toString()}`);
  },
  getRun: (runId) => apiFetch(`/runs/${encodeURIComponent(runId)}`),
  confirmDispatch: (runId, payload) =>
    apiFetch(`/runs/${encodeURIComponent(runId)}/confirm-dispatch`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  deleteRun: (runId) => apiFetch(`/runs/${encodeURIComponent(runId)}`, { method: 'DELETE' }),
  batchDeleteRuns: (run_ids) => apiFetch('/runs/batch-delete', { method: 'POST', body: JSON.stringify({ run_ids }) }),

  getPendingCards: () => apiFetch('/cards/pending'),
  getCard: (cardId) => apiFetch(`/cards/${encodeURIComponent(cardId)}`),
  submitDecision: (cardId, decision, notes, extra = {}) =>
    apiFetch(`/cards/${encodeURIComponent(cardId)}/decision`, {
      method: 'POST',
      body: JSON.stringify({
        decision,
        notes,
        ...(extra.override_reason_code ? { override_reason_code: extra.override_reason_code } : {}),
        ...(extra.invalidation_plan ? { invalidation_plan: extra.invalidation_plan } : {}),
        ...(extra.position_size_pct !== undefined && extra.position_size_pct !== null && extra.position_size_pct !== ''
          ? { position_size_pct: Number(extra.position_size_pct) }
          : {}),
      }),
    }),

  getArchive: () => apiFetch('/archive'),
  runBacktest: (payload = {}) => apiFetch('/backtest/run', { method: 'POST', body: JSON.stringify(payload) }),
  getLatestBacktest: () => apiFetch('/backtest/latest'),
  getLessons: () => apiFetch('/lessons'),
  applyCalibration: (id) => apiFetch(`/backtest/${id}/apply`, { method: 'POST' }),

  getRules: () => apiFetch('/rules'),
  updateRules: (payload) => apiFetch('/rules', { method: 'PUT', body: JSON.stringify(payload) }),
  getRegistry: () => apiFetch('/registry'),
  updateExtensionsConfig: (payload) => apiFetch('/config/extensions', { method: 'PUT', body: JSON.stringify(payload) }),
  reloadSkills: () => apiFetch('/skills/reload', { method: 'POST' }),

  getSecretaryBriefing: () => apiFetch('/secretary/briefing'),
  getSecretaryMessages: (limit = 50) => apiFetch(`/secretary/messages?limit=${limit}`),
  clearSecretaryMessages: () => apiFetch('/secretary/messages', { method: 'DELETE' }),
  chatSecretary: (message) => apiFetch('/secretary/chat', { method: 'POST', body: JSON.stringify({ message }) }),
  pushSecretaryBriefing: () => apiFetch('/secretary/push-briefing', { method: 'POST' }),

  getNotificationsConfig: () => apiFetch('/config/notifications'),
  updateNotificationsConfig: (payload) => apiFetch('/config/notifications', { method: 'PUT', body: JSON.stringify(payload) }),
  testNotifications: () => apiFetch('/notifications/test', { method: 'POST' }),

  getCockpitOverview: () => apiFetch('/cockpit/overview'),
  getAdapters: () => apiFetch('/adapters'),
  syncAdapter: (adapterId) => apiFetch(`/adapters/${encodeURIComponent(adapterId)}/sync`, { method: 'POST' }),

  getSystemStatus: () => apiFetch('/system/status'),
  getSystemLogs: ({ limit = 200, level = 'ALL', q = '' } = {}) => {
    const params = new URLSearchParams({ limit: String(limit), level, q });
    return apiFetch(`/system/logs?${params.toString()}`);
  },
  downloadSystemLogs: async () => {
    const resp = await fetch(`${BASE}/system/logs/download`, { credentials: 'same-origin' });
    if (resp.status === 401) {
      window.dispatchEvent(new CustomEvent('risk-auth-required'));
      throw new Error('需要登录总控台');
    }
    if (!resp.ok) throw new Error(`下载失败 (${resp.status})`);
    return resp.text();
  },
  clearSystemLogs: () => apiFetch('/system/logs/clear', { method: 'POST' }),
  triggerBackup: () => apiFetch('/system/backup', { method: 'POST' }),
  reseedSamples: () => apiFetch('/system/seed', { method: 'POST' }),
};
