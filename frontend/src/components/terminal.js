/** Real-time workflow timeline & backend system log drawer. */
import { RiskApi } from '../api.js';
import { esc } from '../utils.js';

export function initWorkflowTerminal() {
  const win = document.getElementById('workflow-terminal');
  const toggle = document.getElementById('toggle-terminal');
  const logsEl = document.getElementById('terminal-logs');
  const tabBtns = document.querySelectorAll('.terminal-tab');
  let activeTab = 'runs';

  if (toggle && win) {
    toggle.addEventListener('click', () => {
      win.classList.toggle('minimized');
      toggle.textContent = win.classList.contains('minimized') ? '▲' : '▼';
    });
  }

  tabBtns.forEach((btn) => {
    btn.addEventListener('click', () => {
      activeTab = btn.dataset.termTab || 'runs';
      tabBtns.forEach((b) => b.classList.toggle('active', b === btn));
      if (win?.classList.contains('minimized')) {
        win.classList.remove('minimized');
        if (toggle) toggle.textContent = '▼';
      }
      syncLogs();
    });
  });

  async function syncRunsTab() {
    const data = await RiskApi.getRuns(8);
    if (!logsEl || !data.runs) return;
    if (data.runs.length === 0) {
      logsEl.innerHTML = '<div class="log-line system">[SYSTEM] 暂无历史运行记录，可点击轻量雷达或点名深检启动。</div>';
      return;
    }
    const lines = [];
    for (const r of data.runs.slice(0, 5)) {
      const cls = r.status === 'FAILED' ? 'error' : r.status === 'PENDING_REVIEW' ? 'warn' : 'info';
      lines.push(
        `<div class="log-line system">[${esc(r.mode)}] ${esc(r.symbol)} (${esc(r.run_id)}) · 状态=${esc(r.status)} · 模型=${esc(r.llm_mode)}</div>`
      );
      for (const step of (r.timeline || [])) {
        lines.push(
          `<div class="log-line ${cls}">  └─ ${esc(step.department || step.node)}: ${esc(step.detail)} (${esc(step.duration_ms || 0)}ms)</div>`
        );
      }
    }
    logsEl.innerHTML = lines.join('');
  }

  async function syncSysTab() {
    const data = await RiskApi.getSystemLogs({ limit: 30, level: 'ALL', q: '' });
    if (!logsEl) return;
    const entries = data.entries || [];
    if (entries.length === 0) {
      logsEl.innerHTML = '<div class="log-line system">[SYSTEM] 当前后台日志文件暂无记录。</div>';
      return;
    }
    logsEl.innerHTML = entries
      .map((e) => {
        const cls =
          e.level === 'ERROR' || e.level === 'CRITICAL'
            ? 'error'
            : e.level === 'WARNING'
              ? 'warn'
              : 'info';
        const shortTs = e.timestamp ? e.timestamp.slice(11, 19) : '--:--:--';
        const firstLine = String(e.message || '').split('\n')[0];
        return `<div class="log-line ${cls}">[${esc(shortTs)}] [${esc(e.level)}] ${esc(e.logger)}: ${esc(firstLine)}</div>`;
      })
      .join('');
    logsEl.scrollTop = logsEl.scrollHeight;
  }

  async function syncLogs() {
    try {
      if (activeTab === 'sys') {
        await syncSysTab();
      } else {
        await syncRunsTab();
      }
    } catch (_) {
      // Ignore polling error when logged out
    }
  }

  return { syncLogs };
}
