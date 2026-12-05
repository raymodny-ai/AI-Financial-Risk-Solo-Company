/** View 3: On-Demand Deep Dive (5-Department Pipeline Execution + Recent Runs). */
import { RiskApi } from '../api.js';
import { esc } from '../utils.js';

function statusBadge(status) {
  if (status === 'PENDING_REVIEW' || status === 'COMPLETED') return `<span class="badge badge-green">${esc(status)}</span>`;
  if (status === 'RUNNING' || status === 'PENDING') return `<span class="badge badge-yellow">${esc(status)}</span>`;
  return `<span class="badge badge-red">${esc(status || 'UNKNOWN')}</span>`;
}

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
        <label class="muted" style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;">
          <input id="d-bypass" type="checkbox" ${prefill.bypass_hard_veto ? 'checked' : ''} />
          <span>申诉复核模式（跳过第1部门硬红线快速熔断，强制运行完整 5 部门推理）</span>
        </label>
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

    <div class="card" style="overflow-x:auto;">
      <div class="card-header">
        <h4>📜 最近深度体检运行队列</h4>
        <button id="btn-deep-runs-refresh" type="button" class="btn btn-secondary btn-sm">🔄 刷新列表</button>
      </div>
      <table class="data-table">
        <thead>
          <tr>
            <th>Run ID</th>
            <th>标的</th>
            <th>状态</th>
            <th>大模型模式</th>
            <th>当前进度</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody id="deep-runs-tbody">
          <tr><td colspan="6" class="muted">加载最近深检记录中...</td></tr>
        </tbody>
      </table>
    </div>
  `;

  const form = container.querySelector('#deep-form');
  const progCard = container.querySelector('#deep-progress-card');
  const titleEl = container.querySelector('#deep-run-title');
  const statusEl = container.querySelector('#deep-run-status');
  const timelineEl = container.querySelector('#deep-timeline');
  const runsTbody = container.querySelector('#deep-runs-tbody');
  let activeTimer = null;

  async function refreshRecentRuns() {
    if (!document.body.contains(runsTbody)) return;
    try {
      const res = await RiskApi.getRuns(8, 'DEEP_DIVE');
      if (!document.body.contains(runsTbody)) return;
      const deepRuns = (res.runs || []).slice(0, 8);
      if (deepRuns.length === 0) {
        runsTbody.innerHTML = '<tr><td colspan="6" class="muted">暂无深度体检运行记录。</td></tr>';
        return;
      }
      runsTbody.innerHTML = deepRuns
        .map((r) => {
          const steps = r.timeline || [];
          const lastStep = steps.length > 0 ? steps[steps.length - 1] : null;
          const stepSummary = lastStep
            ? `${lastStep.department || lastStep.node} (${Math.round(lastStep.duration_ms || 0)}ms)`
            : esc(r.current_node || '排队中');
          const actionBtn = r.card_id
            ? `<button class="btn btn-secondary btn-sm" data-open-card="${esc(r.card_id)}">查看体检卡</button>`
            : '<span class="muted">--</span>';
          return `
            <tr>
              <td class="mono" style="font-size:0.78rem;">${esc(r.run_id)}</td>
              <td><strong>${esc(r.symbol)}</strong></td>
              <td>${statusBadge(r.status)}</td>
              <td class="mono" style="font-size:0.78rem;">${esc(r.llm_mode)}</td>
              <td style="font-size:0.82rem;">${esc(stepSummary)}</td>
              <td>${actionBtn}</td>
            </tr>
          `;
        })
        .join('');

      runsTbody.querySelectorAll('[data-open-card]').forEach((btn) => {
        btn.addEventListener('click', () => {
          if (onCompletedCard) onCompletedCard(btn.dataset.openCard);
        });
      });
    } catch (err) {
      if (document.body.contains(runsTbody)) {
        runsTbody.innerHTML = `<tr><td colspan="6" class="error-text">加载失败: ${esc(err.message)}</td></tr>`;
      }
    }
  }

  async function startRun() {
    if (activeTimer) {
      clearInterval(activeTimer);
      activeTimer = null;
    }
    const symbol = container.querySelector('#d-symbol').value.trim().toUpperCase();
    const asset_class = container.querySelector('#d-asset').value;
    const horizon_tag = container.querySelector('#d-horizon').value;
    const focus_note = container.querySelector('#d-focus').value.trim();
    const bypass_hard_veto = Boolean(container.querySelector('#d-bypass')?.checked);

    progCard.classList.remove('hidden');
    titleEl.textContent = `标的代码: ${symbol} (${horizon_tag === 'SWING' ? '[波段]' : '[配置]'})`;
    statusEl.className = 'badge badge-yellow';
    statusEl.textContent = 'RUNNING';
    timelineEl.innerHTML = '<div class="muted">正在调度 5 部门状态图节点...</div>';

    try {
      const created = await RiskApi.runDeepDive({ symbol, asset_class, horizon_tag, focus_note, bypass_hard_veto, wait: false });
      const runId = created.run_id;
      await refreshRecentRuns();

      activeTimer = setInterval(async () => {
        if (!document.body.contains(timelineEl)) {
          clearInterval(activeTimer);
          activeTimer = null;
          return;
        }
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
            clearInterval(activeTimer);
            activeTimer = null;
            statusEl.className = 'badge badge-green';
            await refreshRecentRuns();
            if (run.card_id && onCompletedCard) {
              const btn = document.createElement('button');
              btn.className = 'btn btn-primary';
              btn.textContent = '🎯 打开生成的《入场风险体检卡》去终审';
              btn.addEventListener('click', () => onCompletedCard(run.card_id));
              timelineEl.appendChild(btn);
            }
          } else if (run.status === 'FAILED') {
            clearInterval(activeTimer);
            activeTimer = null;
            statusEl.className = 'badge badge-red';
            timelineEl.innerHTML += `<p class="error-text">${esc(run.error_message || '执行失败')}</p>`;
            await refreshRecentRuns();
          }
        } catch (err) {
          clearInterval(activeTimer);
          activeTimer = null;
          timelineEl.innerHTML += `<p class="error-text">${esc(err.message)}</p>`;
        }
      }, 1500);
    } catch (err) {
      statusEl.className = 'badge badge-red';
      statusEl.textContent = 'FAILED';
      timelineEl.innerHTML = `<p class="error-text">${esc(err.message)}</p>`;
    }
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    await startRun();
  });

  container.querySelector('#btn-deep-runs-refresh')?.addEventListener('click', () => refreshRecentRuns());

  await refreshRecentRuns();

  if (prefill.autoStart && prefill.symbol) {
    await startRun();
  }

  return () => {
    if (activeTimer) {
      clearInterval(activeTimer);
      activeTimer = null;
    }
  };
}
