/** View 5: Risk Rules, NAS Feed Status, Backups & Scheduler Info. */
import { RiskApi } from '../api.js';
import { esc } from '../utils.js';

export async function renderSettingsView(container) {
  const [rulesRes, sysRes, regRes, notifRes] = await Promise.all([
    RiskApi.getRules(),
    RiskApi.getSystemStatus(),
    RiskApi.getRegistry().catch(() => ({ seats: [], playbooks: [], tools: [], config: {} })),
    RiskApi.getNotificationsConfig().catch(() => ({ config: {} })),
  ]);
  const t = rulesRes.thresholds || {};
  const seats = regRes.seats || [];
  const playbooks = regRes.playbooks || [];
  const tools = regRes.tools || [];
  const extCfg = regRes.config || {};
  const notifCfg = notifRes.config || {};
  const enabledSeats = new Set(extCfg.enabled_seats || []);
  const enabledTools = new Set(extCfg.enabled_tools || []);

  container.innerHTML = `
    <div class="two-col">
      <div class="card">
        <h3>⚙️ 三资产风控红线与辩论参数</h3>
        <form id="rules-form" class="stack-form" style="margin-top:12px;">
          <label class="muted">贵金属 ETF 最大收盘溢价警戒 (%)</label>
          <input id="r-pm-prem" type="number" step="0.1" class="input" value="${esc(t.pm_max_premium_pct)}" />

          <label class="muted">贵金属相对 GLD 20日波动率倍数警戒</label>
          <input id="r-pm-vol-ratio" type="number" step="0.1" class="input" value="${esc(t.pm_silver_vol_ratio_max)}" />

          <label class="muted">贵金属 [波段] 宏观窗口警戒天数 (交易日)</label>
          <input id="r-pm-macro" type="number" class="input" value="${esc(t.pm_swing_macro_days)}" />

          <label class="muted">美股高负债+负现金流红线 (资产负债率)</label>
          <input id="r-stk-debt" type="number" step="0.05" class="input" value="${esc(t.stock_debt_to_assets_max)}" />

          <label class="muted">美股内部人净卖出红线 (USD)</label>
          <input id="r-stk-insider" type="number" step="100000" class="input" value="${esc(t.stock_insider_sell_usd_max)}" />

          <label class="muted">美股 [波段] 财报窗口否决天数 (交易日)</label>
          <input id="r-stk-earn" type="number" class="input" value="${esc(t.stock_swing_earnings_days)}" />

          <label class="muted">ETF 溢价一票否决上限 (%)</label>
          <input id="r-etf-prem" type="number" step="0.1" class="input" value="${esc(t.etf_max_premium_pct)}" />

          <label class="muted">ETF 20日日均成交额最低下限 (USD)</label>
          <input id="r-etf-adv" type="number" step="50000" class="input" value="${esc(t.etf_min_adv20_usd)}" />

          <label class="muted">ETF 前十大重仓集中度警戒 CR10 (%)</label>
          <input id="r-etf-cr10" type="number" step="1" class="input" value="${esc(t.etf_max_cr10_pct)}" />

          <label class="muted">ETF 年化跟踪误差警戒 (%)</label>
          <input id="r-etf-te" type="number" step="0.5" class="input" value="${esc(t.etf_max_tracking_error_pct)}" />

          <label class="muted">ETF 与观察池最大持仓重叠警戒 (%)</label>
          <input id="r-etf-overlap" type="number" step="1" class="input" value="${esc(t.etf_max_overlap_pct)}" />

          <label class="muted">第3部门多空对抗辩论轮数 (1 或 2 轮)</label>
          <select id="r-rounds" class="select">
            <option value="1" ${rulesRes.debate_rounds === 1 ? 'selected' : ''}>1 轮（快速）</option>
            <option value="2" ${rulesRes.debate_rounds === 2 ? 'selected' : ''}>2 轮（默认深度）</option>
          </select>

          <label class="muted">日常轻量雷达定时 (美东时间 HH : MM)</label>
          <div class="inline-form">
            <input id="r-cron-hour" type="number" min="0" max="23" class="input" style="width:90px;" value="${esc(rulesRes.radar_cron_hour)}" />
            <span>:</span>
            <input id="r-cron-min" type="number" min="0" max="59" class="input" style="width:90px;" value="${esc(rulesRes.radar_cron_minute)}" />
          </div>

          <button type="submit" class="btn btn-primary">💾 保存规则配置</button>
          <p id="rules-msg" class="muted"></p>
        </form>
      </div>

      <div class="card">
        <h3>🖥️ NAS 运行状态与数据源健康</h3>
        <div class="stack-form" style="margin-top:12px;">
          <div class="metric-tile">
            <div class="m-label">大模型路由</div>
            <p style="margin-top:4px;">Provider: <strong>${esc(sysRes.llm_provider)}</strong> (${sysRes.llm_live_configured ? '🟢 LIVE 已配置密钥' : '🟡 离线规则仿真模式'})</p>
            <p class="muted">Fast: ${esc(sysRes.fast_model)} · Reasoning: ${esc(sysRes.reasoning_model)}</p>
          </div>
          <div class="metric-tile">
            <div class="m-label">NAS 数据投喂目录 (user_feeds)</div>
            <p class="mono" style="font-size:0.78rem;margin-top:4px;word-break:break-all;">${esc(sysRes.feeds_dir)}</p>
            <p class="muted" style="margin-top:4px;">已发现日线标的 (${(sysRes.available_feed_symbols || []).length}): ${esc((sysRes.available_feed_symbols || []).join(', '))}</p>
          </div>
          <div class="metric-tile">
            <div class="m-label">数据库自动备份 (${esc(sysRes.timezone)})</div>
            <p style="margin-top:4px;">现存备份: ${esc(sysRes.backup_count)} 份 · 最新: <span class="mono">${esc(sysRes.latest_backup || '暂无')}</span></p>
            <div class="actions" style="margin-top:8px;">
              <button id="btn-backup-now" class="btn btn-secondary btn-sm">💾 立即备份数据库</button>
              <button id="btn-reseed" class="btn btn-ghost btn-sm">🌱 补充离线测试样本</button>
            </div>
            <p id="sys-msg" class="muted" style="margin-top:6px;"></p>
          </div>
          <div class="metric-tile">
            <div class="m-label">APScheduler 定时任务</div>
            <ul style="padding-left:16px;margin-top:6px;font-size:0.8rem;">
              ${(sysRes.scheduler_jobs || []).map((j) => `<li><strong>${esc(j.id)}</strong> · 下次执行: ${esc(j.next_run_time || '--')}</li>`).join('') || '<li class="muted">调度器当前未开启</li>'}
            </ul>
          </div>
        </div>
      </div>
    </div>

    <div class="card" style="margin-top:16px;">
      <div class="card-header">
        <div>
          <h3>🧩 AI 员工工位与技能扩展管理</h3>
          <p class="muted">勾选启停第 2 部门平行 AI 员工与只读工具技能，保存后下一次深度体检即时生效（无需重启容器）。</p>
        </div>
        <button id="btn-reload-skills" type="button" class="btn btn-secondary btn-sm">🔄 热重载 Playbooks</button>
      </div>
      <form id="extensions-form" class="stack-form" style="margin-top:12px;">
        <div class="two-col">
          <div class="metric-tile">
            <div class="m-label">已注册 AI 员工工位（AgentSeats）</div>
            <div style="display:grid;gap:8px;margin-top:8px;">
              ${seats
                .map(
                  (s) => `
                  <label style="display:flex;align-items:flex-start;gap:8px;font-size:0.86rem;cursor:pointer;">
                    <input type="checkbox" name="ext-seat" value="${esc(s.seat_id)}" ${enabledSeats.has(s.seat_id) ? 'checked' : ''} />
                    <span>
                      <strong>${esc(s.display_name)}</strong> <code class="muted">${esc(s.seat_id)}</code>
                      ${s.default_enabled ? '<span class="badge badge-tag">核心默认</span>' : '<span class="badge badge-yellow">扩展工位</span>'}
                      <div class="muted" style="font-size:0.76rem;">Tier: ${esc(s.model_tier)} · 授权工具: ${esc((s.allowed_tools || []).join(', ') || '无')}</div>
                    </span>
                  </label>`
                )
                .join('') || '<span class="muted">暂无已注册工位</span>'}
            </div>
          </div>

          <div class="metric-tile">
            <div class="m-label">只读工具技能（ReadOnlyTools）与预算上限</div>
            <div style="display:grid;gap:8px;margin-top:8px;">
              ${tools
                .map(
                  (tool) => `
                  <label style="display:flex;align-items:flex-start;gap:8px;font-size:0.86rem;cursor:pointer;">
                    <input type="checkbox" name="ext-tool" value="${esc(tool.name)}" ${enabledTools.has(tool.name) ? 'checked' : ''} />
                    <span>
                      <strong>${esc(tool.name)}</strong> <span class="badge badge-green">只读 (${esc(tool.timeout_sec)}s)</span>
                      <div class="muted" style="font-size:0.76rem;">${esc(tool.description)}</div>
                    </span>
                  </label>`
                )
                .join('') || '<span class="muted">暂无已注册工具</span>'}
            </div>
            <div class="inline-form" style="margin-top:12px;">
              <label class="muted">单工位最大工具轮次:</label>
              <input id="ext-max-rounds" type="number" min="0" max="5" class="input" style="width:76px;" value="${esc(extCfg.max_tool_rounds_per_seat ?? 2)}" />
              <label class="muted">最大 Playbook 份数:</label>
              <input id="ext-max-pb" type="number" min="0" max="5" class="input" style="width:76px;" value="${esc(extCfg.max_playbooks_per_seat ?? 2)}" />
              <label class="muted" title="第1部门后由调度 LLM 按需临时增派的专项专家上限（0=关闭）">AI 临时增派专家上限:</label>
              <input id="ext-max-custom" type="number" min="0" max="2" class="input" style="width:76px;" value="${esc(extCfg.max_custom_specialists ?? 1)}" />
            </div>
          </div>
        </div>

        <div class="metric-tile">
          <div class="m-label">已加载分析框架 Playbooks（Markdown）</div>
          <ul style="padding-left:18px;margin:8px 0 0;font-size:0.84rem;display:grid;gap:4px;">
            ${playbooks
              .map(
                (p) =>
                  `<li><strong>${esc(p.name)}</strong> (<code>${esc(p.skill_id)}</code>) · 部门: ${esc((p.departments || []).join('/'))} · 资产: ${esc((p.asset_classes || []).join('/'))} · 触发告警: ${esc((p.trigger_alerts || []).join(', ') || '通用')}</li>`
              )
              .join('') || '<li class="muted">暂无加载 Playbook</li>'}
          </ul>
        </div>

        <div class="actions">
          <button type="submit" class="btn btn-primary">💾 保存工位与技能配置</button>
          <span id="ext-msg" class="muted"></span>
        </div>
      </form>
    </div>

    <div class="card" style="margin-top:16px;">
      <div class="card-header">
        <div>
          <h3>🔔 创始人秘书 IM 推送通道（企业微信 / 钉钉 Webhook）</h3>
          <p class="muted">当任务停在「编组确认门禁」或生成「新待审体检卡」时，由秘书自动推送 Markdown 简报。</p>
        </div>
        <button id="btn-test-notif" type="button" class="btn btn-secondary btn-sm">📨 发送测试推送</button>
      </div>
      <form id="notif-form" class="stack-form" style="margin-top:12px;">
        <label style="display:inline-flex;align-items:center;gap:8px;cursor:pointer;">
          <input id="n-enabled" type="checkbox" ${notifCfg.enabled ? 'checked' : ''} />
          <strong>启用自动 IM 推送汇报</strong>
        </label>
        <label class="muted">企业微信群机器人 Webhook URL</label>
        <input id="n-wecom" class="input" placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..." value="${esc(notifCfg.wecom_webhook_url || '')}" />
        <label class="muted">钉钉群机器人 Webhook URL</label>
        <input id="n-dingtalk" class="input" placeholder="https://oapi.dingtalk.com/robot/send?access_token=..." value="${esc(notifCfg.dingtalk_webhook_url || '')}" />
        <label class="muted">钉钉加签密钥 Secret（可选，以 SEC 开头）</label>
        <input id="n-ding-secret" type="password" class="input" placeholder="SEC..." value="${esc(notifCfg.dingtalk_webhook_secret || '')}" />
        <hr style="border:none;border-top:1px solid var(--color-border);margin:8px 0;" />
        <label style="display:inline-flex;align-items:center;gap:8px;cursor:pointer;">
          <input id="n-feishu-enabled" type="checkbox" ${notifCfg.feishu_enabled ? 'checked' : ''} />
          <strong>启用飞书自建应用机器人（交互式卡片 + 长连接双向指令）</strong>
        </label>
        <div class="inline-form">
          <input id="n-feishu-id" class="input" placeholder="飞书 App ID (cli_xxx)" value="${esc(notifCfg.feishu_app_id || '')}" style="flex:1;" />
          <input id="n-feishu-secret" type="password" class="input" placeholder="飞书 App Secret" value="${esc(notifCfg.feishu_app_secret || '')}" style="flex:1;" />
        </div>
        <div class="inline-form">
          <input id="n-feishu-recv" class="input" placeholder="接收对象 ID (群 chat_id 如 oc_xxx 或用户 open_id 如 ou_xxx)" value="${esc(notifCfg.feishu_receive_id || '')}" style="flex:2;" />
          <select id="n-feishu-recv-type" class="select" style="flex:1;">
            <option value="chat_id" ${(notifCfg.feishu_receive_id_type || 'chat_id') === 'chat_id' ? 'selected' : ''}>群聊 (chat_id)</option>
            <option value="open_id" ${notifCfg.feishu_receive_id_type === 'open_id' ? 'selected' : ''}>私聊创始人 (open_id)</option>
          </select>
        </div>
        <div class="inline-form">
          <label class="muted" style="display:inline-flex;align-items:center;gap:6px;">
            <input id="n-on-dispatch" type="checkbox" ${notifCfg.notify_on_dispatch_gate !== false ? 'checked' : ''} /> 编组待确认时推送
          </label>
          <label class="muted" style="display:inline-flex;align-items:center;gap:6px;">
            <input id="n-on-card" type="checkbox" ${notifCfg.notify_on_pending_card !== false ? 'checked' : ''} /> 新出待审卡时推送
          </label>
          <label class="muted" style="display:inline-flex;align-items:center;gap:6px;">
            <input id="n-on-radar" type="checkbox" ${notifCfg.notify_on_radar_alert !== false ? 'checked' : ''} /> 雷达异动时推送
          </label>
        </div>
        <div class="actions">
          <button type="submit" class="btn btn-primary">💾 保存推送通道配置</button>
          <span id="notif-msg" class="muted"></span>
        </div>
      </form>
    </div>
  `;

  container.querySelector('#rules-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const rulesMsg = container.querySelector('#rules-msg');
    const updated = {
      ...t,
      pm_max_premium_pct: parseFloat(container.querySelector('#r-pm-prem').value),
      pm_silver_vol_ratio_max: parseFloat(container.querySelector('#r-pm-vol-ratio').value),
      pm_swing_macro_days: parseInt(container.querySelector('#r-pm-macro').value, 10),
      stock_debt_to_assets_max: parseFloat(container.querySelector('#r-stk-debt').value),
      stock_insider_sell_usd_max: parseFloat(container.querySelector('#r-stk-insider').value),
      stock_swing_earnings_days: parseInt(container.querySelector('#r-stk-earn').value, 10),
      etf_max_premium_pct: parseFloat(container.querySelector('#r-etf-prem').value),
      etf_min_adv20_usd: parseFloat(container.querySelector('#r-etf-adv').value),
      etf_max_cr10_pct: parseFloat(container.querySelector('#r-etf-cr10').value),
      etf_max_tracking_error_pct: parseFloat(container.querySelector('#r-etf-te').value),
      etf_max_overlap_pct: parseFloat(container.querySelector('#r-etf-overlap').value),
    };
    const rounds = parseInt(container.querySelector('#r-rounds').value, 10);
    const radar_cron_hour = parseInt(container.querySelector('#r-cron-hour').value, 10);
    const radar_cron_minute = parseInt(container.querySelector('#r-cron-min').value, 10);
    try {
      await RiskApi.updateRules({ thresholds: updated, debate_rounds: rounds, radar_cron_hour, radar_cron_minute });
      rulesMsg.textContent = '✓ 风控规则与定时调度已保存并即时生效';
    } catch (err) {
      rulesMsg.textContent = `保存失败: ${err.message}`;
    }
  });

  container.querySelector('#btn-backup-now').addEventListener('click', async () => {
    const sysMsg = container.querySelector('#sys-msg');
    try {
      const res = await RiskApi.triggerBackup();
      sysMsg.textContent = `✓ 备份完成: ${res.backup_file}`;
    } catch (err) {
      sysMsg.textContent = `备份失败: ${err.message}`;
    }
  });

  container.querySelector('#btn-reseed').addEventListener('click', async () => {
    const sysMsg = container.querySelector('#sys-msg');
    const res = await RiskApi.reseedSamples();
    sysMsg.textContent = `✓ 样本检查完成（新增观察池 ${res.watchlist_added} 项）`;
  });

  container.querySelector('#extensions-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const extMsg = container.querySelector('#ext-msg');
    const selectedSeats = Array.from(container.querySelectorAll('input[name="ext-seat"]:checked')).map((el) => el.value);
    const selectedTools = Array.from(container.querySelectorAll('input[name="ext-tool"]:checked')).map((el) => el.value);
    const maxRounds = parseInt(container.querySelector('#ext-max-rounds')?.value ?? '2', 10);
    const maxPb = parseInt(container.querySelector('#ext-max-pb')?.value ?? '2', 10);
    const maxCustom = parseInt(container.querySelector('#ext-max-custom')?.value ?? '1', 10);
    try {
      await RiskApi.updateExtensionsConfig({
        enabled_seats: selectedSeats,
        enabled_tools: selectedTools,
        max_tool_rounds_per_seat: Number.isNaN(maxRounds) ? 2 : maxRounds,
        max_playbooks_per_seat: Number.isNaN(maxPb) ? 2 : maxPb,
        max_custom_specialists: Number.isNaN(maxCustom) ? 1 : maxCustom,
      });
      extMsg.textContent = '✓ AI 工位与技能扩展配置已保存（下次深检生效）';
    } catch (err) {
      extMsg.textContent = `保存失败: ${err.message}`;
    }
  });

  container.querySelector('#btn-reload-skills')?.addEventListener('click', async () => {
    const extMsg = container.querySelector('#ext-msg');
    try {
      const res = await RiskApi.reloadSkills();
      if (extMsg) extMsg.textContent = `✓ 已热重载 ${res.reloaded} 份 Playbook 技能框架`;
    } catch (err) {
      if (extMsg) extMsg.textContent = `重载失败: ${err.message}`;
    }
  });

  container.querySelector('#notif-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const notifMsg = container.querySelector('#notif-msg');
    try {
      await RiskApi.updateNotificationsConfig({
        enabled: Boolean(container.querySelector('#n-enabled')?.checked),
        wecom_webhook_url: (container.querySelector('#n-wecom')?.value || '').trim(),
        dingtalk_webhook_url: (container.querySelector('#n-dingtalk')?.value || '').trim(),
        dingtalk_webhook_secret: (container.querySelector('#n-ding-secret')?.value || '').trim(),
        feishu_enabled: Boolean(container.querySelector('#n-feishu-enabled')?.checked),
        feishu_app_id: (container.querySelector('#n-feishu-id')?.value || '').trim(),
        feishu_app_secret: (container.querySelector('#n-feishu-secret')?.value || '').trim(),
        feishu_receive_id: (container.querySelector('#n-feishu-recv')?.value || '').trim(),
        feishu_receive_id_type: container.querySelector('#n-feishu-recv-type')?.value || 'chat_id',
        notify_on_dispatch_gate: Boolean(container.querySelector('#n-on-dispatch')?.checked),
        notify_on_pending_card: Boolean(container.querySelector('#n-on-card')?.checked),
        notify_on_radar_alert: Boolean(container.querySelector('#n-on-radar')?.checked),
      });
      if (notifMsg) notifMsg.textContent = '✓ IM 推送通道配置已保存并即时生效';
    } catch (err) {
      if (notifMsg) notifMsg.textContent = `保存失败: ${err.message}`;
    }
  });

  container.querySelector('#btn-test-notif')?.addEventListener('click', async () => {
    const notifMsg = container.querySelector('#notif-msg');
    if (notifMsg) notifMsg.textContent = '正在发送测试消息...';
    try {
      const res = await RiskApi.testNotifications();
      const summary = Object.entries(res.results || {})
        .map(([k, v]) => `${k}: ${v.ok ? '成功' : '失败(' + (v.detail || '') + ')'}`)
        .join('；');
      if (notifMsg) notifMsg.textContent = `测试结果：${summary}`;
    } catch (err) {
      if (notifMsg) notifMsg.textContent = `测试失败: ${err.message}`;
    }
  });
}
