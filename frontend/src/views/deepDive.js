/** View 3: On-Demand Deep Dive (5-Department Pipeline Execution + Recent Runs). */
import { RiskApi } from '../api.js';
import { esc } from '../utils.js';

const ALL_SYSTEM_SEATS = [
  ['stock_specialist', '美股个股专职 (stock_specialist)'],
  ['macro_specialist', '宏观联动 (macro_specialist)'],
  ['etf_specialist', '美股 ETF 专职 (etf_specialist)'],
  ['pm_etf_specialist', '贵金属 ETF 专职 (pm_etf_specialist)'],
  ['options_tail_specialist', '期权尾部风险 (options_tail_specialist)'],
];

function statusBadge(status) {
  if (status === 'RUNNING') return `<span class="badge badge-green">⚡ 执行中 (RUNNING)</span>`;
  if (status === 'AWAITING_DISPATCH') return `<span class="badge badge-yellow">⏸️ 待确认编组</span>`;
  if (status === 'QUEUED' || status === 'PENDING') return `<span class="badge badge-yellow">⏳ 排队中 (QUEUED)</span>`;
  if (status === 'PENDING_REVIEW') return `<span class="badge badge-tag">📋 待终审</span>`;
  if (status === 'COMPLETED') return `<span class="badge badge-green">✓ 已完成</span>`;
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
          <input id="d-confirm-dispatch" type="checkbox" ${prefill.require_dispatch_confirm === false ? '' : 'checked'} />
          <span>⏸️ 第 1→2 部门暂停确认编组（先审阅/微调 AI 选派的系统专家与临时专家，确认后再放行深检）</span>
        </label>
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
      <div id="deep-dispatch-panel" class="hidden" style="margin-bottom:14px;"></div>
      <div id="deep-timeline" class="stack-form"></div>
    </div>

    <div class="card" style="overflow-x:auto;">
      <div class="card-header">
        <div>
          <h4>📜 最近深度体检运行队列（执行中置顶 · 排队中次之）</h4>
          <p id="deep-runs-msg" class="muted" style="font-size:0.78rem;margin-top:2px;"></p>
        </div>
        <div class="actions">
          <button id="btn-deep-runs-del-selected" type="button" class="btn btn-reject btn-sm" disabled>🗑️ 删除选中 (0)</button>
          <button id="btn-deep-runs-refresh" type="button" class="btn btn-secondary btn-sm">🔄 刷新列表</button>
        </div>
      </div>
      <table class="data-table">
        <thead>
          <tr>
            <th style="width:36px;"><input type="checkbox" id="chk-runs-all" title="全选可删除任务" /></th>
            <th>Run ID</th>
            <th>标的</th>
            <th>状态</th>
            <th>大模型模式</th>
            <th>当前进度</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody id="deep-runs-tbody">
          <tr><td colspan="7" class="muted">加载最近深检记录中...</td></tr>
        </tbody>
      </table>
    </div>
  `;

  const form = container.querySelector('#deep-form');
  const progCard = container.querySelector('#deep-progress-card');
  const titleEl = container.querySelector('#deep-run-title');
  const statusEl = container.querySelector('#deep-run-status');
  const dispatchPanelEl = container.querySelector('#deep-dispatch-panel');
  const timelineEl = container.querySelector('#deep-timeline');
  const runsTbody = container.querySelector('#deep-runs-tbody');
  const runsMsgEl = container.querySelector('#deep-runs-msg');
  const chkAllEl = container.querySelector('#chk-runs-all');
  const btnDelSelected = container.querySelector('#btn-deep-runs-del-selected');
  let activeTimer = null;

  function renderDispatchConfirmPanel(run) {
    if (!dispatchPanelEl) return;
    const plan = run.dispatch_plan || {};
    const selected = new Set(plan.selected_seats || []);
    const firstCustom = (plan.custom_specialists || [])[0] || {};
    dispatchPanelEl.classList.remove('hidden');
    dispatchPanelEl.innerHTML = `
      <div class="alert-box alert-yellow">
        <div style="font-weight:600;margin-bottom:6px;">⏸️ 第 1→2 部门编组确认门禁 · ${esc(run.symbol)} (${esc(run.run_id)})</div>
        <p class="muted" style="font-size:0.84rem;margin-bottom:10px;">
          <strong>调度官建议理由：</strong>${esc(plan.rationale || '请确认本次参与第 2 部门分析的系统专家与临时专家。')}
        </p>
        <div style="display:grid;gap:6px;margin-bottom:10px;">
          <div style="font-size:0.82rem;font-weight:600;">勾选系统专家：</div>
          ${ALL_SYSTEM_SEATS.map(
            ([sid, label]) => `
            <label style="display:inline-flex;align-items:center;gap:6px;font-size:0.84rem;cursor:pointer;">
              <input type="checkbox" class="chk-dispatch-seat" value="${esc(sid)}" ${selected.has(sid) ? 'checked' : ''} />
              <span>${esc(label)}</span>
            </label>`
          ).join('')}
        </div>
        <div class="stack-form" style="margin-bottom:10px;">
          <div style="font-size:0.82rem;font-weight:600;">✨ AI 临时增派专家（留空角色名则不增派，可自行修改或新增）：</div>
          <input id="dp-custom-role" class="input" placeholder="临时专家角色名（如：半导体资本开支与代工周期专家）" value="${esc(firstCustom.role_name || '')}" />
          <input id="dp-custom-focus" class="input" placeholder="聚焦核查方向（至少 4 个字）" value="${esc(firstCustom.focus_area || '')}" />
        </div>
        <div class="actions">
          <button id="btn-confirm-dispatch" type="button" class="btn btn-primary btn-sm">🚀 确认编组并放行第 2~5 部门深检</button>
          <span id="dp-confirm-msg" class="muted" style="font-size:0.8rem;"></span>
        </div>
      </div>
    `;
    dispatchPanelEl.querySelector('#btn-confirm-dispatch')?.addEventListener('click', async () => {
      const btn = dispatchPanelEl.querySelector('#btn-confirm-dispatch');
      const dpMsg = dispatchPanelEl.querySelector('#dp-confirm-msg');
      const seats = Array.from(dispatchPanelEl.querySelectorAll('.chk-dispatch-seat:checked')).map((el) => el.value);
      const roleName = (dispatchPanelEl.querySelector('#dp-custom-role')?.value || '').trim();
      const focusArea = (dispatchPanelEl.querySelector('#dp-custom-focus')?.value || '').trim();
      const customSpecs = roleName
        ? [{ role_name: roleName, focus_area: focusArea || `围绕 ${run.symbol} 开展专项风险排查`, rationale: '创始人确认/指定' }]
        : [];
      if (seats.length === 0 && customSpecs.length === 0) {
        if (dpMsg) dpMsg.textContent = '请至少勾选 1 位系统专家或填写 1 位临时专家';
        return;
      }
      btn.disabled = true;
      if (dpMsg) dpMsg.textContent = '正在放行第 2~5 部门深检...';
      try {
        await RiskApi.confirmDispatch(run.run_id, {
          selected_seats: seats,
          custom_specialists: customSpecs,
          rationale: plan.rationale || '',
          wait: false,
        });
        dispatchPanelEl.classList.add('hidden');
        statusEl.className = 'badge badge-yellow';
        statusEl.textContent = 'RUNNING';
        await refreshRecentRuns();
        watchRun(run.run_id);
      } catch (err) {
        if (dpMsg) dpMsg.textContent = `放行失败: ${err.message}`;
        btn.disabled = false;
      }
    });
  }

  function watchRun(runId) {
    if (activeTimer) {
      clearInterval(activeTimer);
      activeTimer = null;
    }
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

        if (run.status === 'AWAITING_DISPATCH') {
          clearInterval(activeTimer);
          activeTimer = null;
          statusEl.className = 'badge badge-yellow';
          renderDispatchConfirmPanel(run);
          await refreshRecentRuns();
        } else if (run.status === 'PENDING_REVIEW' || run.status === 'COMPLETED') {
          clearInterval(activeTimer);
          activeTimer = null;
          if (dispatchPanelEl) dispatchPanelEl.classList.add('hidden');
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
  }

  function syncSelectionUi() {
    const boxes = Array.from(runsTbody.querySelectorAll('.chk-run-item:not(:disabled)'));
    const checked = boxes.filter((b) => b.checked);
    if (btnDelSelected) {
      btnDelSelected.disabled = checked.length === 0;
      btnDelSelected.textContent = `🗑️ 删除选中 (${checked.length})`;
    }
    if (chkAllEl) {
      chkAllEl.checked = boxes.length > 0 && checked.length === boxes.length;
    }
  }

  async function refreshRecentRuns() {
    if (!document.body.contains(runsTbody)) return;
    try {
      const res = await RiskApi.getRuns(25, 'DEEP_DIVE');
      if (!document.body.contains(runsTbody)) return;
      const deepRuns = res.runs || [];
      if (deepRuns.length === 0) {
        runsTbody.innerHTML = '<tr><td colspan="7" class="muted">暂无深度体检运行记录。</td></tr>';
        syncSelectionUi();
        return;
      }
      runsTbody.innerHTML = deepRuns
        .map((r) => {
          const steps = r.timeline || [];
          const lastStep = steps.length > 0 ? steps[steps.length - 1] : null;
          const stepSummary = lastStep
            ? `${lastStep.department || lastStep.node} (${Math.round(lastStep.duration_ms || 0)}ms)`
            : r.status === 'QUEUED'
              ? '等待信号量调度...'
              : esc(r.current_node || '准备中');
          const isArchived = r.card_status === 'ARCHIVED';
          const openBtn = r.card_id
            ? `<button class="btn btn-secondary btn-sm" data-open-card="${esc(r.card_id)}">查看体检卡</button>`
            : r.status === 'AWAITING_DISPATCH'
              ? `<button class="btn btn-primary btn-sm" data-review-dispatch="${esc(r.run_id)}">✅ 审核/放行编组</button>`
              : '';
          const delLabel = r.status === 'QUEUED' || r.status === 'RUNNING' || r.status === 'AWAITING_DISPATCH' ? '取消/删除' : '删除';
          const delBtn = isArchived
            ? '<span class="muted" style="font-size:0.75rem;">已封存</span>'
            : `<button class="btn btn-ghost btn-sm" data-del-run="${esc(r.run_id)}">${delLabel}</button>`;
          return `
            <tr ${r.status === 'RUNNING' ? 'style="background:rgba(16,185,129,0.06);"' : ''}>
              <td><input type="checkbox" class="chk-run-item" value="${esc(r.run_id)}" ${isArchived ? 'disabled title="已归档封存的审计记录不可删除"' : ''} /></td>
              <td class="mono" style="font-size:0.78rem;">${esc(r.run_id)}</td>
              <td><strong>${esc(r.symbol)}</strong></td>
              <td>${statusBadge(r.status)}</td>
              <td class="mono" style="font-size:0.78rem;">${r.status === 'QUEUED' ? '--' : esc(r.llm_mode)}</td>
              <td style="font-size:0.82rem;">${esc(stepSummary)}</td>
              <td><div class="actions">${openBtn}${delBtn}</div></td>
            </tr>
          `;
        })
        .join('');

      runsTbody.querySelectorAll('.chk-run-item').forEach((cb) => {
        cb.addEventListener('change', syncSelectionUi);
      });

      runsTbody.querySelectorAll('[data-open-card]').forEach((btn) => {
        btn.addEventListener('click', () => {
          if (onCompletedCard) onCompletedCard(btn.dataset.openCard);
        });
      });

      runsTbody.querySelectorAll('[data-review-dispatch]').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const rid = btn.dataset.reviewDispatch;
          const run = await RiskApi.getRun(rid);
          progCard.classList.remove('hidden');
          titleEl.textContent = `标的代码: ${run.symbol} (${run.horizon_tag === 'SWING' ? '[波段]' : '[配置]'})`;
          statusEl.className = 'badge badge-yellow';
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
          renderDispatchConfirmPanel(run);
          progCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
        });
      });

      runsTbody.querySelectorAll('[data-del-run]').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const rid = btn.dataset.delRun;
          btn.disabled = true;
          try {
            await RiskApi.deleteRun(rid);
            if (runsMsgEl) runsMsgEl.textContent = `✓ 已取消/删除任务 ${rid}`;
            await refreshRecentRuns();
          } catch (err) {
            if (runsMsgEl) runsMsgEl.textContent = `删除失败: ${err.message}`;
            btn.disabled = false;
          }
        });
      });

      syncSelectionUi();
    } catch (err) {
      if (document.body.contains(runsTbody)) {
        runsTbody.innerHTML = `<tr><td colspan="7" class="error-text">加载失败: ${esc(err.message)}</td></tr>`;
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
    const require_dispatch_confirm = Boolean(container.querySelector('#d-confirm-dispatch')?.checked);

    progCard.classList.remove('hidden');
    if (dispatchPanelEl) dispatchPanelEl.classList.add('hidden');
    titleEl.textContent = `标的代码: ${symbol} (${horizon_tag === 'SWING' ? '[波段]' : '[配置]'})`;
    statusEl.className = 'badge badge-yellow';
    statusEl.textContent = 'RUNNING';
    timelineEl.innerHTML = '<div class="muted">正在调度 5 部门状态图节点...</div>';

    try {
      const created = await RiskApi.runDeepDive({
        symbol,
        asset_class,
        horizon_tag,
        focus_note,
        bypass_hard_veto,
        require_dispatch_confirm,
        wait: false,
      });
      const runId = created.run_id;
      await refreshRecentRuns();
      watchRun(runId);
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

  chkAllEl?.addEventListener('change', () => {
    const checked = Boolean(chkAllEl.checked);
    runsTbody.querySelectorAll('.chk-run-item:not(:disabled)').forEach((cb) => {
      cb.checked = checked;
    });
    syncSelectionUi();
  });

  btnDelSelected?.addEventListener('click', async () => {
    const selectedIds = Array.from(runsTbody.querySelectorAll('.chk-run-item:checked')).map((cb) => cb.value);
    if (selectedIds.length === 0) return;
    btnDelSelected.disabled = true;
    try {
      const res = await RiskApi.batchDeleteRuns(selectedIds);
      const skipNote = (res.skipped || []).length > 0 ? `，跳过 ${res.skipped.length} 条受保护记录` : '';
      if (runsMsgEl) runsMsgEl.textContent = `✓ 已批量删除 ${(res.deleted || []).length} 条运行记录${skipNote}`;
      await refreshRecentRuns();
    } catch (err) {
      if (runsMsgEl) runsMsgEl.textContent = `批量删除失败: ${err.message}`;
      syncSelectionUi();
    }
  });

  await refreshRecentRuns();

  if (prefill.focusRunId) {
    try {
      const run = await RiskApi.getRun(prefill.focusRunId);
      progCard.classList.remove('hidden');
      titleEl.textContent = `标的代码: ${run.symbol} (${run.horizon_tag === 'SWING' ? '[波段]' : '[配置]'})`;
      statusEl.className = 'badge badge-yellow';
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
      if (run.status === 'AWAITING_DISPATCH') {
        renderDispatchConfirmPanel(run);
      } else if (run.status === 'RUNNING' || run.status === 'QUEUED') {
        watchRun(run.run_id);
      }
    } catch (_) {
      // ignore if deleted
    }
  } else if (prefill.autoStart && prefill.symbol) {
    await startRun();
  }

  return () => {
    if (activeTimer) {
      clearInterval(activeTimer);
      activeTimer = null;
    }
  };
}
