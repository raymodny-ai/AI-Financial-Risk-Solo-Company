/** View 6: Backend Log Viewer with filtering, auto-refresh, download, and safe clear. */
import { RiskApi } from '../api.js';
import { esc } from '../utils.js';

function formatBytes(bytes) {
  if (!bytes) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function levelClass(level) {
  if (level === 'ERROR' || level === 'CRITICAL') return 'log-lvl-error';
  if (level === 'WARNING') return 'log-lvl-warn';
  if (level === 'DEBUG') return 'log-lvl-debug';
  return 'log-lvl-info';
}

export async function renderLogsView(container) {
  let state = {
    level: 'ALL',
    q: '',
    limit: 200,
    intervalMs: 3000,
    stickBottom: true,
  };

  container.innerHTML = `
    <div class="metric-grid" id="log-stats-grid">
      <div class="metric-tile">
        <div class="m-label">日志文件大小</div>
        <div class="m-val" id="log-stat-size">--</div>
      </div>
      <div class="metric-tile">
        <div class="m-label">ERROR 错误数</div>
        <div class="m-val" id="log-stat-err" style="color:var(--color-red);">0</div>
      </div>
      <div class="metric-tile">
        <div class="m-label">WARNING 警告数</div>
        <div class="m-val" id="log-stat-warn" style="color:var(--color-yellow);">0</div>
      </div>
      <div class="metric-tile">
        <div class="m-label">INFO / 当前匹配</div>
        <div class="m-val" id="log-stat-info">--</div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <div>
          <h3>📋 后台实时运行日志</h3>
          <p class="muted mono" id="log-file-meta" style="font-size:0.76rem;margin-top:2px;">加载路径信息中...</p>
        </div>
        <div class="actions">
          <button id="btn-log-refresh" class="btn btn-secondary btn-sm" type="button">🔄 立即刷新</button>
          <button id="btn-log-download" class="btn btn-secondary btn-sm" type="button">⬇️ 导出 .log</button>
          <button id="btn-log-clear" class="btn btn-reject btn-sm" type="button">🧹 清空日志</button>
        </div>
      </div>

      <div class="log-toolbar">
        <select id="log-level" class="select" style="width:155px;">
          <option value="ALL">全部级别 (ALL)</option>
          <option value="WARN_ERROR">仅警告与错误</option>
          <option value="ERROR">仅错误 (ERROR)</option>
          <option value="WARNING">仅警告 (WARNING)</option>
          <option value="INFO">仅常规 (INFO)</option>
          <option value="DEBUG">仅调试 (DEBUG)</option>
        </select>

        <input id="log-query" type="text" class="input" placeholder="关键词过滤（如 AAPL、LLM、502、ReadTimeout）..." style="flex:1;min-width:210px;" />

        <select id="log-limit" class="select" style="width:120px;">
          <option value="100">最近 100 条</option>
          <option value="200" selected>最近 200 条</option>
          <option value="500">最近 500 条</option>
          <option value="1000">最近 1000 条</option>
        </select>

        <select id="log-poll" class="select" style="width:130px;">
          <option value="3000" selected>自动刷新 3秒</option>
          <option value="5000">自动刷新 5秒</option>
          <option value="0">暂停自动刷新</option>
        </select>

        <label class="muted" style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;">
          <input id="log-stick-bottom" type="checkbox" checked />
          <span>锁定底部</span>
        </label>
      </div>

      <div id="log-console" class="log-console">
        <div class="muted">正在读取后台日志...</div>
      </div>
    </div>
  `;

  const consoleEl = container.querySelector('#log-console');
  const sizeEl = container.querySelector('#log-stat-size');
  const errEl = container.querySelector('#log-stat-err');
  const warnEl = container.querySelector('#log-stat-warn');
  const infoEl = container.querySelector('#log-stat-info');
  const metaEl = container.querySelector('#log-file-meta');
  const stickChk = container.querySelector('#log-stick-bottom');

  let pollTimer = null;
  let searchTimer = null;
  let fetching = false;

  async function loadLogs() {
    if (fetching || !document.body.contains(consoleEl)) return;
    fetching = true;
    try {
      const data = await RiskApi.getSystemLogs({
        limit: state.limit,
        level: state.level,
        q: state.q,
      });
      if (!document.body.contains(consoleEl)) return;

      const counts = data.level_counts || {};
      sizeEl.textContent = formatBytes(data.file_size_bytes || 0);
      errEl.textContent = String(counts.ERROR || 0);
      warnEl.textContent = String(counts.WARNING || 0);
      infoEl.textContent = `${counts.INFO || 0} / ${data.total_matched || 0}`;

      const updatedStr = data.updated_at ? new Date(data.updated_at).toLocaleString('zh-CN') : '--';
      metaEl.textContent = `${data.log_file} · 更新: ${updatedStr}${data.tail_truncated ? ' · (仅截取尾部 1MB)' : ''}`;

      const entries = data.entries || [];
      if (entries.length === 0) {
        consoleEl.innerHTML = '<div class="muted" style="padding:12px;">当前筛选条件下暂无匹配日志记录。</div>';
        return;
      }

      consoleEl.innerHTML = entries
        .map((e) => {
          const lvlCls = levelClass(e.level);
          const msgLines = String(e.message || '');
          const isMultiline = msgLines.includes('\n');
          return `
            <div class="log-entry ${lvlCls}">
              <span class="log-ts">${esc(e.timestamp || '--')}</span>
              <span class="log-lvl">${esc(e.level)}</span>
              <span class="log-mod">${esc(e.logger)}</span>
              <span class="log-msg${isMultiline ? ' log-msg-block' : ''}">${esc(msgLines)}</span>
            </div>
          `;
        })
        .join('');

      if (state.stickBottom) {
        consoleEl.scrollTop = consoleEl.scrollHeight;
      }
    } catch (err) {
      if (document.body.contains(consoleEl)) {
        consoleEl.innerHTML = `<div class="error-text" style="padding:12px;">日志加载失败: ${esc(err.message)}</div>`;
      }
    } finally {
      fetching = false;
    }
  }

  function resetPollTimer() {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    if (state.intervalMs > 0) {
      pollTimer = setInterval(() => {
        if (!document.body.contains(consoleEl)) {
          clearInterval(pollTimer);
          pollTimer = null;
          return;
        }
        loadLogs();
      }, state.intervalMs);
    }
  }

  container.querySelector('#log-level').addEventListener('change', (e) => {
    state.level = e.target.value;
    loadLogs();
  });

  container.querySelector('#log-query').addEventListener('input', (e) => {
    state.q = e.target.value;
    if (searchTimer) clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadLogs(), 260);
  });

  container.querySelector('#log-limit').addEventListener('change', (e) => {
    state.limit = parseInt(e.target.value, 10) || 200;
    loadLogs();
  });

  container.querySelector('#log-poll').addEventListener('change', (e) => {
    state.intervalMs = parseInt(e.target.value, 10) || 0;
    resetPollTimer();
  });

  stickChk.addEventListener('change', (e) => {
    state.stickBottom = Boolean(e.target.checked);
    if (state.stickBottom) consoleEl.scrollTop = consoleEl.scrollHeight;
  });

  consoleEl.addEventListener('scroll', () => {
    const nearBottom = consoleEl.scrollHeight - consoleEl.scrollTop - consoleEl.clientHeight < 28;
    if (!nearBottom && state.stickBottom) {
      state.stickBottom = false;
      stickChk.checked = false;
    } else if (nearBottom && !state.stickBottom) {
      state.stickBottom = true;
      stickChk.checked = true;
    }
  });

  container.querySelector('#btn-log-refresh').addEventListener('click', () => loadLogs());

  container.querySelector('#btn-log-download').addEventListener('click', async () => {
    try {
      const text = await RiskApi.downloadSystemLogs();
      const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `risk_desk_${new Date().toISOString().slice(0, 19).replaceAll(':', '-')}.log`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      alert(`导出失败: ${err.message}`);
    }
  });

  container.querySelector('#btn-log-clear').addEventListener('click', async () => {
    if (!confirm('确认清空当前主日志文件 risk_desk.log？（将保留一条清空审计记录）')) return;
    try {
      await RiskApi.clearSystemLogs();
      await loadLogs();
    } catch (err) {
      alert(`清空失败: ${err.message}`);
    }
  });

  await loadLogs();
  resetPollTimer();

  return () => {
    if (pollTimer) clearInterval(pollTimer);
    if (searchTimer) clearTimeout(searchTimer);
  };
}
