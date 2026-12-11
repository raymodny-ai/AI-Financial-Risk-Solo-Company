/** View 1: HITL Pending Review Inbox & Reusable One-Page Risk Card Renderer. */
import { RiskApi } from '../api.js';
import {
  assetLabel,
  decisionLabel,
  esc,
  horizonLabel,
  openProvenanceModal,
  ratingBadge,
} from '../utils.js';

const OVERRIDE_REASONS = [
  ['QUANT_NOISE', '量化口径失真 (QUANT_NOISE)'],
  ['EVENT_PRICED_IN', '利空已充分计价 (EVENT_PRICED_IN)'],
  ['SCALING_IN', '左侧小仓试探 (SCALING_IN)'],
  ['MACRO_HEDGE', '组合对冲需求 (MACRO_HEDGE)'],
  ['OTHER', '其他明确逻辑 (OTHER)'],
];

export function renderRiskCardDetail(card, { readOnly = false, onSignedOff = null, onAppealFastVeto = null } = {}) {
  const p = card.card_payload || {};
  const isFastVeto = p.card_mode === 'FAST_VETO';
  const catalog = p.evidence_catalog || {};
  const metrics = p.metrics || {};
  const redVetoes = p.red_vetoes || [];
  const yellowAlerts = p.yellow_alerts || [];
  const briefs = p.specialist_briefs || [];
  const debate = p.debate || {};
  const perspectives = p.perspectives || [];
  const claims = p.claims || [];

  const keyMetricIds = [
    'Q-GEN-VOL20', 'Q-GEN-VOL60', 'Q-GEN-VOL250', 'Q-GEN-MDD', 'Q-GEN-CURDD',
    'Q-GEN-VAR95', 'Q-GEN-ES95', 'Q-GEN-Z60', 'Q-GEN-ADV20', 'Q-GEN-SPREAD',
    'Q-GEN-SPY-BETA', 'Q-GEN-SPY-CORR60',
    'Q-STK-BETA-M', 'Q-STK-BETA-S', 'Q-STK-BETA-V', 'Q-STK-IDIO-VOL', 'Q-STK-EARN-DAYS', 'Q-STK-DEBT-ASSETS', 'Q-STK-INSIDER-SELL',
    'Q-ETF-PREM', 'Q-ETF-PREM-MED20', 'Q-ETF-TE', 'Q-ETF-TD', 'Q-ETF-CR10', 'Q-ETF-OVERLAP', 'Q-ETF-EARN-5D-WEIGHT',
    'Q-PM-PREM', 'Q-PM-VOL-RATIO-GLD', 'Q-PM-TIPS-CORR60', 'Q-PM-DXY-CORR60', 'Q-PM-HAVEN-BREAKDOWN', 'Q-PM-GSR', 'Q-PM-GSR-PCTILE', 'Q-PM-GLD-BETA', 'Q-PM-MACRO-DAYS', 'Q-PM-COT-PCTILE', 'Q-PM-ROLL-COST',
  ];
  const metricTiles = keyMetricIds
    .filter((id) => metrics[id])
    .map((id) => {
      const m = metrics[id];
      const valStr = m.value !== null && m.value !== undefined ? `${esc(m.value)} ${esc(m.unit)}` : '降级不可用';
      const statusHint = m.status !== 'OK' ? ` · ${esc(m.status)}` : '';
      return `
        <div class="metric-tile">
          <div class="m-label">${esc(m.label)} (${esc(id)}${statusHint})</div>
          <div class="m-val">${valStr}</div>
        </div>`;
    })
    .join('');

  const vetoHtml = redVetoes
    .map(
      (v) => `
      <div class="alert-box alert-red">
        <strong>⛔ 一票否决 (${esc(v.rule_id)})：</strong>${esc(v.message)}
        ${(v.evidence_refs || []).map((r) => `<span class="prov-chip" data-ref="${esc(r)}">${esc(r)}</span>`).join('')}
      </div>`
    )
    .join('');

  const alertHtml = yellowAlerts
    .map(
      (a) => `
      <div class="alert-box alert-yellow">
        <strong>⚠️ 警戒项 (${esc(a.rule_id)})：</strong>${esc(a.message)}
        ${(a.evidence_refs || []).map((r) => `<span class="prov-chip" data-ref="${esc(r)}">${esc(r)}</span>`).join('')}
      </div>`
    )
    .join('');

  const perspHtml = perspectives
    .map((ps) => {
      const rawP = String(ps.perspective || '').toLowerCase();
      const pLabel = rawP.includes('conserv') || rawP.includes('保守')
        ? '保守视角'
        : rawP.includes('neutr') || rawP.includes('中性')
          ? '中性视角'
          : '激进视角';
      return `
      <div class="metric-tile">
        <div class="m-label">${pLabel}</div>
        <div style="margin:6px 0;">${ratingBadge(ps.rating)}</div>
        <p class="muted">${esc(ps.rationale)}</p>
      </div>`;
    })
    .join('');

  const debateHtml = (debate.rounds || [])
    .map(
      (rd) => `
      <div class="two-col" style="margin-bottom:10px;">
        <div class="metric-tile">
          <div class="m-label">🟢 第 ${esc(rd.round_num)} 轮 · 看多辩护方</div>
          <p style="font-size:0.86rem;margin-top:6px;">${esc(rd.bull_argument)}</p>
        </div>
        <div class="metric-tile">
          <div class="m-label">🔴 第 ${esc(rd.round_num)} 轮 · 看空排雷方</div>
          <p style="font-size:0.86rem;margin-top:6px;">${esc(rd.bear_argument)}</p>
        </div>
      </div>`
    )
    .join('');

  const dispatchPlan = p.dispatch_plan || {};
  const dispatchSummaryHtml =
    dispatchPlan && (dispatchPlan.rationale || (dispatchPlan.selected_seats || []).length)
      ? `<div class="metric-tile" style="margin-bottom:10px;font-size:0.84rem;">
          <div class="m-label">🧠 第1→2部门 · AI 智能编组调度</div>
          <div style="margin-top:4px;">
            <strong>选派系统工位：</strong>${esc((dispatchPlan.selected_seats || []).join('、') || '--')}
            ${
              (dispatchPlan.custom_specialists || []).length
                ? ` · <strong>✨ AI 临时增派：</strong>${dispatchPlan.custom_specialists.map((c) => esc(c.role_name)).join('、')}`
                : ''
            }
          </div>
          ${dispatchPlan.rationale ? `<div class="muted" style="margin-top:4px;">调度理由：${esc(dispatchPlan.rationale)}</div>` : ''}
        </div>`
      : '';

  const briefsHtml = briefs
    .map(
      (b) => `
      <div class="metric-tile">
        <div class="m-label">${esc(b.department_role)} · ${esc(b.focus_mode)} ${b.is_custom ? '<span class="badge badge-tag">✨ AI 临时增派</span>' : ''}</div>
        <p style="font-size:0.85rem;margin:6px 0;">${esc(b.summary)}</p>
        <ul style="padding-left:16px;font-size:0.82rem;color:var(--color-text-secondary);">
          ${(b.key_risks || []).map((rk) => `<li>${esc(rk)}</li>`).join('')}
        </ul>
        <div style="margin-top:6px;">
          ${(b.evidence_refs || []).map((r) => `<span class="prov-chip" data-ref="${esc(r)}">${esc(r)}</span>`).join('')}
        </div>
      </div>`
    )
    .join('');

  const claimsHtml = claims
    .map(
      (cl) => `
      <li style="margin-bottom:6px;font-size:0.86rem;">
        ${esc(cl.text)}
        ${(cl.evidence_refs || []).map((r) => `<span class="prov-chip" data-ref="${esc(r)}">${esc(r)}</span>`).join('')}
      </li>`
    )
    .join('');

  const wrapper = document.createElement('div');
  wrapper.className = 'card';
  wrapper.innerHTML = `
    <div class="card-header">
      <div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <h2 style="font-size:1.35rem;">${esc(card.symbol)} · ${esc(p.name || card.symbol)}</h2>
          ${ratingBadge(card.ai_rating)}
          <span class="badge badge-tag">${esc(assetLabel(card.asset_class))}</span>
          <span class="badge badge-tag">${esc(horizonLabel(card.horizon_tag))}</span>
          ${
            card.llm_mode === 'LIVE'
              ? '<span class="badge badge-green">LIVE AI</span>'
              : card.llm_mode === 'ZERO_LLM_VETO'
                ? '<span class="badge badge-red">⚡ 硬红线快速熔断</span>'
                : card.llm_mode === 'PROVENANCE_DEGRADED'
                  ? '<span class="badge badge-red">🛡️ 溯源强降级纯量化</span>'
                  : card.llm_mode === 'PARTIAL_FALLBACK'
                    ? '<span class="badge badge-yellow">部分规则降级</span>'
                    : '<span class="badge badge-yellow">离线规则模式</span>'
          }
          ${card.provenance_passed ? '<span class="badge badge-green">✓ 溯源核验通过</span>' : '<span class="badge badge-red">⚠️ 溯源未通过</span>'}
          ${p.is_data_stale ? '<span class="badge badge-red">⚠️ 数据过期</span>' : ''}
        </div>
        <p class="muted" style="margin-top:4px;">
          体检卡 ID: <span class="mono">${esc(card.card_id)}</span> · 截止日: ${esc(card.as_of_date)} · 最新收盘: ${p.latest_close !== undefined && p.latest_close !== null ? '$' + esc(p.latest_close) : '--'}
        </p>
      </div>
      ${
        !readOnly && isFastVeto && onAppealFastVeto
          ? `<button id="btn-appeal-veto" type="button" class="btn btn-secondary btn-sm">🔁 申诉复核（启动完整 5 部门深检）</button>`
          : ''
      }
    </div>

    ${vetoHtml}
    ${alertHtml}

    <div class="metric-tile" style="margin-bottom:16px;">
      <div class="m-label">第4部门综合风控结论</div>
      <p style="font-size:0.94rem;margin-top:6px;font-weight:500;">${esc(p.executive_summary)}</p>
      ${claimsHtml ? `<ul style="padding-left:18px;margin-top:8px;">${claimsHtml}</ul>` : ''}
      ${
        p.quarantined_raw_output
          ? `<details style="margin-top:10px;">
              <summary class="muted" style="cursor:pointer;">🔒 查看被隔离的未通过溯源 AI 原始文本（仅作调试参考）</summary>
              <pre class="mono" style="margin-top:6px;padding:8px;background:#0b0f19;border-radius:4px;white-space:pre-wrap;font-size:0.74rem;color:#fda4af;">${esc(p.quarantined_raw_output)}</pre>
            </details>`
          : ''
      }
    </div>

    <h4 style="margin-bottom:8px;">📊 第1部门 · 确定性量化核心快照</h4>
    ${
      metricTiles
        ? `<div class="metric-grid">${metricTiles}</div>`
        : '<div class="alert-box alert-yellow" style="margin-bottom:16px;">当前标的暂无有效日线量化指标（可能缺日线 CSV 或已触发数据完整性阻断），已由第1部门硬风控红线直接接管。</div>'
    }

    <h4 style="margin-bottom:8px;">🛡️ 第4部门 · 三视角独立评级</h4>
    <div class="metric-grid">${perspHtml}</div>

    <h4 style="margin-bottom:8px;">⚔️ 第3部门 · 多空对抗辩论与触发点</h4>
    ${debateHtml}
    <div class="metric-tile" style="margin-bottom:16px;">
      <div class="m-label">核心分歧与流动性/下行触发条件</div>
      <ul style="padding-left:18px;margin-top:6px;font-size:0.85rem;">
        ${(debate.core_divergences || []).map((d) => `<li>${esc(d)}</li>`).join('')}
        ${(debate.downside_liquidity_triggers || []).map((t) => `<li style="color:hsl(352,82%,72%);">${esc(t)}</li>`).join('')}
      </ul>
    </div>

    ${
      briefsHtml
        ? `<details style="margin-bottom:16px;" open>
            <summary style="cursor:pointer;font-weight:600;margin-bottom:8px;">🔍 第2部门 · 专项情报简报（点击折叠/展开 ${briefs.length} 路）</summary>
            ${dispatchSummaryHtml}
            <div class="two-col">${briefsHtml}</div>
          </details>`
        : '<div class="muted" style="margin-bottom:16px;">⚡ 本卡由第1部门硬红线快速熔断生成，已跳过第2部门多智能体推理（如需强制推演可点击右上角“申诉复核”）。</div>'
    }

    ${
      readOnly
        ? `
        <div class="metric-tile">
          <div class="m-label">创始人终审封存记录（只读）</div>
          <p style="margin-top:6px;"><strong>裁决：</strong>${decisionLabel(card.human_decision)} · <strong>批注：</strong>${esc(card.human_notes || '无')}</p>
          ${
            card.override_reason_code
              ? `<p class="muted" style="margin-top:4px;"><strong>覆写归因：</strong>${esc(card.override_reason_code)} · <strong>失效/止损条件：</strong>${esc(card.invalidation_plan || '--')}${card.position_size_pct !== null && card.position_size_pct !== undefined ? ` · <strong>计划仓位：</strong>${esc(card.position_size_pct)}%` : ''}</p>`
              : ''
          }
          ${card.sha256_hash ? `<p class="muted mono" style="margin-top:4px;font-size:0.74rem;">SHA-256: ${esc(card.sha256_hash)}</p>` : ''}
        </div>`
        : `
        <div class="metric-tile" style="border-color:var(--color-primary);">
          <div class="m-label">总控决策部 · 创始人终审签发（HITL）</div>
          <textarea id="hitl-notes" class="textarea" style="margin:8px 0 10px;" placeholder="记录你的市场直觉、放行前提或否决原因..."></textarea>
          <div id="override-attr-box" class="alert-box alert-yellow hidden" style="margin-bottom:10px;">
            <div style="font-weight:600;margin-bottom:6px;">⚠️ 正在对 AI 红灯卡片执行强制放行（覆写）：请填写结构化归因与止损计划</div>
            <div class="stack-form">
              <select id="ovr-reason" class="select">
                <option value="">-- 请必选覆写归因标签 --</option>
                ${OVERRIDE_REASONS.map(([code, label]) => `<option value="${code}">${label}</option>`).join('')}
              </select>
              <input id="ovr-invalidation" class="input" placeholder="必填：预设止损位或逻辑失效条件（如：跌破 20 日线 / 真实利率升破 2.5%）" />
              <input id="ovr-pos-pct" type="number" step="0.5" min="0" max="100" class="input" placeholder="选填：计划仓位占比 (%)，如 5" />
              <div class="actions">
                <button id="btn-confirm-override" type="button" class="btn btn-approve btn-sm">✓ 确认红灯覆写放行并封存</button>
                <button id="btn-cancel-override" type="button" class="btn btn-ghost btn-sm">取消</button>
              </div>
            </div>
          </div>
          <div class="actions">
            <button class="btn btn-approve" data-decision="APPROVE">✅ 放行关注</button>
            <button class="btn btn-watch" data-decision="WATCH">👀 谨慎观察</button>
            <button class="btn btn-reject" data-decision="REJECT">⛔ 一票否决</button>
          </div>
          <p id="hitl-msg" class="muted" style="margin-top:8px;"></p>
        </div>`
    }
  `;

  wrapper.querySelectorAll('.prov-chip').forEach((chip) => {
    chip.addEventListener('click', () => openProvenanceModal(chip.dataset.ref, catalog));
  });

  if (!readOnly) {
    wrapper.querySelector('#btn-appeal-veto')?.addEventListener('click', () => {
      if (onAppealFastVeto) {
        onAppealFastVeto({
          symbol: card.symbol,
          asset_class: card.asset_class,
          horizon_tag: card.horizon_tag,
          bypass_hard_veto: true,
          autoStart: true,
        });
      }
    });

    const ovrBox = wrapper.querySelector('#override-attr-box');
    const msgEl = wrapper.querySelector('#hitl-msg');

    async function doSignOff(decision, extra = {}) {
      const notes = wrapper.querySelector('#hitl-notes')?.value || '';
      wrapper.querySelectorAll('[data-decision], #btn-confirm-override').forEach((b) => (b.disabled = true));
      if (msgEl) msgEl.textContent = '正在封存 SHA-256 决策留痕...';
      try {
        await RiskApi.submitDecision(card.card_id, decision, notes, extra);
        if (onSignedOff) await onSignedOff();
      } catch (err) {
        if (msgEl) msgEl.textContent = `签发失败: ${err.message}`;
        wrapper.querySelectorAll('[data-decision], #btn-confirm-override').forEach((b) => (b.disabled = false));
      }
    }

    wrapper.querySelectorAll('[data-decision]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const decision = btn.dataset.decision;
        if (card.ai_rating === 'HIGH_RED' && decision === 'APPROVE' && ovrBox) {
          ovrBox.classList.remove('hidden');
          if (msgEl) msgEl.textContent = '请填写红灯覆写归因与失效止损条件后确认提交。';
          return;
        }
        await doSignOff(decision);
      });
    });

    wrapper.querySelector('#btn-cancel-override')?.addEventListener('click', () => {
      ovrBox?.classList.add('hidden');
      if (msgEl) msgEl.textContent = '';
    });

    wrapper.querySelector('#btn-confirm-override')?.addEventListener('click', async () => {
      const reason = wrapper.querySelector('#ovr-reason')?.value || '';
      const inv = wrapper.querySelector('#ovr-invalidation')?.value.trim() || '';
      const pos = wrapper.querySelector('#ovr-pos-pct')?.value || '';
      if (!reason || !inv) {
        if (msgEl) msgEl.textContent = '覆写放行前，必须选择归因标签并填写失效/止损条件。';
        return;
      }
      await doSignOff('APPROVE', {
        override_reason_code: reason,
        invalidation_plan: inv,
        position_size_pct: pos,
      });
    });
  }

  return wrapper;
}

export async function renderInboxView(container, { selectedCardId = null, onBadgeUpdate = null, onAppealFastVeto = null } = {}) {
  const data = await RiskApi.getPendingCards();
  const cards = data.cards || [];
  if (onBadgeUpdate) onBadgeUpdate(cards.length);

  if (cards.length === 0) {
    container.innerHTML = `
      <div class="card">
        <h3>🎯 暂无待终审《入场风险体检卡》</h3>
        <p class="muted" style="margin-top:8px;">你可以前往「📡 观察池与雷达」查看异动标的，或在「🧪 点名深检」输入任意美股/ETF 代码发起 5 部门深度排雷。</p>
      </div>`;
    return;
  }

  let activeCard = cards.find((c) => c.card_id === selectedCardId) || cards[0];
  container.innerHTML = `
    <div class="split-layout">
      <div id="inbox-queue"></div>
      <div id="inbox-detail"></div>
    </div>`;

  const queueEl = container.querySelector('#inbox-queue');
  const detailEl = container.querySelector('#inbox-detail');

  function draw() {
    queueEl.innerHTML = cards
      .map(
        (c) => `
        <button class="queue-item ${c.card_id === activeCard.card_id ? 'active' : ''}" data-cid="${esc(c.card_id)}">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <strong>${esc(c.symbol)}</strong>
            ${ratingBadge(c.ai_rating)}
          </div>
          <div class="muted" style="margin-top:4px;">${esc(horizonLabel(c.horizon_tag))} · ${esc(c.as_of_date)}</div>
        </button>`
      )
      .join('');

    queueEl.querySelectorAll('.queue-item').forEach((btn) => {
      btn.addEventListener('click', () => {
        activeCard = cards.find((x) => x.card_id === btn.dataset.cid) || cards[0];
        draw();
      });
    });

    detailEl.innerHTML = '';
    detailEl.appendChild(
      renderRiskCardDetail(activeCard, {
        readOnly: false,
        onSignedOff: () => renderInboxView(container, { onBadgeUpdate, onAppealFastVeto }),
        onAppealFastVeto,
      })
    );
  }

  draw();
}
