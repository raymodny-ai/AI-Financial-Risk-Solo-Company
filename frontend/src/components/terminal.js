/** Real-time workflow timeline log drawer synced with /api/v1/risk/runs. */
import { RiskApi } from '../api.js';
import { esc } from '../utils.js';

export function initWorkflowTerminal() {
  const win = document.getElementById('workflow-terminal');
  const toggle = document.getElementById('toggle-terminal');
  const logsEl = document.getElementById('terminal-logs');

  if (toggle && win) {
    toggle.addEventListener('click', () => {
      win.classList.toggle('minimized');
      toggle.textContent = win.classList.contains('minimized') ? '▲' : '▼';
    });
  }

  async function syncLogs() {
    try {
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
    } catch (_) {
      // Ignore polling error when logged out
    }
  }

  return { syncLogs };
}
