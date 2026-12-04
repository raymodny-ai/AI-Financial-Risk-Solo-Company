/** Shared UI helpers and XSS-safe HTML escaping. */

export function esc(val) {
  if (val === null || val === undefined) return '';
  return String(val)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

export function ratingBadge(rating) {
  if (rating === 'HIGH_RED') return '<span class="badge badge-red">🔴 高风险 / 拦截</span>';
  if (rating === 'MEDIUM_YELLOW') return '<span class="badge badge-yellow">🟡 中风险 / 警戒</span>';
  if (rating === 'LOW_GREEN') return '<span class="badge badge-green">🟢 低风险 / 候选</span>';
  return '<span class="badge badge-tag">⚪ 待评估</span>';
}

export function horizonLabel(tag) {
  return tag === 'SWING' ? '[波段]' : '[配置]';
}

export function assetLabel(ac) {
  if (ac === 'PM_ETF') return '贵金属ETF';
  if (ac === 'ETF') return '美股ETF';
  return '美股个股';
}

export function decisionLabel(dec) {
  if (dec === 'APPROVE') return '✅ 放行关注';
  if (dec === 'WATCH') return '👀 谨慎观察';
  if (dec === 'REJECT') return '⛔ 一票否决';
  return esc(dec || '待审');
}

export function openProvenanceModal(refId, catalog) {
  const modal = document.getElementById('provenance-modal');
  const title = document.getElementById('prov-modal-title');
  const body = document.getElementById('prov-modal-body');
  if (!modal || !title || !body) return;

  const entry = catalog ? catalog[refId] : null;
  title.textContent = `溯源锚点：${refId}`;
  if (!entry) {
    body.innerHTML = `<p class="error-text">未在本次快照或输入资讯中找到锚点 ${esc(refId)}（可能属于幻觉引用）。</p>`;
  } else if (entry.type === 'METRIC') {
    body.innerHTML = `
      <div class="metric-tile">
        <div class="m-label">${esc(entry.label)} (${esc(refId)})</div>
        <div class="m-val">${entry.value !== null && entry.value !== undefined ? esc(entry.value) + ' ' + esc(entry.unit) : '降级不可用'}</div>
        <p class="muted" style="margin-top:6px;">状态：${esc(entry.status)}</p>
      </div>`;
  } else {
    body.innerHTML = `
      <div class="metric-tile">
        <div class="m-label">${esc(entry.date)} · ${esc(entry.source)} (${esc(refId)})</div>
        <h4 style="margin:6px 0;">${esc(entry.title)}</h4>
        <p class="muted">${esc(entry.summary)}</p>
      </div>`;
  }
  modal.classList.remove('hidden');
}
