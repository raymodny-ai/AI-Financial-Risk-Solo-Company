import './styles/theme.css';
import './styles/components.css';
import { RiskApi } from './api.js';
import { esc } from './utils.js';
import { initWorkflowTerminal } from './components/terminal.js';
import { renderCockpitView } from './views/cockpit.js';
import { renderInboxView } from './views/inbox.js';
import { renderSecretaryView } from './views/secretary.js';
import { renderRadarView } from './views/radar.js';
import { renderDeepDiveView } from './views/deepDive.js';
import { renderArchiveView } from './views/archive.js';
import { renderSettingsView } from './views/settings.js';
import { renderLogsView } from './views/logs.js';

const PAGE_META = {
  cockpit: { title: '一屏决策驾驶舱', sub: '8524 多源共振天气 · 今日行动清单 · 30 秒极速决策与放行' },
  secretary: { title: '创始人秘书办公室', sub: '双向大管家 · 实时高管简报、自然语言派活与读写分离安全护栏' },
  inbox: { title: '待审总控台', sub: '1名人类总控 + 5大虚拟AI部门 · 入场前风险体检与终审签发' },
  radar: { title: '观察池与轻量雷达', sub: '日常纯 Python 确定性初筛（0 Token）· 异动一键升级深检' },
  'deep-dive': { title: '点名深度体检', sub: '唤醒 5 部门全流水线（量化 → 4路分析 → 多空辩论 → 三视角溯源）' },
  archive: { title: '决策档案与周度复盘', sub: 'SHA-256 不可变留痕 · 分层成熟期回测校准' },
  settings: { title: '风控红线与系统配置', sub: '三类资产硬阈值管理 · NAS 数据源与备份监控' },
  logs: { title: '后台运行日志', sub: '实时追踪大模型调度、HTTP 请求、异常堆栈与系统审计' },
};

document.addEventListener('DOMContentLoaded', async () => {
  const navItems = document.querySelectorAll('.nav-item');
  const pageTitle = document.getElementById('page-title');
  const pageSubtitle = document.getElementById('page-subtitle');
  const contentArea = document.getElementById('content-area');
  const badgePending = document.getElementById('badge-pending');
  const llmPill = document.getElementById('llm-mode-pill');
  const btnLogout = document.getElementById('btn-logout');

  const provModal = document.getElementById('provenance-modal');
  document.getElementById('prov-modal-close')?.addEventListener('click', () => provModal?.classList.add('hidden'));
  provModal?.addEventListener('click', (e) => {
    if (e.target === provModal) provModal.classList.add('hidden');
  });

  const terminal = initWorkflowTerminal();
  let currentPage = 'cockpit';
  let pageState = {};
  let pageCleanup = null;

  function updatePendingBadge(count) {
    if (!badgePending) return;
    badgePending.textContent = String(count);
    badgePending.classList.toggle('hidden', count <= 0);
  }

  async function refreshStatusPill() {
    try {
      const st = await RiskApi.getSystemStatus();
      updatePendingBadge(st.pending_cards_count || 0);
      if (llmPill) {
        llmPill.textContent = st.llm_live_configured ? `🟢 LIVE (${st.llm_provider})` : '🟡 离线规则模式';
      }
    } catch (_) {
      // ignore if auth needed
    }
  }

  async function renderPage(pageId, extra = {}) {
    if (typeof pageCleanup === 'function') {
      pageCleanup();
      pageCleanup = null;
    }
    currentPage = pageId;
    pageState = extra;
    navItems.forEach((n) => n.classList.toggle('active', n.dataset.page === pageId));
    const meta = PAGE_META[pageId] || PAGE_META.inbox;
    pageTitle.textContent = meta.title;
    pageSubtitle.textContent = meta.sub;
    contentArea.innerHTML = '<div class="loading-state"><div class="spinner"></div><p>加载数据中...</p></div>';

    try {
      if (pageId === 'cockpit') {
        await renderCockpitView(contentArea, {
          onOpenCard: (cardId) => renderPage('inbox', { cardId }),
          onOpenDeepDive: (prefill) => renderPage('deep-dive', prefill),
          onRefreshBadge: refreshStatusPill,
        });
      } else if (pageId === 'secretary') {
        await renderSecretaryView(contentArea, {
          onOpenCard: (cardId) => renderPage('inbox', { cardId }),
          onOpenDeepDive: (prefill) => renderPage('deep-dive', prefill),
          onRefreshBadge: refreshStatusPill,
        });
      } else if (pageId === 'inbox') {
        await renderInboxView(contentArea, {
          selectedCardId: extra.cardId || null,
          onBadgeUpdate: updatePendingBadge,
          onAppealFastVeto: (prefill) => renderPage('deep-dive', prefill),
        });
      } else if (pageId === 'radar') {
        await renderRadarView(contentArea, {
          onNavigateDeepDive: (prefill) => renderPage('deep-dive', prefill),
          onRefreshBadge: refreshStatusPill,
        });
      } else if (pageId === 'deep-dive') {
        pageCleanup = await renderDeepDiveView(contentArea, extra, {
          onCompletedCard: (cardId) => renderPage('inbox', { cardId }),
        });
      } else if (pageId === 'archive') {
        await renderArchiveView(contentArea);
      } else if (pageId === 'settings') {
        await renderSettingsView(contentArea);
      } else if (pageId === 'logs') {
        pageCleanup = await renderLogsView(contentArea);
      }
      await terminal.syncLogs();
      await refreshStatusPill();
    } catch (err) {
      contentArea.innerHTML = `<div class="card"><p class="error-text">加载失败: ${esc(err.message)}</p></div>`;
    }
  }

  // Auth Gate Handling
  const loginModal = document.getElementById('login-modal');
  const loginForm = document.getElementById('login-form');
  const loginErr = document.getElementById('login-error');

  window.addEventListener('risk-auth-required', () => loginModal?.classList.remove('hidden'));

  loginForm?.addEventListener('submit', async (e) => {
    e.preventDefault();
    loginErr?.classList.add('hidden');
    const pwd = document.getElementById('login-password')?.value || '';
    try {
      await RiskApi.login(pwd);
      loginModal?.classList.add('hidden');
      btnLogout?.classList.remove('hidden');
      await renderPage(currentPage, pageState);
    } catch (err) {
      if (loginErr) {
        loginErr.textContent = err.message;
        loginErr.classList.remove('hidden');
      }
    }
  });

  btnLogout?.addEventListener('click', async () => {
    await RiskApi.logout();
    contentArea.innerHTML = '<div class="card"><p class="muted">已安全退出总控台。</p></div>';
    updatePendingBadge(0);
    btnLogout?.classList.add('hidden');
    loginModal?.classList.remove('hidden');
  });

  navItems.forEach((btn) => {
    btn.addEventListener('click', () => renderPage(btn.dataset.page));
  });

  document.getElementById('btn-refresh')?.addEventListener('click', () => renderPage(currentPage, pageState));
  document.getElementById('btn-quick-radar')?.addEventListener('click', async () => {
    await RiskApi.runRadar({});
    await renderPage('radar');
  });

  // Always run background log polling timer (skips silently when unauthenticated)
  setInterval(() => terminal.syncLogs(), 5000);

  // Boot check
  try {
    const auth = await RiskApi.authStatus();
    if (auth.auth_required && !auth.authenticated) {
      loginModal?.classList.remove('hidden');
      return;
    }
    if (auth.auth_required) {
      btnLogout?.classList.remove('hidden');
    }
  } catch (_) {
    // ignore
  }

  await renderPage('inbox');
});
