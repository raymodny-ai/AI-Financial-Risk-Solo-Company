/** View 3: On-Demand Deep Dive (5-Department Pipeline Execution + Timeline). */
import { RiskApi } from '../api.js';
import { esc } from '../utils.js';

export async function renderDeepDiveView(container, prefill = {}, { onCompletedCard = null } = {}) {
  container.innerHTML = `
    <div class="card">
      <h3>🧪 点名深度体检（唤醒 5 部门多智能体全链路）</h3>
      <p class="muted" style="margin:6px 0 16px;">输入任意已投喂数据或种子库中的美股/ETF 代码，跑完“量化 → 4路并行分析 → 多空辩论 → 三视角溯源 → 体检卡”。</p>

      <form id="deep-form" class="stack-form" style="max-width:640px;">
        <div class="inline-form">
          <input id="d-symbol" class="input" placeholder="标的代码，如 AAPL / REDFLAG / GLD / HPREM" value="${esc(prefill.symbol || 'AAPL')}" required style="flex:1;" />
          <select id="d-asset" class="select">
            <option value="STOCK" ${prefill.asset_class === 'STOCK' ? 'selected' : ''}>美股个股 (STOCK)</option>
            <option value="ETF" ${prefill.asset_class === 'ETF' ? 'selected' : ''}>美股ETF (ETF)</option>
            <option value="PM_ETF" ${prefill.asset_class === 'PM_ETF' ? 'selected' : ''}>贵金属ETF (PM_ETF)</option>
          </select>
          <select id="d-horizon" class="select">
            <option value="ALLOCATION" ${prefill.horizon_tag === 'ALLOCATION' ? 'selected' : ''}>[配置] 中长线</option>
            <option value="SWING" ${prefill.horizon_tag === 'SWING' ? 'selected' : ''}>[波段] 短周期</option>
          </select>
        </div>
        <input id="d-focus" class="input" placeholder="临时特别关注点（可选，例如：重点查现金流和下周CPI窗口）" />
        <div>
          <button type="submit" id="btn-start-deep" class="btn btn-primary">🚀 立即启动 5 部门深度体检</button>
        </div>
      </form>
    </div>

    <div id="deep-progress-card" class="card hidden">
      <div class="card-header">
        <h4 id="deep-run-title">正在执行深度体检...</h4>
        <span id="deep-run-status" class="badge badge-yellow">RUNNING</span>
      </div>
      <div id="deep-timeline" class="stack-form"></div>
    </div>
  `;

  const form = container.querySelector('#deep-form');
  const progCard = container.querySelector('#deep-progress-card');
  const titleEl = container.querySelector('#deep-run-title');
  const statusEl = container.querySelector('#deep-run-status');
  const timelineEl = container.querySelector('#deep-timeline');

  async function startRun() {
    const symbol = container.querySelector('#d-symbol').value.trim().toUpperCase();
    const asset_class = container.querySelector('#d-asset').value;
    const horizon_tag = container.querySelector('#d-horizon').value;
    const focus_note = container.querySelector('#d-focus').value.trim();

    progCard.classList.remove('hidden');
    titleEl.textContent = `标的代码: ${symbol} (${horizon_tag === 'SWING' ? '[波段]' : '[配置]'})`;
    statusEl.textContent = 'RUNNING';
    timelineEl.innerHTML = '<div class="muted">正在调度 5 部门状态图节点...</div>';

    try {
      const created = await RiskApi.runDeepDive({ symbol, asset_class, horizon_tag, focus_note, wait: false });
      const runId = created.run_id;

      const timer = setInterval(async () => {
        try {
          const run = await RiskApi.getRun(runId);
          statusEl.textContent = run.status;
          timelineEl.innerHTML = (run.timeline || [])
            .map(
              (st) => `
              <div class="metric-tile">
                <div class="m-label">${esc(st.department || st.node)} · ${esc(st.duration_ms || 0)}ms</div>
                <div style="font-size:0.86rem;margin-top:4px;">${esc(st.detail)}</div>
              </div>`
            )
            .join('');

          if (run.status === 'PENDING_REVIEW' || run.status === 'COMPLETED') {
            clearInterval(timer);
            statusEl.className = 'badge badge-green';
            if (run.card_id && onCompletedCard) {
              const btn = document.createElement('button');
              btn.className = 'btn btn-primary';
              btn.textContent = '🎯 打开生成的《入场风险体检卡》去终审';
              btn.addEventListener('click', () => onCompletedCard(run.card_id));
              timelineEl.appendChild(btn);
            }
          } else if (run.status === 'FAILED') {
            clearInterval(timer);
            statusEl.className = 'badge badge-red';
            timelineEl.innerHTML += `<p class="error-text">${esc(run.error_message || '执行失败')}</p>`;
          }
        } catch (err) {
          clearInterval(timer);
          timelineEl.innerHTML += `<p class="error-text">${esc(err.message)}</p>`;
        }
      }, 900);
    } catch (err) {
      statusEl.textContent = 'FAILED';
      timelineEl.innerHTML = `<p class="error-text">${esc(err.message)}</p>`;
    }
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    await startRun();
  });

  if (prefill.autoStart && prefill.symbol) {
    await startRun();
  }
}
