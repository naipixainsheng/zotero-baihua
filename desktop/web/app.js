(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

  const state = {
    cfg: null,
    model: null,
    catalog: [],
    providers: {},
    engine: {},
    modelTotal: 0,
    query: '',
    expanded: null,
    open: false,
    pdfPath: localStorage.getItem('zb_pdf_path') || '',
    zoteroKey: '',
    zoteroTitle: '',
    zoteroCreator: '',
    zoteroPath: '',
    zoteroPick: { items: [], selected: null, attachments: [], attachment: null },
    jobId: null,
    jobOffset: 0,
    pollTimer: null,
    running: false,
    resultFiles: [],
    clearKeys: {},
    toastTimer: null,
    queue: { paused: false, pause_reason: '', active: null, waiting: [], recent: [], waiting_count: 0 },
    queueTimer: null,
    queueSeq: 0,
    queueBusy: false,
    submitting: false,
  };

  const SECTION_KEYS = ['dsflash', 'official', 'dspro', 'others'];
  const EXPANDED_KEY = 'zb-model-expanded-sections';

  // ------------------------------------------------------------------ utils
  async function api(path, options) {
    const opts = Object.assign({ headers: { 'Content-Type': 'application/json' } }, options || {});
    let res;
    try {
      res = await fetch(path, opts);
    } catch (err) {
      return { ok: false, status: 0, data: { error: '连接本地服务失败：' + err.message } };
    }
    let data = {};
    try { data = await res.json(); } catch (err) { data = {}; }
    return { ok: res.ok, status: res.status, data };
  }

  function toast(message, isError) {
    const el = $('toast');
    el.textContent = message;
    el.classList.toggle('error', !!isError);
    el.classList.add('show');
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.remove('show'), isError ? 4200 : 2400);
  }

  function flattenCatalog() {
    const out = [];
    (state.catalog || []).forEach((section) => {
      (section.groups || []).forEach((group) => {
        (group.models || []).forEach((m) => out.push(m));
      });
    });
    return out;
  }

  function findModel(provider, modelId) {
    return flattenCatalog().find((m) => m.provider === provider && m.model_id === modelId) || null;
  }

  function sectionOfModel() {
    if (!state.model) return null;
    for (const section of state.catalog) {
      for (const group of section.groups) {
        if (group.models.some((m) => m.provider === state.model.provider && m.model_id === state.model.model_id)) {
          return section.key;
        }
      }
    }
    return null;
  }

  // ------------------------------------------------------------------ bootstrap
  async function loadBootstrap() {
    const res = await api('/api/bootstrap');
    if (!res.ok) {
      toast(res.data.error || '读取配置失败', true);
      return;
    }
    applyBootstrap(res.data);
  }

  function applyBootstrap(data) {
    state.cfg = data.config;
    state.model = data.model;
    state.catalog = data.catalog || [];
    state.providers = data.providers || {};
    state.engine = data.engine || {};
    state.modelTotal = flattenCatalog().length;
    $('modelCount').textContent = `${state.modelTotal} 个模型`;
    $('outputDir').value = state.cfg.output_dir || '';
    $('pages').value = state.cfg.pages || '';
    $('pdfPath').value = state.pdfPath || '';
    readExpanded();
    renderModelTrigger();
    renderModes();
    renderHint();
  }

  function renderModelTrigger() {
    if (!state.model) return;
    const m = state.model;
    const p = state.providers[m.provider] || {};
    $('modelLabel').textContent = m.label || m.name;
    $('providerLabel').textContent = `${m.provider_name || p.name || m.provider} · ${m.api_model || m.model_id}`;
    const avatar = document.querySelector('.model-avatar');
    if (avatar) {
      const map = { 'deepseek-official': 'DS', 'amd-tokenfactory': 'A', 'nbu': 'N', 'workbuddy': 'WB', 'workbuddy-global': 'WG' };
      avatar.textContent = map[m.provider] || 'M';
    }
    const eff = state.cfg.effort || '';
    if (state.cfg.mode === 'fast') {
      $('effortBadge').textContent = '不思考';
    } else {
      $('effortBadge').textContent = eff && eff !== 'auto' ? `思考 ${eff}` : '思考 自动';
    }
    const ready = !!m.ready;
    const dot = $('modelReadyDot');
    dot.className = 'model-trigger-dot ' + (ready ? 'ready' : 'missing');
    dot.title = ready
      ? '该通道已就绪'
      : (p.auto_bridge
        ? 'WorkBuddy 账号未就绪：请先在 DSH 登录 WorkBuddy，再到设置里点「重新检测账号」'
        : '该通道还没配置接口或密钥');
  }

  function renderModes() {
    document.querySelectorAll('.mode-card').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.mode === state.cfg.mode);
    });
    $('modeFootnote').textContent = state.cfg.mode === 'deep'
      ? '深度版会在生成中文译文后自动质检，并生成结构、公式、表格、术语等精读资料。'
      : '简约版只做快速翻译：不翻表格、不跑质检和精读资料，更快、更省 token。';
  }

  function renderHint() {
    const hint = $('modelHint');
    if (!state.model) { hint.hidden = true; return; }
    const messages = [];
    if (!state.model.ready) {
      const pnow = state.providers[state.model.provider] || {};
      if (pnow.auto_bridge) {
        messages.push(pnow.bridge_message || '当前模型所在的 WorkBuddy 账号在 DSH 里还没有登录；请先在 DSH 登录，再到设置里点「重新检测账号」。');
      } else {
        messages.push(`当前模型「${state.model.label}」所在的「${state.model.provider_name}」通道还没配置接口或密钥。点右上角「设置」填入，或切换到已就绪的模型。`);
      }
    }
    if (!state.engine.engine_ready) {
      messages.push('没有找到翻译引擎（run_translate.py 或独立 Python）。请确认 F:\\2026_10PDFtranslate\\大白话批注\\work 目录存在。');
    }
    const p = state.providers[state.model.provider] || {};
    if (p.needs_paid_confirm) {
      messages.push('官方 API 是按量计费的：点「开始翻译」后还会弹出一次费用确认，才会真正开始。');
    }
    if (!messages.length) { hint.hidden = true; hint.className = 'hint-line'; hint.textContent = ''; return; }
    hint.hidden = false;
    hint.className = 'hint-line' + (!state.model.ready || !state.engine.engine_ready ? '' : ' info');
    hint.textContent = messages.join(' ');
  }

  async function savePrefs(extra) {
    const payload = Object.assign({}, state.cfg, extra || {});
    const res = await api('/api/prefs', { method: 'POST', body: JSON.stringify(payload) });
    if (res.ok && res.data.config) {
      state.cfg = Object.assign({}, state.cfg, res.data.config);
    }
    return res;
  }

  function selectMode(mode) {
    if (!state.cfg || state.cfg.mode === mode) return;
    state.cfg.mode = mode;
    renderModes();
    renderModelTrigger();
    savePrefs({ mode });
  }

  // ------------------------------------------------------------------ model menu
  function readExpanded() {
    try {
      const raw = sessionStorage.getItem(EXPANDED_KEY);
      const parsed = raw ? JSON.parse(raw) : null;
      state.expanded = parsed && typeof parsed === 'object' ? parsed : null;
    } catch (err) {
      state.expanded = null;
    }
  }

  function saveExpanded() {
    try { sessionStorage.setItem(EXPANDED_KEY, JSON.stringify(state.expanded || {})); } catch (err) { /* ignore */ }
  }

  function ensureExpandedInitial() {
    if (state.expanded) return;
    const first = sectionOfModel();
    state.expanded = {};
    SECTION_KEYS.forEach((k) => { state.expanded[k] = k === first; });
    saveExpanded();
  }

  function openMenu() {
    if (state.open) return;
    ensureExpandedInitial();
    state.open = true;
    state.query = '';
    const trigger = $('modelTrigger');
    const menu = $('modelMenu');
    trigger.classList.add('is-open');
    trigger.setAttribute('aria-expanded', 'true');
    // closeMenu 会写入内联 visibility:hidden；再次打开必须清掉，否则 show 类也压不过它。
    menu.style.visibility = '';
    menu.innerHTML = `
      <div class="dsh-mg-search-row">
        <input id="menuSearch" type="text" class="dsh-mg-search" placeholder="搜索模型…" aria-label="搜索模型" autocomplete="off" spellcheck="false">
      </div>
      <div id="menuBody"></div>`;
    const search = $('menuSearch');
    search.addEventListener('input', () => {
      state.query = search.value || '';
      renderMenuBody();
    });
    renderMenuBody();
    menu.classList.add('show');
    positionMenu();
    setTimeout(() => { try { search.focus(); } catch (err) { /* ignore */ } }, 30);
  }

  function closeMenu() {
    if (!state.open) return;
    state.open = false;
    const trigger = $('modelTrigger');
    const menu = $('modelMenu');
    trigger.classList.remove('is-open');
    trigger.setAttribute('aria-expanded', 'false');
    menu.classList.remove('show');
    menu.style.visibility = 'hidden';
  }

  function positionMenu() {
    const trigger = $('modelTrigger');
    const menu = $('modelMenu');
    const rect = trigger.getBoundingClientRect();
    menu.style.maxHeight = '';
    const gap = 6;
    const margin = 8;
    const w = menu.offsetWidth || Math.min(360, window.innerWidth - margin * 2);
    const left = Math.max(margin, Math.min(rect.left, window.innerWidth - w - margin));
    const preferredMax = Math.min(window.innerHeight * 0.68, 560);
    const naturalH = Math.min(Math.max(menu.scrollHeight || 200, 140), preferredMax);
    const spaceBelow = Math.max(0, window.innerHeight - rect.bottom - gap - margin);
    const spaceAbove = Math.max(0, rect.top - gap - margin);
    let top;
    let maxH;
    if (spaceBelow >= naturalH) {
      top = rect.bottom + gap;
      maxH = preferredMax;
    } else if (spaceAbove >= naturalH) {
      top = rect.top - gap - naturalH;
      maxH = preferredMax;
    } else if (spaceBelow >= spaceAbove) {
      // 窗口很矮时宁可贴着触发器向下滚动，也不要跳回页面顶部盖住触发器。
      top = rect.bottom + gap;
      maxH = Math.min(preferredMax, spaceBelow);
    } else {
      top = margin;
      maxH = Math.min(preferredMax, spaceAbove);
    }
    menu.style.maxHeight = `${Math.max(140, Math.round(maxH))}px`;
    menu.style.left = `${Math.round(left)}px`;
    menu.style.top = `${Math.round(top)}px`;
  }

  function renderMenuBody() {
    const body = $('menuBody');
    if (!body) return;
    const q = (state.query || '').trim().toLowerCase();
    const currentSection = sectionOfModel();
    const selectedLabel = state.model ? (state.model.label || state.model.name) : '';
    const modelEfforts = (state.model && state.model.efforts) || [];
    const currentEffort = (state.cfg && state.cfg.effort) || 'auto';

    let html = '';
    // effort chips (same idea as DSH's effort pane, placed at the top for one click)
    const efforts = ['auto'].concat(modelEfforts);
    html += '<div class="dsh-effort-row"><span class="dsh-effort-label">思考强度</span>';
    efforts.forEach((e) => {
      const label = e === 'auto' ? '自动' : e;
      html += `<button type="button" class="dsh-effort-chip ${currentEffort === e ? 'is-on' : ''}" data-effort="${esc(e)}">${esc(label)}</button>`;
    });
    html += `<span class="dsh-effort-note">${state.cfg.mode === 'fast' ? '简约版会关闭思考，此设置仅在深度版生效。' : '深度版按所选强度思考；「自动」交给模型自己决定。'}</span></div>`;

    let visibleSections = 0;
    state.catalog.forEach((section) => {
      const groupsToShow = [];
      section.groups.forEach((group) => {
        const providerHit = q && (`${group.name || ''} ${group.id || ''}`.toLowerCase().includes(q));
        const models = (group.models || []).filter((m) => {
          if (!q || providerHit) return true;
          const text = `${m.label || ''} ${m.name || ''} ${m.model_id || ''} ${m.id || ''}`.toLowerCase();
          return text.includes(q);
        });
        if (models.length) groupsToShow.push({ group, models });
      });
      if (!groupsToShow.length) return;
      visibleSections++;
      const expanded = q ? true : !!(state.expanded && state.expanded[section.key]);
      const selected = section.key === currentSection && selectedLabel;
      html += `<div class="dsh-mg-section" data-section="${esc(section.key)}">`;
      html += `<button type="button" class="dsh-mg-section-title dsh-mg-sec-toggle" data-sec="${esc(section.key)}" aria-expanded="${expanded}">`
        + `<span class="dsh-mg-sec-chev">${expanded ? '▾' : '▸'}</span>`
        + `<span>${esc(section.title)}</span>`
        + (selected ? `<span class="dsh-mg-sec-selected">${esc(selected)}</span>` : '')
        + '</button>';
      if (expanded) {
        groupsToShow.forEach(({ group, models }) => {
          html += '<div class="dsh-mg-group">';
          html += `<div class="dsh-mg-group-name"><span class="dsh-mg-group-dot ${group.ready ? 'ready' : ''}"></span>${esc(group.name)}</div>`;
          models.forEach((m) => {
            const isOn = state.model && state.model.provider === m.provider && state.model.model_id === m.model_id;
            html += `<button type="button" class="dsh-mg-row ${isOn ? 'is-on' : ''}" role="option" aria-selected="${isOn ? 'true' : 'false'}"`
              + ` data-provider="${esc(m.provider)}" data-model="${esc(m.model_id)}">`
              + `<span class="dsh-mg-row-name">${esc(m.label || m.name)}</span>`
              + `<span class="dsh-mg-row-id">${esc(m.model_id)}</span>`
              + `<span class="dsh-mg-status-dot ${m.ready ? 'ready' : ''}" title="${m.ready ? '该通道已就绪' : '该通道还没配置'}"></span>`
              + (isOn ? '<span class="dsh-mg-tick">✓</span>' : '')
              + '</button>';
          });
          html += '</div>';
        });
      }
      html += '</div>';
    });

    if (!visibleSections) {
      html += '<div class="dsh-mg-empty">没有匹配的模型。试试更短的关键词，或清空搜索。</div>';
    } else {
      html += '<div class="dsh-model-note">橙点 = 该通道还没配置；绿点 = 已就绪。所有模型都来自当前 DSH 目录，视觉组已按要求隐藏。</div>';
    }
    body.innerHTML = html;
    positionMenu();
  }

  function handleMenuClick(event) {
    const target = event.target;
    const secBtn = target.closest('[data-sec]');
    if (secBtn) {
      if (state.query.trim()) return;
      const key = secBtn.dataset.sec;
      state.expanded = state.expanded || {};
      state.expanded[key] = !state.expanded[key];
      saveExpanded();
      renderMenuBody();
      return;
    }
    const effortBtn = target.closest('[data-effort]');
    if (effortBtn) {
      state.cfg.effort = effortBtn.dataset.effort || 'auto';
      renderModelTrigger();
      savePrefs({ effort: state.cfg.effort });
      renderMenuBody();
      return;
    }
    const row = target.closest('[data-provider][data-model]');
    if (row) {
      selectModel(row.dataset.provider, row.dataset.model);
    }
  }

  function selectModel(provider, modelId) {
    const m = findModel(provider, modelId);
    if (!m) return;
    state.model = m;
    state.cfg.provider = m.provider;
    state.cfg.model_id = m.model_id;
    if (state.cfg.effort && state.cfg.effort !== 'auto' && !(m.efforts || []).includes(state.cfg.effort)) {
      state.cfg.effort = 'auto';
    }
    renderModelTrigger();
    renderHint();
    savePrefs({ provider: m.provider, model_id: m.model_id, effort: state.cfg.effort });
    closeMenu();
    if (!m.ready) {
      const p = state.providers[m.provider] || {};
      toast(p.auto_bridge
        ? (p.bridge_message || `已选择 ${m.label}，但 WorkBuddy 账号在 DSH 里还没登录。`)
        : `已选择 ${m.label}，但「${m.provider_name}」通道还没配置；点右上角「设置」填接口和密钥。`, true);
    }
  }

  // ------------------------------------------------------------------ settings modal
  function openSettings() {
    if (!state.cfg) return;
    state.clearKeys = {};
    renderSettings();
    $('settingsError').textContent = '';
    $('settingsModal').hidden = false;
    requestAnimationFrame(() => { $('settingsModal').classList.add('show'); });
  }

  function closeSettings() {
    $('settingsModal').hidden = true;
    $('settingsModal').classList.remove('show');
  }

  function renderSettings() {
    const provs = Object.values(state.providers || {}).sort((a, b) => (a.order || 0) - (b.order || 0));
    const eng = state.engine || {};
    let html = '<div class="settings-section-title">模型通道 <small>WorkBuddy 自动读取 DSH 登录态；普通通道留空密钥沿用 DSH 已保存的那份</small></div>';
    provs.forEach((p) => {
      const ready = !!p.configured;
      if (p.auto_bridge) {
        const statusText = p.bridge_message || (ready
          ? '已检测到 DSH 登录态，会自动续期。'
          : '还没检测到 DSH WorkBuddy 登录态。');
        html += `<div class="provider-card ${ready ? 'is-ready' : ''}" data-provider-card="${esc(p.id)}">
          <div class="provider-top">
            <span class="provider-name">${esc(p.name)}</span>
            <span class="provider-short">${esc(p.short)}</span>
            <span class="provider-chip ${ready ? 'ready' : 'missing'}">${ready ? '已就绪' : '需登录'}</span>
          </div>
          <p class="provider-note">${esc(p.note)}。</p>
          <div class="auto-bridge-row">
            <span class="auto-bridge-dot ${ready ? 'ready' : 'missing'}"></span>
            <span class="auto-bridge-status">${esc(statusText)}</span>
          </div>
          <div class="auto-bridge-foot">
            <span class="muted">接口地址和 API Key 都不用手填；登录、续期在 DSH 的 WorkBuddy 账号里完成。</span>
            <button type="button" class="ghost-btn auto-refresh-btn" data-wb-refresh="${esc(p.id)}">重新检测账号</button>
          </div>
        </div>`;
        return;
      }
      let keyPlaceholder;
      if (p.has_key) keyPlaceholder = `已保存 ${p.key_hint || ''}，留空不变`;
      else if (p.can_use_dsh_key && p.dsh_key_available) keyPlaceholder = '留空则使用 DSH 已保存的密钥';
      else keyPlaceholder = '粘贴 API Key';
      const keyClear = p.key_source === 'config'
        ? `<button type="button" class="key-clear-btn" data-clear="${esc(p.id)}">清除本地密钥</button>` : '';
      const dshCheck = p.can_use_dsh_key
        ? `<label><input type="checkbox" id="dshk-${esc(p.id)}" ${p.use_dsh_key ? 'checked' : ''}> 使用 DSH 已保存的密钥</label>
           <span class="muted">${p.dsh_key_available ? 'DSH 里已找到这份密钥' : 'DSH 里暂未找到'}</span>`
        : '';
      html += `<div class="provider-card ${ready ? 'is-ready' : ''}" data-provider-card="${esc(p.id)}">
        <div class="provider-top">
          <span class="provider-name">${esc(p.name)}</span>
          <span class="provider-short">${esc(p.short)}</span>
          <span class="provider-chip ${ready ? 'ready' : 'missing'}">${ready ? '已就绪' : '需配置'}</span>
        </div>
        <p class="provider-note">${esc(p.note)}。${p.has_key ? `当前密钥${p.key_source === 'dsh' ? '来自 DSH' : '保存在本工具'} ${esc(p.key_hint || '')}` : '当前还没有可用密钥'}。</p>
        <div class="provider-grid">
          <div class="provider-field">
            <label>接口地址</label>
            <div class="base-wrap">
              <input class="text-input" id="base-${esc(p.id)}" type="text" value="${esc(p.base_url)}" placeholder="${esc(p.default_base_url || '例如 https://…/v1')}" spellcheck="false">
              <button type="button" class="reset-btn" data-reset="${esc(p.id)}">默认</button>
            </div>
          </div>
          <div class="provider-field">
            <label>API Key ${keyClear}</label>
            <input class="text-input" id="key-${esc(p.id)}" type="password" placeholder="${esc(keyPlaceholder)}" autocomplete="new-password">
          </div>
        </div>
        <div class="provider-checks">${dshCheck}</div>
      </div>`;
    });

    html += '<div class="settings-section-title">深度版增强 <small>只对深度版生效</small></div>';
    html += `<label class="adv-row"><input type="checkbox" id="advQa" ${state.cfg.auto_qa ? 'checked' : ''}>
      <span><strong>自动翻译质检</strong>检查控制符、占位符、英文残留、缺数字和末页截断；发现问题会保留报告，但不阻塞译文打开。</span></label>`;
    html += `<label class="adv-row"><input type="checkbox" id="advDeepnote" ${state.cfg.auto_deepnote ? 'checked' : ''}>
      <span><strong>生成深度精读资料</strong>在中文译文之外生成一份 Markdown：结构地图、公式清单、表格数据、图表清单、术语表和候选锚点。</span></label>`;
    html += `<div class="engine-note ${eng.engine_ready ? '' : 'bad'}">翻译引擎：<code>${esc(eng.work_dir || '')}</code><br>`;
    html += eng.engine_ready
      ? `运行环境已找到（独立翻译 Python：<code>${esc(eng.translate_python || '')}</code>）。`
      : '没有找到翻译引擎或独立 Python；请检查上方路径，否则无法启动翻译。';
    html += '</div>';
    $('settingsBody').innerHTML = html;
  }

  function handleSettingsClick(event) {
    const refresh = event.target.closest('[data-wb-refresh]');
    if (refresh) {
      refreshWorkBuddy(refresh);
      return;
    }
    const reset = event.target.closest('[data-reset]');
    if (reset) {
      const pid = reset.dataset.reset;
      const p = state.providers[pid];
      const input = $(`base-${pid}`);
      if (input && p) input.value = p.default_base_url || '';
      return;
    }
    const clear = event.target.closest('[data-clear]');
    if (clear) {
      const pid = clear.dataset.clear;
      state.clearKeys[pid] = true;
      const keyInput = $(`key-${pid}`);
      if (keyInput) {
        keyInput.value = '';
        keyInput.placeholder = '保存后将清除本地已保存的密钥';
      }
      clear.textContent = '将清除';
      clear.disabled = true;
    }
  }

  function updateAutoBridgeCards() {
    const provs = Object.values(state.providers || {}).filter((p) => p && p.auto_bridge);
    provs.forEach((p) => {
      const card = document.querySelector(`[data-provider-card="${p.id}"]`);
      if (!card) return;
      const ready = !!p.configured;
      card.classList.toggle('is-ready', ready);
      const chip = card.querySelector('.provider-chip');
      if (chip) {
        chip.className = 'provider-chip ' + (ready ? 'ready' : 'missing');
        chip.textContent = ready ? '已就绪' : '需登录';
      }
      const dot = card.querySelector('.auto-bridge-dot');
      if (dot) dot.className = 'auto-bridge-dot ' + (ready ? 'ready' : 'missing');
      const msg = card.querySelector('.auto-bridge-status');
      if (msg) msg.textContent = p.bridge_message || (ready
        ? '已检测到 DSH 登录态，会自动续期。'
        : '还没检测到 DSH WorkBuddy 登录态。');
    });
  }

  async function refreshWorkBuddy(btn) {
    const oldText = btn.textContent;
    btn.disabled = true;
    btn.textContent = '检测中…';
    const res = await api('/api/workbuddy/refresh', { method: 'POST' });
    if (!res.ok) {
      btn.disabled = false;
      btn.textContent = oldText;
      toast(res.data.error || '重新检测 WorkBuddy 账号失败', true);
      return;
    }
    applyBootstrap(res.data);
    updateAutoBridgeCards();
    btn.disabled = false;
    btn.textContent = oldText;
    toast('已重新检测 WorkBuddy 账号状态');
  }

  async function saveSettings() {
    const errorEl = $('settingsError');
    errorEl.textContent = '';
    const updates = {};
    for (const pid of Object.keys(state.providers || {})) {
      if ((state.providers[pid] || {}).auto_bridge) continue;
      const base = $(`base-${pid}`);
      const key = $(`key-${pid}`);
      const dsh = $(`dshk-${pid}`);
      const keyVal = key ? key.value.trim() : '';
      updates[pid] = {
        base_url: base ? base.value.trim() : '',
        api_key: keyVal,
        clear_key: !keyVal && !!state.clearKeys[pid],
        use_dsh_key: dsh ? !!dsh.checked : false,
      };
    }
    const autoQa = !!$('advQa') && $('advQa').checked;
    const autoDeep = !!$('advDeepnote') && $('advDeepnote').checked;

    const prefsRes = await savePrefs({ auto_qa: autoQa, auto_deepnote: autoDeep });
    if (!prefsRes.ok) {
      errorEl.textContent = prefsRes.data.error || '保存选项失败';
      return;
    }
    const btn = $('settingsSave');
    btn.disabled = true;
    btn.textContent = '保存中…';
    const res = await api('/api/providers', { method: 'POST', body: JSON.stringify({ providers: updates }) });
    btn.disabled = false;
    btn.textContent = '保存设置';
    if (!res.ok) {
      errorEl.textContent = res.data.error || '保存失败';
      return;
    }
    state.clearKeys = {};
    applyBootstrap(res.data);
    closeSettings();
    toast('设置已保存');
  }

  // ------------------------------------------------------------------ paid confirmation
  function openPaid(data) {
    $('paidText').textContent = `当前选择的是「${data.provider || '计费'}」通道（${data.base_url || ''}），会按实际用量计费。确认继续后才会真正开始翻译。`;
    $('paidModal').hidden = false;
  }

  function closePaid() {
    $('paidModal').hidden = true;
  }

  // ------------------------------------------------------------------ Zotero picker
  function renderZoteroPicked() {
    const name = $('zoteroName');
    const meta = $('zoteroMeta');
    const clear = $('clearZotero');
    if (!name || !meta || !clear) return;
    if (state.zoteroKey) {
      name.textContent = state.zoteroTitle || '已选 Zotero 文献';
      meta.textContent = `完成后自动挂回同一父条目 · ${state.zoteroKey}`;
      clear.hidden = false;
    } else {
      name.textContent = '未选择 Zotero 文献';
      meta.textContent = '可直接选本地 PDF；或从 Zotero 选文献，完成后自动挂回同一父条目';
      clear.hidden = true;
    }
  }

  function clearZotero() {
    state.zoteroKey = '';
    state.zoteroTitle = '';
    state.zoteroCreator = '';
    state.zoteroPath = '';
    renderZoteroPicked();
  }

  function closeZoteroModal() {
    $('zoteroModal').hidden = true;
  }

  async function openZoteroModal() {
    $('zoteroError').textContent = '';
    $('zoteroSearch').value = '';
    $('zoteroModal').hidden = false;
    if (!state.zoteroPick.items.length) await loadZoteroItems();
    else renderZoteroList();
  }

  async function loadZoteroItems() {
    state.zoteroPick = { items: [], selected: null, attachments: [], attachment: null };
    $('zoteroError').textContent = '';
    $('zoteroConfirm').disabled = true;
    $('zoteroAttachments').innerHTML = '<div class="zotero-empty">先选一篇文献</div>';
    $('zoteroList').innerHTML = '<div class="zotero-empty">正在读取 Zotero 文献库…</div>';
    const res = await api('/api/zotero/items');
    const data = res.data || {};
    if (!res.ok || data.ok === false) {
      $('zoteroError').textContent = data.error || '读取 Zotero 文献库失败';
      $('zoteroList').innerHTML = '<div class="zotero-empty">没有读到文献。请先打开 Zotero 桌面版，再点「刷新」。</div>';
      return;
    }
    state.zoteroPick.items = data.items || [];
    if (!state.zoteroPick.items.length) {
      $('zoteroList').innerHTML = '<div class="zotero-empty">Zotero 库里还没有可选的文献条目。</div>';
      return;
    }
    renderZoteroList();
  }

  function renderZoteroList() {
    const box = $('zoteroList');
    box.innerHTML = '';
    const q = ($('zoteroSearch').value || '').trim().toLowerCase();
    const items = state.zoteroPick.items.filter((it) => {
      if (!q) return true;
      return `${it.title || ''} ${it.creator || ''} ${it.year || ''}`.toLowerCase().includes(q);
    });
    if (!items.length) {
      box.innerHTML = '<div class="zotero-empty">没有匹配的文献，换个关键词试试。</div>';
      return;
    }
    items.forEach((it) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'zotero-item' + (state.zoteroPick.selected && state.zoteroPick.selected.key === it.key ? ' selected' : '');
      b.dataset.key = it.key;
      const strong = document.createElement('strong');
      strong.textContent = it.title || '（无标题）';
      const span = document.createElement('span');
      span.textContent = [it.creator, it.year, it.itemType].filter(Boolean).join(' · ');
      b.appendChild(strong);
      b.appendChild(span);
      b.addEventListener('click', () => selectZoteroItem(it.key));
      box.appendChild(b);
    });
  }

  async function selectZoteroItem(key) {
    const item = state.zoteroPick.items.find((it) => it.key === key);
    if (!item) return;
    state.zoteroPick.selected = item;
    state.zoteroPick.attachments = [];
    state.zoteroPick.attachment = null;
    $('zoteroConfirm').disabled = true;
    $('zoteroError').textContent = '';
    renderZoteroList();
    $('zoteroAttachments').innerHTML = '<div class="zotero-empty">正在读取 PDF 附件…</div>';
    const res = await api(`/api/zotero/item/${encodeURIComponent(key)}`);
    const data = res.data || {};
    if (!res.ok || data.ok === false) {
      $('zoteroError').textContent = data.error || '读取附件失败';
      $('zoteroAttachments').innerHTML = '<div class="zotero-empty">读取 PDF 附件失败。</div>';
      return;
    }
    state.zoteroPick.attachments = data.attachments || [];
    // Prefer the original paper PDF over an earlier translation/annotation
    // attachment (those titles contain 详解版, zh-CN, mono/dual, etc.).
    const local = state.zoteroPick.attachments.filter((a) => a.exists);
    const original = local.find((a) => {
      const t = String(a.title || '').toLowerCase();
      return t === 'pdf' || t.includes('full text');
    }) || local.find((a) => !/详解|zh-cn|mono|dual|siliconflow/i.test(String(a.filename || '')));
    state.zoteroPick.attachment = original || local[0] || null;
    renderZoteroAttachments();
  }

  function renderZoteroAttachments() {
    const box = $('zoteroAttachments');
    box.innerHTML = '';
    const atts = state.zoteroPick.attachments;
    if (!state.zoteroPick.selected) {
      box.innerHTML = '<div class="zotero-empty">先选一篇文献</div>';
      return;
    }
    if (!atts.length) {
      box.innerHTML = '<div class="zotero-empty">这篇文献下没有 PDF 附件。可以在 Zotero 里给它挂上 PDF 后再试。</div>';
      return;
    }
    atts.forEach((att) => {
      const label = document.createElement('label');
      label.className = 'zotero-attach';
      label.style.opacity = att.exists ? '1' : '.55';
      const radio = document.createElement('input');
      radio.type = 'radio';
      radio.name = 'zoteroAttachment';
      radio.disabled = !att.exists;
      radio.checked = !!state.zoteroPick.attachment && state.zoteroPick.attachment.key === att.key;
      radio.addEventListener('change', () => {
        state.zoteroPick.attachment = att;
        $('zoteroConfirm').disabled = false;
      });
      const text = document.createElement('div');
      const strong = document.createElement('strong');
      strong.textContent = att.title || att.filename;
      const span = document.createElement('span');
      span.textContent = att.exists ? att.filename : `本机未找到文件：${att.filename}`;
      text.appendChild(strong);
      text.appendChild(span);
      label.appendChild(radio);
      label.appendChild(text);
      box.appendChild(label);
    });
    $('zoteroConfirm').disabled = !state.zoteroPick.attachment;
  }

  function confirmZotero() {
    const item = state.zoteroPick.selected;
    const att = state.zoteroPick.attachment;
    if (!item || !att || !att.path) return;
    state.zoteroKey = item.key;
    state.zoteroTitle = item.title || '';
    state.zoteroCreator = item.creator || '';
    state.zoteroPath = att.path;
    setPdfPath(att.path);
    renderZoteroPicked();
    closeZoteroModal();
    toast(`已选 Zotero 文献：${item.title}`);
  }

  // ------------------------------------------------------------------ file pickers & path
  async function pickFile(kind, targetInput, onChange) {
    const button = kind === 'pdf' ? $('pickPdf') : $('pickOut');
    const oldText = button.textContent;
    button.disabled = true;
    button.textContent = '选择中…';
    const res = await api('/api/pick', { method: 'POST', body: JSON.stringify({ kind }) });
    button.disabled = false;
    button.textContent = oldText;
    if (!res.ok) {
      toast(res.data.error || '无法打开选择窗口', true);
      return;
    }
    const path = (res.data.path || '').trim();
    if (!path) return; // cancelled
    targetInput.value = path;
    onChange(path);
  }

  function setPdfPath(path) {
    path = path.trim();
    if (state.zoteroKey && path !== state.zoteroPath) clearZotero();
    state.pdfPath = path;
    localStorage.setItem('zb_pdf_path', state.pdfPath);
    $('pdfPath').value = state.pdfPath;
  }

  // ------------------------------------------------------------------ start / job
  async function requestStart(agree) {
    if (state.submitting) return;
    const path = $('pdfPath').value.trim();
    if (!path) { toast('先选一篇 PDF 论文', true); $('pdfPath').focus(); return; }
    if (!state.model) return;
    if (!state.engine.engine_ready) {
      toast('翻译引擎没有找到，请先检查安装目录', true);
      return;
    }
    if (!state.model.ready) {
      const p = state.providers[state.model.provider] || {};
      toast(p.auto_bridge
        ? (p.bridge_message || `「${state.model.provider_name}」还没登录，请先到 DSH 登录 WorkBuddy。`)
        : `「${state.model.provider_name}」通道还没配置，先填好接口和密钥`, true);
      openSettings();
      return;
    }
    if (state.pdfPath !== path) setPdfPath(path);
    const body = {
      path,
      provider: state.model.provider,
      model_id: state.model.model_id,
      mode: state.cfg.mode,
      effort: state.cfg.effort,
      output_dir: $('outputDir').value.trim(),
      pages: $('pages').value.trim(),
      auto_qa: !!state.cfg.auto_qa,
      auto_deepnote: !!state.cfg.auto_deepnote,
      agree_paid: !!agree,
      zotero: state.zoteroKey
        ? { key: state.zoteroKey, creator: state.zoteroCreator, title: state.zoteroTitle }
        : null,
    };
    state.submitting = true;
    renderStartControls();
    let res;
    try {
      res = await api('/api/start', { method: 'POST', body: JSON.stringify(body) });
    } finally {
      state.submitting = false;
      renderStartControls();
    }
    if (res.status === 409 && res.data.code === 'paid_required') {
      openPaid(res.data);
      return;
    }
    if (!res.ok) {
      toast(res.data.error || '启动翻译失败', true);
      return;
    }
    if (res.data.queued) {
      toast(res.data.message || '已加入翻译队列');
      refreshQueue();
      return;
    }
    const snapshot = await refreshQueue();
    if (!(snapshot && snapshot.active && snapshot.active.job_id === res.data.job_id) && state.jobId !== res.data.job_id) {
      beginJob(res.data.job_id, res.data.out_dir);
    }
  }

  function renderStartControls() {
    const startBtn = $('startBtn');
    if (state.submitting) {
      startBtn.disabled = true;
      startBtn.textContent = '提交中…';
    } else {
      startBtn.disabled = false;
      const active = state.queue.active;
      const waiting = (state.queue.waiting || []).length;
      startBtn.textContent = active || waiting ? '加入排队' : '开始翻译';
    }
    const hasActive = !!state.queue.active;
    state.running = hasActive;
    $('cancelBtn').hidden = !hasActive;
    $('cancelBtn').disabled = false;
  }

  function queueMetaText(item) {
    const mode = item.mode === 'deep' ? '深度版' : '简约版';
    const model = item.model_name || item.model_id || '';
    const pages = item.pages_label || '全部页';
    return [mode, model, pages].filter(Boolean).join(' · ');
  }

  function renderQueue() {
    const q = state.queue;
    const active = q.active;
    const waiting = q.waiting || [];
    const recent = q.recent || [];
    let summary = '';
    if (active) summary += '正在执行 1 项';
    if (waiting.length) summary += (summary ? '，' : '') + `等待 ${waiting.length} 项`;
    if (!summary) summary = q.paused ? '队列已暂停' : '当前没有运行或排队任务';
    $('queueSub').textContent = summary;
    $('queuePauseBtn').hidden = !!q.paused || (!active && !waiting.length);
    $('queueResumeBtn').hidden = !q.paused;
    const pauseNote = $('queuePauseNote');
    pauseNote.hidden = !q.paused;
    pauseNote.textContent = q.paused
      ? (q.pause_reason || '队列已暂停：当前任务会继续跑完，但下一项不会自动开始。')
      : '';

    const parts = [];
    if (active) {
      const viewing = state.jobId === active.job_id;
      const stage = statusTitleFor(active.status || 'running', active.stage);
      const meta = [queueMetaText(active), stage, active.progress != null ? `${active.progress}%` : '']
        .filter(Boolean).join(' · ');
      parts.push(`
        <div class="queue-item queue-item-active">
          <span class="queue-badge queue-badge-active">执行中</span>
          <div class="queue-main">
            <div class="queue-name">${esc(active.filename || active.src || '未命名论文')}</div>
            <div class="queue-meta">${esc(meta)}</div>
          </div>
          <div class="queue-actions">
            <button type="button" class="mini-btn" data-queue-action="queue-view" data-job-id="${esc(active.job_id)}" ${viewing ? 'disabled' : ''}>${viewing ? '查看中' : '查看日志'}</button>
          </div>
        </div>`);
    }
    waiting.slice().sort((a, b) => (a.position || 0) - (b.position || 0)).forEach((item) => {
      const pos = Number(item.position) || 0;
      parts.push(`
        <div class="queue-item queue-item-waiting">
          <span class="queue-badge">第 ${pos} 位</span>
          <div class="queue-main">
            <div class="queue-name">${esc(item.filename || item.src || '未命名论文')}</div>
            <div class="queue-meta">${esc(queueMetaText(item))}</div>
          </div>
          <div class="queue-actions">
            <button type="button" class="mini-btn" data-queue-action="queue-up" data-job-id="${esc(item.job_id)}" ${pos <= 1 ? 'disabled' : ''}>上移</button>
            <button type="button" class="mini-btn" data-queue-action="queue-down" data-job-id="${esc(item.job_id)}" ${pos >= waiting.length ? 'disabled' : ''}>下移</button>
            <button type="button" class="mini-btn queue-remove" data-queue-action="queue-remove" data-job-id="${esc(item.job_id)}">移除</button>
          </div>
        </div>`);
    });
    $('queueList').innerHTML = parts.join('');
    $('queueEmpty').hidden = !!active || waiting.length > 0 || recent.length > 0;

    const recentWrap = $('queueRecentWrap');
    if (!recent.length) {
      recentWrap.hidden = true;
      $('queueRecent').innerHTML = '';
    } else {
      recentWrap.hidden = false;
      $('queueRecent').innerHTML = recent.map((item) => {
        const status = item.status || item.state || 'done';
        const label = status === 'done' ? '完成' : status === 'error' ? '失败' : '已停止';
        const viewing = state.jobId === item.job_id;
        const meta = [queueMetaText(item), item.elapsed != null ? `用时 ${item.elapsed} 秒` : '']
          .filter(Boolean).join(' · ');
        return `
          <div class="queue-recent-item">
            <span class="queue-recent-status queue-recent-status-${esc(status)}">${label}</span>
            <div class="queue-main">
              <div class="queue-name">${esc(item.filename || item.src || '未命名论文')}</div>
              <div class="queue-meta">${esc(meta)}</div>
            </div>
            <button type="button" class="mini-btn" data-queue-action="queue-view" data-job-id="${esc(item.job_id)}" ${viewing ? 'disabled' : ''}>${viewing ? '查看中' : '查看日志'}</button>
          </div>`;
      }).join('');
    }
  }

  function applyQueue(data) {
    const prevActive = state.queue.active;
    state.queue = {
      paused: !!data.paused,
      pause_reason: data.pause_reason || '',
      active: data.active || null,
      waiting: Array.isArray(data.waiting) ? data.waiting : [],
      recent: Array.isArray(data.recent) ? data.recent : [],
      waiting_count: data.waiting_count || 0,
    };
    state.running = !!state.queue.active;
    renderQueue();
    renderStartControls();
    const active = state.queue.active;
    const prevId = prevActive ? prevActive.job_id : null;
    if (active && active.job_id !== prevId && state.jobId !== active.job_id) {
      if (prevId) toast(`开始下一项：${active.filename || '排队任务'}`);
      beginJob(active.job_id, active.out_dir);
    }
  }

  async function refreshQueue() {
    if (state.queueBusy) return null;
    const seq = ++state.queueSeq;
    const res = await api('/api/queue');
    if (seq !== state.queueSeq || state.queueBusy) return null;
    if (!res.ok) return null;
    applyQueue(res.data);
    return res.data;
  }

  async function queueAction(path, options) {
    if (state.queueBusy) return null;
    state.queueBusy = true;
    state.queueSeq += 1;
    let res;
    try {
      res = await api(path, options);
    } finally {
      state.queueBusy = false;
    }
    if (!res.ok) {
      toast(res.data.error || '队列操作失败', true);
      return null;
    }
    applyQueue(res.data);
    return res.data;
  }

  async function viewJob(jobId) {
    if (!jobId || state.jobId === jobId) return;
    clearTimeout(state.pollTimer);
    state.jobId = jobId;
    state.jobOffset = 0;
    state.jobDir = '';
    state.resultFiles = [];
    $('resultActions').hidden = true;
    $('resultActions').innerHTML = '';
    const logBox = $('logBox');
    logBox.textContent = '正在读取任务日志…';
    logBox.dataset.placeholder = '1';
    renderQueue();
    const res = await api(`/api/job/${encodeURIComponent(jobId)}?offset=0`);
    if (state.jobId !== jobId) return;
    if (!res.ok) {
      logBox.textContent = res.data.error || '读取任务日志失败';
      delete logBox.dataset.placeholder;
      toast(res.data.error || '读取任务失败', true);
      return;
    }
    const job = res.data;
    state.jobDir = job.out_dir;
    state.jobOffset = job.log_total || 0;
    logBox.textContent = '';
    delete logBox.dataset.placeholder;
    if (job.logs && job.logs.length) {
      appendLogs(job.logs);
    } else {
      logBox.dataset.placeholder = '1';
      logBox.textContent = '暂无日志';
    }
    updateStatus(job);
    if (job.status === 'done' || job.status === 'error' || job.status === 'cancelled') {
      if (job.result) renderResults(job.result);
    }
    renderQueue();
    if (job.status === 'running') pollJob(jobId);
  }

  function startQueuePolling() {
    clearTimeout(state.queueTimer);
    const tick = async () => {
      try {
        await refreshQueue();
      } finally {
        state.queueTimer = setTimeout(tick, 1500);
      }
    };
    tick();
  }

  function statusTitleFor(status, stage) {
    if (status === 'done') return '翻译完成';
    if (status === 'error') return '翻译失败';
    if (status === 'cancelled') return '已停止';
    return ({
      starting: '准备翻译', translating: '正在翻译', fixtext: '修复文本层', qa: '翻译质检中',
      deepnote: '生成精读资料', annotate: '生成白话批注', build: '排版批注 PDF',
      verify: '校验批注 PDF', attach: '挂回 Zotero',
    })[stage] || '处理中';
  }

  function beginJob(jobId, outDir) {
    clearTimeout(state.pollTimer);
    state.jobId = jobId;
    state.jobOffset = 0;
    state.resultFiles = [];
    renderStartControls();
    $('resultActions').hidden = true;
    $('resultActions').innerHTML = '';
    const logBox = $('logBox');
    logBox.textContent = '';
    logBox.dataset.placeholder = '1';
    updateStatus({
      status: 'running', stage: 'starting', progress: 3, elapsed: 0,
      message: `已创建任务，输出到 ${outDir || ''}`, log_total: 0, logs: [],
    });
    renderQueue();
    pollJob(jobId, 0);
  }

  function updateStatus(job) {
    const title = $('statusTitle');
    const dot = $('statusDot');
    const detail = $('statusDetail');
    const bar = $('progressBar');
    const meta = $('statusMeta');
    title.textContent = statusTitleFor(job.status, job.stage);
    const running = job.status === 'running';
    dot.className = 'status-dot' + (running ? ' running' : job.status === 'done' ? ' done' : job.status === 'error' ? ' error' : '');
    bar.style.width = `${Math.max(0, Math.min(100, job.progress || 0))}%`;
    bar.className = 'progress-bar' + (running ? ' running' : job.status === 'done' ? ' done' : job.status === 'error' ? ' error' : '');
    detail.textContent = job.message || '';
    detail.className = 'status-detail' + (job.status === 'done' ? ' success' : job.status === 'error' ? ' error' : '');
    meta.textContent = `${running ? '已用时' : '用时'} ${job.elapsed != null ? job.elapsed : 0} 秒`;
  }

  function appendLogs(lines) {
    if (!lines || !lines.length) return;
    const box = $('logBox');
    if (box.dataset.placeholder === '1') {
      box.textContent = '';
      delete box.dataset.placeholder;
    }
    const frag = document.createDocumentFragment();
    lines.forEach((line) => {
      const span = document.createElement('span');
      if (line.includes('✔')) span.className = 'log-ok';
      else if (/失败|异常|错误|error|Traceback/i.test(line)) span.className = 'log-error';
      span.textContent = line + '\n';
      frag.appendChild(span);
    });
    box.appendChild(frag);
    box.scrollTop = box.scrollHeight;
  }

  function renderResults(result) {
    const box = $('resultActions');
    if (!result) { box.hidden = true; return; }
    state.resultFiles = result.files || [];
    box.innerHTML = '';
    (result.files || []).forEach((file, index) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.textContent = file.label || (file.kind === 'pdf' ? '打开中文译文' : file.kind === 'qa' ? '打开质检报告' : '打开精读资料');
      if (file.kind === 'pdf' && index === 0) b.className = 'open-main';
      b.addEventListener('click', () => openPath(file.path));
      box.appendChild(b);
    });
    const folder = document.createElement('button');
    folder.type = 'button';
    folder.textContent = '打开输出文件夹';
    folder.addEventListener('click', () => openPath(result.out_dir || state.jobDir));
    box.appendChild(folder);
    box.hidden = false;
  }

  async function pollJob(jobId) {
    if (state.jobId !== jobId) return;
    const res = await api(`/api/job/${encodeURIComponent(jobId)}?offset=${state.jobOffset}`);
    if (state.jobId !== jobId) return;
    if (!res.ok) {
      if (res.status === 404) {
        updateStatus({ status: 'error', stage: 'error', progress: 100, elapsed: 0, message: '任务不存在或已过期，请重新开始。' });
        refreshQueue();
        return;
      }
      state.pollTimer = setTimeout(() => pollJob(jobId), 1200);
      return;
    }
    const job = res.data;
    state.jobDir = job.out_dir;
    state.jobOffset = job.log_total || state.jobOffset;
    updateStatus(job);
    appendLogs(job.logs);
    if (job.status === 'running') {
      state.pollTimer = setTimeout(() => pollJob(jobId), 650);
      return;
    }
    if (job.status === 'done') {
      renderResults(job.result);
      toast(job.warnings && job.warnings.length ? '翻译完成，有提醒请查看日志' : '翻译完成');
    } else if (job.status === 'error') {
      renderResults(job.result);
      toast(job.message || '翻译失败', true);
    }
    refreshQueue();
  }

  async function cancelJob() {
    const active = state.queue.active;
    if (!active) return;
    const btn = $('cancelBtn');
    btn.disabled = true;
    const res = await api(`/api/job/${encodeURIComponent(active.job_id)}/cancel`, { method: 'POST' });
    if (!res.ok) {
      btn.disabled = false;
      toast(res.data.error || '停止失败', true);
    } else {
      if (state.jobId === active.job_id) $('statusDetail').textContent = '正在停止翻译进程…';
      refreshQueue();
    }
  }

  async function openPath(path) {
    if (!path) return;
    const res = await api('/api/open', { method: 'POST', body: JSON.stringify({ path }) });
    if (!res.ok) toast(res.data.error || '打不开这个文件', true);
  }

  // ------------------------------------------------------------------ wiring
  function wire() {
    $('modelTrigger').addEventListener('click', () => {
      if (state.open) closeMenu(); else openMenu();
    });
    $('modelMenu').addEventListener('click', handleMenuClick);
    document.addEventListener('mousedown', (event) => {
      if (!state.open) return;
      const menu = $('modelMenu');
      const trigger = $('modelTrigger');
      if (!menu.contains(event.target) && !trigger.contains(event.target)) closeMenu();
    });
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      if (state.open) closeMenu();
      else if (!$('zoteroModal').hidden) closeZoteroModal();
      else if (!$('paidModal').hidden) closePaid();
      else if (!$('settingsModal').hidden) closeSettings();
    });
    window.addEventListener('resize', () => { if (state.open) closeMenu(); });

    document.querySelectorAll('.mode-card').forEach((btn) => {
      btn.addEventListener('click', () => selectMode(btn.dataset.mode));
    });

    $('pickPdf').addEventListener('click', () => pickFile('pdf', $('pdfPath'), setPdfPath));
    $('pickOut').addEventListener('click', () => pickFile('folder', $('outputDir'), () => queuePrefsSave()));
    $('pdfPath').addEventListener('input', () => setPdfPath($('pdfPath').value));
    $('pickZotero').addEventListener('click', openZoteroModal);
    $('clearZotero').addEventListener('click', () => {
      clearZotero();
      toast('已取消挂回 Zotero，PDF 仍保留');
    });
    $('zoteroClose').addEventListener('click', closeZoteroModal);
    $('zoteroCancel').addEventListener('click', closeZoteroModal);
    $('zoteroReload').addEventListener('click', loadZoteroItems);
    $('zoteroConfirm').addEventListener('click', confirmZotero);
    $('zoteroSearch').addEventListener('input', renderZoteroList);
    $('zoteroModal').addEventListener('mousedown', (event) => {
      if (event.target === $('zoteroModal')) closeZoteroModal();
    });

    let prefsTimer = null;
    const queuePrefsSave = () => {
      clearTimeout(prefsTimer);
      prefsTimer = setTimeout(() => {
        state.cfg.pages = $('pages').value.trim();
        state.cfg.output_dir = $('outputDir').value.trim();
        savePrefs({ pages: state.cfg.pages, output_dir: state.cfg.output_dir });
      }, 500);
    };
    $('pages').addEventListener('input', queuePrefsSave);
    $('outputDir').addEventListener('input', queuePrefsSave);

    $('startBtn').addEventListener('click', () => requestStart(false));
    $('cancelBtn').addEventListener('click', cancelJob);
    $('queuePauseBtn').addEventListener('click', async () => {
      const data = await queueAction('/api/queue/pause', { method: 'POST' });
      if (data) toast('队列已暂停：当前任务会继续跑完，下一项不会自动开始');
    });
    $('queueResumeBtn').addEventListener('click', async () => {
      const data = await queueAction('/api/queue/resume', { method: 'POST' });
      if (data) toast('队列已继续');
    });
    const handleQueueClick = async (event) => {
      const btn = event.target.closest('button[data-queue-action]');
      if (!btn || btn.disabled) return;
      const action = btn.dataset.queueAction;
      const jobId = btn.dataset.jobId || '';
      if (action === 'queue-view') {
        viewJob(jobId);
        return;
      }
      if (action === 'queue-up' || action === 'queue-down') {
        const direction = action === 'queue-up' ? 'up' : 'down';
        await queueAction(`/api/queue/${encodeURIComponent(jobId)}/move`, {
          method: 'POST',
          body: JSON.stringify({ direction }),
        });
        return;
      }
      if (action === 'queue-remove') {
        await queueAction(`/api/queue/${encodeURIComponent(jobId)}/remove`, { method: 'POST' });
      }
    };
    $('queueList').addEventListener('click', handleQueueClick);
    $('queueRecent').addEventListener('click', handleQueueClick);
    $('clearLogBtn').addEventListener('click', () => {
      const box = $('logBox');
      box.textContent = '';
      box.dataset.placeholder = '1';
    });

    $('settingsBtn').addEventListener('click', openSettings);
    $('settingsClose').addEventListener('click', closeSettings);
    $('settingsCancel').addEventListener('click', closeSettings);
    $('settingsSave').addEventListener('click', saveSettings);
    $('settingsBody').addEventListener('click', handleSettingsClick);
    $('settingsModal').addEventListener('mousedown', (event) => {
      if (event.target === $('settingsModal')) closeSettings();
    });

    $('paidCancel').addEventListener('click', closePaid);
    $('paidContinue').addEventListener('click', () => { closePaid(); requestStart(true); });
    $('paidModal').addEventListener('mousedown', (event) => {
      if (event.target === $('paidModal')) closePaid();
    });
  }

  document.addEventListener('DOMContentLoaded', () => {
    wire();
    loadBootstrap();
    startQueuePolling();
  });
})();
