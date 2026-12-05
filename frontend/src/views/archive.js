/** View 4: Immutable Decision Archive & Dept 5 Weekly Cohort Backtest. */
import { RiskApi } from '../api.js';
import { decisionLabel, esc, horizonLabel, ratingBadge } from '../utils.js';
import { renderRiskCardDetail } from './inbox.js';

export async function renderArchiveView(container) {
  const [archRes, btRes, lessonsRes] = await Promise.all([
    RiskApi.getArchive(),
    RiskApi.getLatestBacktest(),
    RiskApi.getLessons().catch(() => ({ lessons: [] })),
  ]);
  const items = archRes.items || [];
  const bt = btRes.backtest;
  const lessons = lessonsRes.lessons || [];

  const pct = (v) => (v !== null && v !== undefined ? `${(v * 100).toFixed(1)}%` : '--');
  const reasonStats = bt && bt.override_stats_by_reason ? Object.entries(bt.override_stats_by_reason) : [];

  container.innerHTML = `
    <div class="card">
      <div class="card-header">
        <div>
          <h3>📈 第5部门 · 周度成熟期复盘与规则校准</h3>
          <p class="muted">[波段] 满 5 个交易日、[配置] 满 20/60 个交易日后才纳入结算，防止短期噪音污染长期阈值。</p>
        </div>
        <button id="btn-run-bt" class="btn btn-primary">📊 立即运行周度复盘</button>
      </div>

      <div id="bt-panel">
        ${
          bt
            ? `
            <div class="metric-grid">
              <div class="metric-tile"><div class="m-label">最近复盘日</div><div class="m-val">${esc(bt.run_date)}</div></div>
              <div class="metric-tile"><div class="m-label">已到期结算 / 未成熟队列</div><div class="m-val">${esc(bt.matured_count)} / ${esc(bt.pending_count)}</div></div>
              <div class="metric-tile"><div class="m-label">AI 红灯命中率</div><div class="m-val">${pct(bt.ai_red_hit_rate)}</div></div>
              <div class="metric-tile"><div class="m-label">AI 绿灯漏报率</div><div class="m-val">${pct(bt.ai_green_miss_rate)}</div></div>
              <div class="metric-tile"><div class="m-label">黄灯风险兑现率</div><div class="m-val">${pct(bt.yellow_realized_rate)}</div></div>
              <div class="metric-tile"><div class="m-label">人工覆写胜率</div><div class="m-val">${pct(bt.human_override_win_rate)}</div></div>
            </div>
            ${
              reasonStats.length > 0
                ? `<div style="margin:12px 0;">
                    <strong style="font-size:0.86rem;">创始人覆写归因胜率统计：</strong>
                    <table class="data-table" style="margin-top:6px;">
                      <thead><tr><th>归因标签</th><th>覆写次数</th><th>胜出次数</th><th>归因胜率</th></tr></thead>
                      <tbody>
                        ${reasonStats
                          .map(([code, st]) => `<tr><td><code>${esc(code)}</code></td><td>${esc(st.total)}</td><td>${esc(st.wins)}</td><td>${pct(st.win_rate)}</td></tr>`)
                          .join('')}
                      </tbody>
                    </table>
                  </div>`
                : ''
            }
            ${
              (bt.calibration_suggestions || []).length > 0
                ? `<div class="alert-box alert-yellow">
                    <strong>参数校准建议：</strong>
                    <ul style="padding-left:18px;margin:6px 0;">
                      ${bt.calibration_suggestions
                        .map((s) => `<li><code>${esc(s.param)}</code>: ${esc(s.current)} → <strong>${esc(s.proposed)}</strong>（${esc(s.reason)}）</li>`)
                        .join('')}
                    </ul>
                    ${
                      bt.applied
                        ? '<span class="badge badge-green">已应用到当前风控红线</span>'
                        : `<button id="btn-apply-cal" data-bt-id="${esc(bt.id)}" class="btn btn-secondary btn-sm">✓ 确认应用校准建议</button>`
                    }
                   </div>`
                : '<p class="muted">暂无需要调整的阈值建议。</p>'
            }`
            : '<p class="muted">尚未运行过周度复盘。</p>'
        }
      </div>
    </div>

    <div class="card">
      <h3 style="margin-bottom:10px;">🧠 组织记忆 · 事后复盘教训（自动注入第 2-4 部门）</h3>
      ${
        lessons.length === 0
          ? '<p class="muted">暂无已蒸馏的历史误判或过严复盘教训。</p>'
          : `<ul style="padding-left:18px;margin:0;display:grid;gap:6px;">
              ${lessons
                .slice(0, 8)
                .map(
                  (ls) =>
                    `<li style="font-size:0.86rem;"><span class="badge badge-tag">${esc(ls.lesson_type)}</span> <strong>${esc(ls.symbol)}</strong> [${esc(ls.asset_class)}/${esc(ls.horizon_tag)}]：${esc(ls.lesson_text)} <span class="muted">(${esc(ls.regime_summary)})</span></li>`
                )
                .join('')}
            </ul>`
      }
    </div>

    <div class="card">
      <h3 style="margin-bottom:12px;">📜 不可变决策档案（SHA-256 封存）</h3>
      <div id="archive-table-wrap"></div>
    </div>
    <div id="archive-detail-slot"></div>
  `;

  const wrap = container.querySelector('#archive-table-wrap');
  const detailSlot = container.querySelector('#archive-detail-slot');

  if (items.length === 0) {
    wrap.innerHTML = '<p class="muted">暂无已签发归档的体检卡。</p>';
  } else {
    wrap.innerHTML = `
      <table class="data-table">
        <thead>
          <tr>
            <th>标的</th>
            <th>周期</th>
            <th>AI评级</th>
            <th>创始人终审</th>
            <th>成熟状态</th>
            <th>SHA-256 留痕</th>
            <th>查看</th>
          </tr>
        </thead>
        <tbody>
          ${items
            .map(
              (c) => `
              <tr>
                <td><strong>${esc(c.symbol)}</strong><div class="muted">${esc(c.as_of_date)}</div></td>
                <td>${esc(horizonLabel(c.horizon_tag))}</td>
                <td>${ratingBadge(c.ai_rating)}</td>
                <td>${decisionLabel(c.human_decision)}</td>
                <td><span class="badge badge-tag">${esc(c.maturity_status)}</span></td>
                <td class="mono" style="font-size:0.74rem;">${esc((c.sha256_hash || '').slice(0, 14))}...</td>
                <td><button class="btn btn-secondary btn-sm" data-view-arch="${esc(c.card_id)}">详情</button></td>
              </tr>`
            )
            .join('')}
        </tbody>
      </table>`;

    wrap.querySelectorAll('[data-view-arch]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const card = items.find((x) => x.card_id === btn.dataset.viewArch);
        if (card) {
          detailSlot.innerHTML = '';
          detailSlot.appendChild(renderRiskCardDetail(card, { readOnly: true }));
          detailSlot.scrollIntoView({ behavior: 'smooth' });
        }
      });
    });
  }

  container.querySelector('#btn-run-bt').addEventListener('click', async () => {
    await RiskApi.runBacktest({});
    await renderArchiveView(container);
  });

  const applyBtn = container.querySelector('#btn-apply-cal');
  if (applyBtn) {
    applyBtn.addEventListener('click', async () => {
      await RiskApi.applyCalibration(applyBtn.dataset.btId);
      await renderArchiveView(container);
    });
  }
}
