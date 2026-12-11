/** View 0: Founder Secretary Office (Executive Briefing Stream + Bidirectional Chat Concierge). */
import { RiskApi } from '../api.js';
import { esc, ratingBadge } from '../utils.js';

const QUICK_COMMANDS = [
  '汇报公司近况',
  '全池跑一遍雷达',
  '拉取 INTC 行情',
  '推送简报到群',
];

export async function renderSecretaryView(
  container,
  { onOpenCard = null, onOpenDeepDive = null, onRefreshBadge = null } = {}
) {
  const [briefing, msgRes] = await Promise.all([
    RiskApi.getSecretaryBriefing(),
    RiskApi.getSecretaryMessages(50),
  ]);
  const counts = briefing.counts || {};
  const awaiting = briefing.awaiting_dispatch || [];
  const pendingCards = briefing.pending_cards || [];
  const radarAlerts = briefing.radar_alerts || [];
  const messages = msgRes.messages || [];

  const renderMessageBubble = (m) => {
    const isUser = m.role === 'user';
    const actionsHtml = (m.actions_taken || [])
      .map(
        (a) =>
          `<span class="badge badge-tag" style="font-size:0.72rem;">⚡ ${esc(a.tool)}: ${esc(a.detail || a.status)}</span>`
      )
      .join(' ');
    const guardBadge = m.guardrail_triggered
      ? '<span class="badge badge-red" style="font-size:0.72rem;">🛡️ 权限红线已拦截</span>'
      : '';
    return `
      <div class="metric-tile" style="border-color:${isUser ? 'var(--color-primary)' : 'var(--color-border)'};background:${
        isUser ? 'rgba(99,102,241,0.08)' : 'rgba(15,23,42,0.45)'
      };">
        <div class="m-label" style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <span>${isUser ? '👤 创始人' : '💼 创始人秘书'}</span>
          <span class="muted" style="font-size:0.72rem;">${esc((m.created_at || '').replace('T', ' ').slice(0, 19))}</span>
        </div>
        <div style="white-space:pre-wrap;font-size:0.86rem;line-height:1.55;margin-top:6px;">${esc(m.content)}</div>
        ${actionsHtml || guardBadge ? `<div style="margin-top:8px;display:flex;flex-wrap:wrap;gap:6px;">${guardBadge}${actionsHtml}</div>` : ''}
      </div>
    `;
  };

  container.innerHTML = `
    <div class="two-col" style="align-items:start;">
      <!-- Left: Executive Briefing Stream -->
      <div class="stack-form">
        <div class="card">
          <div class="card-header">
            <div>
              <h3>📋 实时高管简报（0 Token 确定性汇总）</h3>
              <p class="muted" style="font-size:0.8rem;">读写分离护栏生效中：查数据/拉行情/跑雷达/发起深检可直接委派，终审签字与红线修改由您本人把关。</p>
            </div>
            <div class="actions">
              <button id="btn-sec-push" type="button" class="btn btn-secondary btn-sm">📨 推送到 IM</button>
              <button id="btn-sec-refresh" type="button" class="btn btn-primary btn-sm">🔄 刷新</button>
            </div>
          </div>
          <p id="sec-brief-msg" class="muted" style="font-size:0.8rem;margin-bottom:10px;"></p>

          <div class="metric-grid" style="margin-bottom:12px;">
            <div class="metric-tile">
              <div class="m-label">⏸️ 待确认编组</div>
              <div class="m-val">${esc(counts.awaiting_dispatch ?? 0)}</div>
            </div>
            <div class="metric-tile">
              <div class="m-label">📋 待终审体检卡</div>
              <div class="m-val">${esc(counts.pending_cards ?? 0)}</div>
            </div>
            <div class="metric-tile">
              <div class="m-label">⚡ 深检执行/排队</div>
              <div class="m-val">${esc(counts.running_runs ?? 0)} / ${esc(counts.queued_runs ?? 0)}</div>
            </div>
            <div class="metric-tile">
              <div class="m-label">📡 观察池红/黄灯</div>
              <div class="m-val">${esc(counts.red_alerts ?? 0)} / ${esc(counts.yellow_alerts ?? 0)}</div>
            </div>
          </div>

          <h4 style="margin:10px 0 6px;">⏸️ 等待您确认放行的编组草案</h4>
          ${
            awaiting.length === 0
              ? '<p class="muted" style="font-size:0.84rem;margin-bottom:10px;">当前没有停在编组确认门禁的任务。</p>'
              : `<div class="stack-form" style="margin-bottom:12px;">
                  ${awaiting
                    .map((a) => {
                      const dp = a.dispatch_plan || {};
                      const seats = (dp.selected_seats || []).join('、') || '--';
                      const custom = (dp.custom_specialists || []).map((c) => c.role_name).join('、');
                      return `
                        <div class="alert-box alert-yellow" style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
                          <div>
                            <strong>${esc(a.symbol)}</strong> <span class="mono muted" style="font-size:0.76rem;">(${esc(a.run_id)})</span>
                            <div style="font-size:0.82rem;margin-top:3px;">拟派：${esc(seats)}${custom ? ` · ✨ 临时：${esc(custom)}` : ''}</div>
                          </div>
                          <button type="button" class="btn btn-primary btn-sm" data-sec-dispatch="${esc(a.run_id)}">去审核放行</button>
                        </div>`;
                    })
                    .join('')}
                </div>`
          }

          <h4 style="margin:10px 0 6px;">📋 待您终审签发的体检卡</h4>
          ${
            pendingCards.length === 0
              ? '<p class="muted" style="font-size:0.84rem;margin-bottom:10px;">待审收件箱已清空。</p>'
              : `<div class="stack-form" style="margin-bottom:12px;">
                  ${pendingCards
                    .slice(0, 6)
                    .map(
                      (c) => `
                      <div class="metric-tile" style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;">
                        <div>
                          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                            <strong>${esc(c.symbol)}</strong>
                            ${ratingBadge(c.ai_rating)}
                            <span class="mono muted" style="font-size:0.74rem;">${esc(c.card_id)}</span>
                          </div>
                          <p class="muted" style="font-size:0.82rem;margin-top:4px;">${esc(c.executive_summary || '点击查看完整体检卡')}</p>
                        </div>
                        <button type="button" class="btn btn-secondary btn-sm" data-sec-card="${esc(c.card_id)}">去终审</button>
                      </div>`
                    )
                    .join('')}
                </div>`
          }

          <h4 style="margin:10px 0 6px;">📡 观察池最新红黄灯异动</h4>
          ${
            radarAlerts.length === 0
              ? '<p class="muted" style="font-size:0.84rem;">观察池暂无红黄灯异动。</p>'
              : `<div style="display:flex;flex-wrap:wrap;gap:6px;">
                  ${radarAlerts
                    .map(
                      (ra) =>
                        `<span class="badge ${ra.status === 'HIGH_RED' ? 'badge-red' : 'badge-yellow'}">${esc(ra.symbol)}${ra.is_holding ? ' 💼' : ''}</span>`
                    )
                    .join('')}
                </div>`
          }
        </div>
      </div>

      <!-- Right: Bidirectional Chat with Founder Secretary -->
      <div class="card" style="display:flex;flex-direction:column;min-height:540px;">
        <div class="card-header">
          <div>
            <h3>💬 创始人秘书对话窗</h3>
            <p class="muted" style="font-size:0.78rem;">直接下达自然语言指令：查标的、拉行情、跑雷达、发起深检（默认含编组门禁）或管理观察池。</p>
          </div>
          <button id="btn-sec-clear" type="button" class="btn btn-ghost btn-sm">🧹 清空记录</button>
        </div>

        <div id="sec-chat-log" class="stack-form" style="flex:1;max-height:420px;overflow-y:auto;padding-right:4px;margin-bottom:12px;">
          ${
            messages.length === 0
              ? '<div class="metric-tile"><div class="m-label">💼 创始人秘书</div><p style="font-size:0.86rem;margin-top:6px;">老板好！我是您的专属双向大管家。您可以直接问我公司近况，或让我帮您拉行情、跑雷达、把新标的加入观察池、发起带编组确认门禁的深度体检。</p></div>'
              : messages.map(renderMessageBubble).join('')
          }
        </div>

        <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;">
          ${QUICK_COMMANDS.map(
            (cmd) => `<button type="button" class="btn btn-ghost btn-sm" data-quick-cmd="${esc(cmd)}">⚡ ${esc(cmd)}</button>`
          ).join('')}
        </div>

        <form id="sec-chat-form" class="inline-form">
          <input id="sec-chat-input" class="input" placeholder="输入指令，例如：对 NVDA 发起深度体检 / 查一下 INTC 最新体检卡" style="flex:1;" required />
          <button id="btn-sec-send" type="submit" class="btn btn-primary">发送</button>
        </form>
      </div>
    </div>
  `;

  const chatLogEl = container.querySelector('#sec-chat-log');
  const chatInput = container.querySelector('#sec-chat-input');
  const sendBtn = container.querySelector('#btn-sec-send');
  const briefMsgEl = container.querySelector('#sec-brief-msg');

  if (chatLogEl) chatLogEl.scrollTop = chatLogEl.scrollHeight;

  async function sendInstruction(text) {
    const clean = (text || '').trim();
    if (!clean) return;
    if (sendBtn) sendBtn.disabled = true;
    if (chatInput) chatInput.value = '';
    try {
      await RiskApi.chatSecretary(clean);
      if (onRefreshBadge) await onRefreshBadge();
      await renderSecretaryView(container, { onOpenCard, onOpenDeepDive, onRefreshBadge });
    } catch (err) {
      if (briefMsgEl) briefMsgEl.textContent = `指令发送失败: ${err.message}`;
      if (sendBtn) sendBtn.disabled = false;
    }
  }

  container.querySelector('#sec-chat-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    await sendInstruction(chatInput?.value || '');
  });

  container.querySelectorAll('[data-quick-cmd]').forEach((btn) => {
    btn.addEventListener('click', () => sendInstruction(btn.dataset.quickCmd));
  });

  container.querySelector('#btn-sec-refresh')?.addEventListener('click', () =>
    renderSecretaryView(container, { onOpenCard, onOpenDeepDive, onRefreshBadge })
  );

  container.querySelector('#btn-sec-clear')?.addEventListener('click', async () => {
    await RiskApi.clearSecretaryMessages();
    await renderSecretaryView(container, { onOpenCard, onOpenDeepDive, onRefreshBadge });
  });

  container.querySelector('#btn-sec-push')?.addEventListener('click', async () => {
    if (briefMsgEl) briefMsgEl.textContent = '正在推送实时简报到已配置的 IM 通道...';
    try {
      const res = await RiskApi.pushSecretaryBriefing();
      if (briefMsgEl) {
        briefMsgEl.textContent = res.pushed
          ? '✓ 已推送至已配置的企业微信 / 钉钉 Webhook。'
          : 'ℹ️ 尚未配置 Webhook，请前往「⚙️ 红线与系统配置」填写后再试。';
      }
    } catch (err) {
      if (briefMsgEl) briefMsgEl.textContent = `推送失败: ${err.message}`;
    }
  });

  container.querySelectorAll('[data-sec-card]').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (onOpenCard) onOpenCard(btn.dataset.secCard);
    });
  });

  container.querySelectorAll('[data-sec-dispatch]').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (onOpenDeepDive) onOpenDeepDive({ focusRunId: btn.dataset.secDispatch });
    });
  });
}
