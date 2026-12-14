'use strict';

const $ = (id) => document.getElementById(id);

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function svgIcon(name, cls) {
  const ns = 'http://www.w3.org/2000/svg';
  const s = document.createElementNS(ns, 'svg');
  if (cls) s.setAttribute('class', cls);
  const u = document.createElementNS(ns, 'use');
  u.setAttribute('href', '#' + name);
  s.appendChild(u);
  return s;
}

function btn(text, onClick, cls, iconName) {
  const b = el('button', cls || 'btn ghost sm');
  b.type = 'button';
  if (iconName) b.appendChild(svgIcon(iconName));
  if (text) b.appendChild(document.createTextNode(text));
  if (onClick) b.onclick = onClick;
  return b;
}

function fmtDate(iso, withTime) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  if (!withTime) return y + '-' + m + '-' + day;
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  return y + '-' + m + '-' + day + ' ' + hh + ':' + mm;
}

function todayLabel() {
  const d = new Date();
  const wk = ['日', '一', '二', '三', '四', '五', '六'][d.getDay()];
  return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0') + '（周' + wk + '）';
}

function fmtBytes(n) {
  if (typeof n !== 'number' || Number.isNaN(n)) return '—';
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1048576).toFixed(2) + ' MB';
}

let toastTimer = null;
function showToast(msg) {
  const box = $('toast');
  box.textContent = msg;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(function () { box.hidden = true; }, 2600);
}

async function copyText(text, successMsg) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = el('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    }
    showToast(successMsg || '✓ 已复制到剪贴板，直接 Ctrl+V 粘贴发给 AI');
    return true;
  } catch (err) {
    showToast('复制失败，请手动选中预览框复制');
    return false;
  }
}

/* ==================== 全局状态 ==================== */
const KIND_LABEL = {
  decision: '规矩与决定',
  handoff: '当前进度',
  preference: '习惯偏好',
  pitfall: '避坑提醒',
  fact: '背景与事实'
};

const KIND_COLOR = {
  decision: 'amber',
  handoff: 'blue',
  preference: 'green',
  pitfall: 'red',
  fact: ''
};

const SOURCE_TYPES = {
  jupyter: 'Jupyter 笔记',
  zotero: 'Zotero 文献',
  project_docs: '项目文档',
  office_folder: '办公资料夹'
};

const RESOLUTIONS = {
  keep_remote: '保留远端版本',
  keep_local: '保留本地版本',
  merged: '手动合并后保存',
  archive_both: '双方都归档'
};

const PAGE_META = {
  command: { title: '发给 AI', sub: '不管换什么 AI，一键带上你的背景、习惯和规矩直接开工' },
  profile: { title: '我的画像', sub: '像网页端长期记忆一样沉淀你的习惯、方向与项目，随时看随时改' },
  tools: { title: '小工具库', sub: '把本机资料、桌面整理、成果账本和后续扩展小工具集中在一处' },
  settings: { title: '设置与同步', sub: '接入更多 AI 工具、换电脑云盘同步及高级维护' }
};

const state = {
  page: 'command',
  tool: 'catalog',
  stab: 'platforms',
  overview: { memories: 0, versions: 0, scopes: [], kinds: {}, actors: [], conflicts: 0, pending: 0, open_sync_conflicts: 0, csrf_token: '' },
  uiPrefs: { theme: 'auto', custom_prompts: [], prompt_usage: {}, hidden_prompts: [] },
  allActive: [],
  globalItems: [],
  cmdScope: '',
  topIds: [],
  preset: 'coding',
  packData: null,
  userCardData: null,
  wakeupData: null,
  attachedFiles: [],
  memItems: [],
  selectedMid: null,
  editingMid: null,
  catalogItems: [],
  selectedCatalogId: null,
  catalogTotal: 0,
  inboxData: null,
  importReports: [],
  cloudState: null,
  cloudBusy: false,
  cloudDrafts: {},
  platformsList: [],
  selectedPlatformId: null,
  refreshId: 0,
  packReqId: 0,
  memReqId: 0,
  catReqId: 0,
  inboxReqId: 0,
  distillReqId: 0,
  portfolioReqId: 0,
  cloudReqId: 0,
  catalogTimer: null,
  memTimer: null
};

async function api(path, body, method) {
  const opts = { method: method || (body !== undefined ? 'POST' : 'GET'), credentials: 'same-origin', headers: {} };
  if (opts.method === 'POST' || opts.method === 'DELETE') {
    opts.headers['X-MemHub-CSRF'] = state.overview.csrf_token || '';
    if (body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
  }
  const resp = await fetch(path, opts);
  let payload = null;
  try { payload = await resp.json(); } catch (err) { payload = null; }
  if (!resp.ok || !payload || !payload.ok) {
    const err = new Error((payload && payload.error && payload.error.message) || ('请求失败（HTTP ' + resp.status + '）'));
    err.code = payload && payload.error && payload.error.code;
    err.data = payload && payload.data;
    throw err;
  }
  return payload.data;
}

/* ==================== 主题与界面偏好持久化 ==================== */
function applyTheme(theme) {
  const t = (theme === 'light' || theme === 'dark') ? theme : 'auto';
  document.documentElement.dataset.theme = t;
  document.querySelectorAll('[data-theme-choice]').forEach(function (b) {
    b.classList.toggle('active', b.dataset.themeChoice === t);
  });
}

async function saveUiPrefs() {
  try {
    state.uiPrefs = await api('/api/ui-prefs', state.uiPrefs, 'POST');
  } catch (err) {
    showToast('保存偏好失败：' + err.message);
  }
}

/* ==================== 内置动态快捷口令定义 ==================== */
function builtinPrompts() {
  return [
    {
      id: 'init_interview',
      category: '新手起步',
      title: '🌱 5 分钟访谈初始化我的记忆库',
      desc: '适合刚装好或想系统整理个人档案时：让 AI 问你几个简单问题并自动建档。',
      template:
        '今天是 {日期}。我想用本机 MemHub 建立一份长期个人记忆库，方便以后不管换什么 AI 都能快速了解我。\n' +
        '请你用轻松简短的访谈方式，分 1~2 轮问我以下几个问题（不用一次问太多，问完帮我整理并写入 MemHub）：\n' +
        '1. 我目前的身份、主攻研究/工作方向与近期阶段目标（写入 global 的 profile.identity）\n' +
        '2. 我平时常用的 AI 工具和各自的分工习惯（写入 global 的 profile.ai_stack）\n' +
        '3. 我手头正在推进的 1~3 个核心项目（写入 global 的 profile.projects 及各自项目作用域）\n' +
        '4. 我最看重的沟通风格与绝对不能踩的规矩红线（更新 user_card 与 hard_redlines）\n' +
        '如果你连着 MemHub MCP，请直接帮我调用 memory_record 写入；如果你是网页端 AI，请整理成标准 JSON 代码块方便我粘回 MemHub 一键导入。'
    },
    {
      id: 'sync_project_progress',
      category: '日常维护',
      title: '🔄 根据最新进展更新本项目记忆',
      desc: '干完一阶段活后点一下：让 AI 核对项目现状并自动刷新 MemHub 进度与决策。',
      template:
        '今天是 {日期}。请你先查看项目「{项目}」（目录：{目录}）当前的真实状态（如 README、STATUS/TODO 或最近 git 提交），再对比 MemHub 中已有记录：\n' +
        '{记忆摘要}\n' +
        '请帮我：\n' +
        '1. 用 memory_handoff 更新或补充当前正在推进的交接任务；\n' +
        '2. 如有新的重要决策或踩坑，用 memory_record / memory_supersede 沉淀下来；\n' +
        '3. 严禁编造任何未核实的指标或进度，改完告诉我更新了哪几条。'
    },
    {
      id: 'refresh_my_profile',
      category: '个人画像',
      title: '🪪 让 AI 自动刷新我的个人画像',
      desc: '把你最近新暴露的习惯、研究变化、新用的 AI 工具自动同步回本机长期画像。',
      template:
        '今天是 {日期}。请你回顾我们最近的协作与对话，结合我目前在 MemHub 中的个人画像：\n' +
        '{画像摘要}\n' +
        '如果发现我最近有新的沟通偏好、研究方向变化、新使用的 AI 工具分工、新项目或新红线，请像网页端长期记忆一样主动调用 memory_record / memory_supersede 帮我更新到 global 作用域的对应槽位（user_card / profile.identity / profile.ai_stack / profile.projects / hard_redlines），不要重复写入已有内容；只汇报实际新增或更新的项。'
    },
    {
      id: 'web_chat_harvest',
      category: '网页协同',
      title: '📥 把网页聊天结论转交桌面 AI 核实',
      desc: '在网页端聊完后，复制这段把关口令连同网页要点发给桌面 AI，核实去重后再沉淀，避免脏记忆入库。',
      template:
        '今天是 {日期}。下面是我刚在网页端 AI 围绕「{项目}」聊出的一些要点或回复，请你作为本机把关人帮我处理（目录：{目录}）：\n' +
        '1. 先结合本机项目文档与 MemHub 已有记忆做交叉核实与去重，不要盲信网页端未核实的推论；\n' +
        '2. 筛掉单次聊天的临时讨论和废话，只提炼真正有长期价值的决策、避坑、进度或个人习惯；\n' +
        '3. 值得长期保留的内容再帮我写入或更新到对应文档与 MemHub（有歧义先向我确认）。\n\n' +
        '【以下粘贴网页 AI 的要点或回复】\n'
    },
    {
      id: 'cleanup_memories',
      category: '记忆体检',
      title: '🩺 让 AI 帮我清理过时/重复记忆',
      desc: '当某个项目记多了感觉杂乱时，把清单丢给 AI 帮你合并精简、保持清爽。',
      template:
        '今天是 {日期}。请帮我对 MemHub 中「{项目}」的记忆做一次精简体检，目前有以下记录：\n' +
        '{记忆摘要}\n' +
        '请先用 memory_recall 核对详情，找出可以合并的重复条目、已经过时可以归档的旧记录，以及需要续写更新的条目。先给我一个简短的清理清单确认后再动手。'
    },
    {
      id: 'desktop_organize_prompt',
      category: '效率助手',
      title: '🧹 让 AI 帮我规划桌面文件整理',
      desc: '自动读取你桌面当前的散落文件清单，生成提示词让 AI 结合你的目录习惯给归位方案。',
      dynamicDesktop: true,
      template:
        '今天是 {日期}。我桌面上目前有以下散落文件，请结合我的项目习惯帮我规划它们分别适合归档到电脑里的什么位置、哪些可以直接删掉或暂留桌面：\n' +
        '{桌面清单}\n' +
        '请直接给出“文件名 → 建议去处与理由”的简洁清单，不要擅自移动文件。'
    }
  ];
}

function getEffectivePrompts() {
  const customMap = {};
  const extras = [];
  (state.uiPrefs.custom_prompts || []).forEach(function (c) {
    customMap[c.id] = c;
  });
  const builtins = builtinPrompts();
  const builtinIds = {};
  const merged = builtins.map(function (b) {
    builtinIds[b.id] = true;
    const override = customMap[b.id];
    if (override) {
      return Object.assign({}, b, {
        title: override.title,
        desc: override.desc || b.desc,
        template: override.template,
        category: override.category || b.category,
        customized: true
      });
    }
    return b;
  });

  // 自动融合存放在 global 作用域下的 AI 维护口令（slot="prompt.<id>"）
  const memPromptIds = {};
  state.globalItems.forEach(function (m) {
    if (!m.slot || m.slot.indexOf('prompt.') !== 0) return;
    const pid = m.slot.slice(7) || m.mid;
    memPromptIds[pid] = true;
    const cat = (m.tags || []).find(function (t) { return t !== '快捷口令'; }) || 'AI 维护';
    extras.push({
      id: pid,
      title: m.title,
      desc: '由 ' + m.actor + ' 自动同步维护 · 更新于 ' + fmtDate(m.created_at),
      template: m.body,
      category: cat,
      aiManaged: true,
      memItem: m
    });
  });

  (state.uiPrefs.custom_prompts || []).forEach(function (c) {
    if (!builtinIds[c.id] && !memPromptIds[c.id]) {
      extras.push(Object.assign({}, c, { isCustom: true }));
    }
  });
  const all = merged.concat(extras);
  const usage = state.uiPrefs.prompt_usage || {};
  const isEmpty = !state.overview.memories;

  all.sort(function (a, b) {
    if (isEmpty && a.id === 'init_interview') return -1;
    if (isEmpty && b.id === 'init_interview') return 1;
    const ua = usage[a.id] ? usage[a.id].count : 0;
    const ub = usage[b.id] ? usage[b.id].count : 0;
    if (ub !== ua) return ub - ua;
    const ta = usage[a.id] ? usage[a.id].last_used_at || '' : '';
    const tb = usage[b.id] ? usage[b.id].last_used_at || '' : '';
    if (tb !== ta) return tb > ta ? 1 : -1;
    if (Boolean(b.aiManaged) !== Boolean(a.aiManaged)) return b.aiManaged ? 1 : -1;
    return 0;
  });
  return all;
}

function scopeHintsMap() {
  const hints = Object.create(null);
  state.overview.scopes.forEach(function (s) { hints[s.scope] = s.paths || []; });
  return hints;
}

function buildMemorySummaryText(scopeName) {
  const rows = state.allActive.filter(function (m) {
    return !scopeName || m.scope === scopeName;
  });
  if (!rows.length) return '（当前暂无记录）';
  return rows.slice(0, 15).map(function (m) {
    return '- [' + (KIND_LABEL[m.kind] || m.kind) + (m.pinned ? '·置顶' : '') + '] ' + m.title + '（' + fmtDate(m.created_at) + '）';
  }).join('\n');
}

function buildProfileSummaryText() {
  if (!state.globalItems.length) return '（当前全局个人画像尚未建立）';
  return state.globalItems.map(function (m) {
    const tag = m.visibility === 'private' ? '[仅本机]' : '[可外发]';
    const preview = m.body.length > 140 ? m.body.slice(0, 140) + '…' : m.body;
    return '- ' + tag + ' ' + m.title + (m.slot ? ' (' + m.slot + ')' : '') + '：' + preview.replace(/\n+/g, ' ');
  }).join('\n');
}

async function resolvePromptText(promptObj) {
  const scopeName = state.cmdScope || 'global';
  const dirs = scopeHintsMap()[state.cmdScope] || [];
  const directory = dirs.length > 1 ? $('cmdPath').querySelector('select').value : dirs[0];
  if (dirs.length > 1 && !directory && promptObj.template.includes('{目录}')) {
    $('cmdPath').querySelector('select').focus();
    showToast('请先在项目栏选择本次使用的目录');
    return null;
  }
  let desktopText = '（请先检查桌面目录）';
  if (promptObj.dynamicDesktop || promptObj.template.indexOf('{桌面清单}') !== -1) {
    try {
      const scan = await api('/api/inbox/scan');
      state.inboxData = scan;
      if (scan.items && scan.items.length) {
        desktopText = '桌面路径：' + scan.desktop_dir + '\n' + scan.items.map(function (it) {
          const name = it.src_path.split(/[\\/]/).pop();
          return '- ' + name + '（类型：' + it.category + '，大小：' + fmtBytes(it.file_size) + '）';
        }).join('\n');
      } else {
        desktopText = '桌面路径：' + scan.desktop_dir + '（当前顶层没有散落文件！）';
      }
    } catch (err) {
      desktopText = '（读取桌面清单失败：' + err.message + '）';
    }
  }
  return promptObj.template
    .replace(/\{日期\}/g, todayLabel())
    .replace(/\{项目\}/g, () => scopeName)
    .replace(/\{目录\}/g, () => directory || '当前工作区目录')
    .replace(/\{记忆摘要\}/g, buildMemorySummaryText(state.cmdScope))
    .replace(/\{画像摘要\}/g, buildProfileSummaryText())
    .replace(/\{桌面清单\}/g, desktopText);
}

function showPromptResult(title, text, tip) {
  openModal(title, function (box) {
    box.appendChild(el('div', 'alert ok', tip || '✓ 已复制到剪贴板，切到任意 AI 对话框按 Ctrl+V 即可发送。'));
    box.appendChild(el('pre', 'code-box', text));
    $('modalSubmit').textContent = '再次复制并关闭';
    return async function () {
      await copyText(text, '✓ 已再次复制');
    };
  });
}

async function usePrompt(promptObj, options) {
  const opts = options || {};
  const trackUsage = opts.trackUsage !== false;
  const text = await resolvePromptText(promptObj);
  if (text === null) return;
  const ok = await copyText(text, '✓ 已复制提示词，切到 AI 对话框 Ctrl+V 发送即可');
  showPromptResult('提示词已就绪 · ' + promptObj.title, text);
  if (ok && trackUsage) {
    const usage = Object.assign({}, state.uiPrefs.prompt_usage || {});
    const prev = usage[promptObj.id] || { count: 0, last_used_at: '' };
    usage[promptObj.id] = { count: prev.count + 1, last_used_at: new Date().toISOString() };
    state.uiPrefs = Object.assign({}, state.uiPrefs, { prompt_usage: usage });
    renderPromptGrid();
    saveUiPrefs();
  }
}

/* ==================== 导航与路由 ==================== */
window.MemHubBridge = {
  getCsrf: () => state.overview.csrf_token,
  getScopes: () => activeProjectScopes().map(s => Object.assign({}, s, {display_name: projectLabel(s)})),
  copyText,
  showToast
};

function navigate(page) {
  if (!PAGE_META[page]) page = 'command';
  state.page = page;
  if (page !== 'tools' && window.MemHubRoundtable) window.MemHubRoundtable.setActive(false);
  $('pageTitle').textContent = PAGE_META[page].title;
  $('pageSub').textContent = PAGE_META[page].sub;
  document.querySelectorAll('.nav button[data-page]').forEach(function (b) {
    b.setAttribute('aria-current', b.dataset.page === page ? 'page' : 'false');
    if (b.dataset.page !== page) b.removeAttribute('aria-current');
  });
  Object.keys(PAGE_META).forEach(function (k) {
    $('page-' + k).hidden = k !== page;
  });
  if (page === 'command') {
    loadContextPack();
  } else if (page === 'profile') {
    renderProfileCards();
    loadMemories();
  } else if (page === 'tools') {
    switchTool(state.tool);
  } else if (page === 'settings') {
    switchSettingsTab(state.stab);
  }
}

function switchTool(toolName) {
  const tools = ['catalog', 'inbox', 'portfolio', 'roundtable'];
  if (tools.indexOf(toolName) === -1) toolName = 'catalog';
  state.tool = toolName;
  document.querySelectorAll('.tool-tile[data-tool]').forEach(function (b) {
    b.setAttribute('aria-selected', b.dataset.tool === toolName ? 'true' : 'false');
  });
  tools.forEach(function (t) {
    $('tool-' + t).hidden = t !== toolName;
  });
  if (window.MemHubRoundtable) window.MemHubRoundtable.setActive(state.page === 'tools' && toolName === 'roundtable');
  if (toolName === 'catalog') searchCatalog();
  if (toolName === 'inbox') refreshInbox();
  if (toolName === 'portfolio') loadPortfolio(false);
}

function switchSettingsTab(tab) {
  state.stab = tab;
  document.querySelectorAll('#settingsTabs button[data-stab]').forEach(function (b) {
    b.setAttribute('aria-pressed', b.dataset.stab === tab ? 'true' : 'false');
  });
  ['platforms', 'cloud', 'advanced'].forEach(function (t) {
    $('stab-' + t).hidden = t !== tab;
  });
  if (tab === 'platforms') loadPlatforms();
  if (tab === 'cloud') loadCloud();
  if (tab === 'advanced') loadMdConflicts();
}

/* ==================== 数据总刷新 ==================== */
async function refreshAll() {
  const id = ++state.refreshId;
  $('refreshText').textContent = '刷新中…';
  try {
    const results = await Promise.all([
      api('/api/overview'),
      api('/api/ui-prefs'),
      api('/api/memories?status=active&limit=100'),
      api('/api/wakeup'),
      api('/api/user-card'),
      api('/api/catalog/search?limit=1').catch(function () { return { items: [] }; })
    ]);
    if (id !== state.refreshId) return;
    state.overview = results[0];
    state.topIds = projectOrder(activeProjectScopes(), state.topIds);
    state.uiPrefs = results[1];
    state.allActive = results[2].items || [];
    state.globalItems = state.allActive.filter(function (m) { return m.scope === 'global'; });
    state.wakeupData = results[3];
    state.userCardData = results[4];

    applyTheme(state.uiPrefs.theme);
    $('onlineDot').classList.add('online');
    $('sidebarStats').textContent = state.overview.memories + ' 条记忆 · ' + state.overview.versions + ' 个版本';

    const issueCount = (state.overview.conflicts || 0) + (state.overview.open_sync_conflicts || 0);
    $('settingsBadge').hidden = issueCount === 0;
    $('settingsBadge').textContent = String(issueCount);

    populateScopeControls();
    renderDynamicBanner();
    renderCommandStats();
    renderPromptGrid();
    renderAttachedFiles();

    const copyCardBtn = $('copyUserCardQuick');
    const cardReady = Boolean(state.userCardData && state.userCardData.items && state.userCardData.items.length && state.userCardData.markdown);
    copyCardBtn.disabled = !cardReady;
    copyCardBtn.title = cardReady ? '一键复制 300 字个人说明书发给任意 AI' : (state.userCardData && state.userCardData.excluded_private ? '个人说明书当前为仅本机私有，不可外发' : '尚未建立个人说明书');

    if (state.page === 'command') loadContextPack();
    if (state.page === 'profile') { renderProfileCards(); loadMemories(); }
    if (state.page === 'tools') switchTool(state.tool);
    if (state.page === 'settings') switchSettingsTab(state.stab);
  } catch (err) {
    if (id !== state.refreshId) return;
    $('onlineDot').classList.remove('online');
    $('sidebarStats').textContent = '连接异常：' + err.message;
    showToast('刷新失败：' + err.message);
  } finally {
    if (id === state.refreshId) $('refreshText').textContent = '刷新';
  }
}

function allProjectScopes() {
  return state.overview.scopes.filter(s => s.scope !== 'global' && !s.scope.startsWith('domain:'));
}

function activeProjectScopes() {
  return allProjectScopes().filter(s => !s.archived_at);
}

// 只在 overview 更新时根据真实版本活动排位，等时沿用原顺序。点击和翻阅均不写入顺序。
function projectOrder(projects, previous) {
  const ranks = new Map(previous.map((id, index) => [id, index + 1]));
  const rank = s => ranks.get(s.scope) || Infinity;
  const recent = s => s.actors && s.actors.length ? s.actors[0].last_active_at : '';
  return projects.slice().sort(function (a, b) {
    return Number(!!b.pinned) - Number(!!a.pinned) ||
      (!a.pinned && recent(b).localeCompare(recent(a))) ||
      rank(a) - rank(b) || a.scope.localeCompare(b.scope);
  }).map(s => s.scope);
}

function topProjectScopes() {
  const byId = new Map(activeProjectScopes().map(s => [s.scope, s]));
  const ordered = state.topIds.map(id => byId.get(id)).filter(Boolean);
  return ordered.filter(s => s.pinned).concat(ordered.filter(s => !s.pinned).slice(0, 6));
}

function projectDetail(s) {
  const name = s.display_name || s.scope;
  const same = state.overview.scopes.filter(p => (p.display_name || p.scope) === name);
  if (same.length < 2) return '';
  const suffix = p => p.paths && p.paths.length ? readablePath(p.paths[0]).split(/[\\/]/).slice(-2).join('/') :
    (p.actors && p.actors.length ? fmtDate(p.actors[0].last_active_at) : '');
  const detail = suffix(s);
  return same.some(p => p.scope !== s.scope && suffix(p) === detail) ? s.scope : detail || '纯主题';
}

// 纯文本选项需独立可辨，项目行和顶栏则把消歧信息放进单独的标签。
function projectLabel(s) {
  return [s.display_name || s.scope, projectDetail(s)].filter(Boolean).join(' · ');
}

function appendProjectDetail(container, project) {
  const detail = projectDetail(project);
  if (detail) container.appendChild(el('span', 'project-detail', detail));
}

function scopeLabel(id) {
  const item = state.overview.scopes.find(s => s.scope === id);
  return item ? projectLabel(item) : id;
}

function selectCommandScope(id) {
  state.cmdScope = id;
  populateScopeControls();
  renderDynamicBanner();
  renderCommandStats();
  renderPromptGrid();
  loadContextPack();
}

function pathControl(scope, onSelect) {
  const project = state.overview.scopes.find(s => s.scope === scope);
  const paths = project && project.paths;
  const control = el('div', 'row wrap gap-xs path-control');
  if (!paths || !paths.length) return control;
  control.onclick = e => e.stopPropagation();
  const select = el('select', 'select-sm');
  select.setAttribute('aria-label', '选择关联路径');
  if (paths.length > 1) {
    const empty = el('option', '', '选择关联目录');
    empty.value = '';
    select.appendChild(empty);
    paths.forEach(function (path) {
      const option = el('option', '', readablePath(path));
      option.value = path;
      select.appendChild(option);
    });
    control.appendChild(select);
  }
  const copy = btn('复制当前路径', async function () {
    const path = paths.length === 1 ? paths[0] : select.value;
    if (await copyText(readablePath(path), '路径已复制')) copy.textContent = '已复制路径';
    else copy.textContent = '复制失败，请手动复制';
    setTimeout(function () { copy.textContent = '复制当前路径'; }, 1800);
  });
  copy.title = paths.map(readablePath).join('\n');
  copy.disabled = paths.length > 1;
  select.onchange = function () {
    copy.disabled = !select.value;
    if (onSelect) onSelect(select.value);
  };
  control.appendChild(copy);
  return control;
}

function renderCommandPath() {
  const scope = state.cmdScope;
  const paths = (scopeHintsMap()[scope] || []).map(readablePath);
  const box = $('cmdPath');
  const target = $('airdropTargetDir');
  const signature = JSON.stringify([scope, paths]);
  if (box.dataset.binding === signature) return;
  box.dataset.binding = signature;
  const control = pathControl(scope, function (path) {
    target.value = readablePath(path);
    $('airdropSubmit').disabled = !path;
    $('airdropResult').textContent = '';
  });
  box.replaceChildren(control);
  const options = paths.map(p => el('option', '', p));
  $('airdropPaths').replaceChildren.apply($('airdropPaths'), options);
  target.value = paths.length === 1 ? paths[0] : '';
  $('airdropSubmit').disabled = !target.value;
  $('airdropResult').textContent = '';
}

function populateScopeControls() {
  const allScopes = state.overview.scopes;
  const scopes = allScopes.filter(s => !s.archived_at);
  const projects = activeProjectScopes();
  const names = scopes.map(s => s.scope);
  if (state.cmdScope && names.indexOf(state.cmdScope) === -1) state.cmdScope = '';

  const pills = $('cmdScopePills');
  const pill = function (id, label) {
    const b = btn(label, function () { selectCommandScope(id); }, 'pill-btn');
    b.setAttribute('aria-pressed', String(state.cmdScope === id));
    return b;
  };
  const nodes = [pill('', '全部项目')];
  topProjectScopes().forEach(function (s) {
    const button = pill(s.scope, (s.pinned ? '★ ' : '') + (s.display_name || s.scope) + ' (' + s.active_count + ')');
    appendProjectDetail(button, s);
    nodes.push(button);
  });
  pills.replaceChildren.apply(pills, nodes);
  renderCommandPath();

  // 记忆浏览可进入历史项目，独立保留当前筛选。
  ['memScope', 'feedbackScope', 'portfolioScope'].forEach(function (selId) {
    const sel = $(selId);
    const prev = sel.value;
    const opts = [el('option', '', '全部项目')];
    opts[0].value = '';
    const choices = selId === 'memScope' ? allScopes : scopes;
    choices.forEach(function (s) {
      const name = s.scope === 'global' ? '全局习惯 (global)' : projectLabel(s);
      const o = el('option', '', name + (s.archived_at ? ' · 已归档' : ' · ' + s.active_count));
      o.value = s.scope;
      opts.push(o);
    });
    sel.replaceChildren.apply(sel, opts);
    if (choices.some(s => s.scope === prev)) sel.value = prev;
  });

  // domain:* 领域工作流下拉
  const pb = $('optPlaybook');
  const prevPb = pb.value;
  const domains = scopes.filter(function (s) { return s.scope.startsWith('domain:'); });
  const pbOpts = [el('option', '', domains.length ? '不附加领域方法' : '暂无 domain:* 领域方法')];
  pbOpts[0].value = '';
  domains.forEach(function (s) {
    const o = el('option', '', s.display_name || s.scope);
    o.value = s.scope;
    pbOpts.push(o);
  });
  pb.replaceChildren.apply(pb, pbOpts);
  pb.disabled = domains.length === 0;
  if (domains.some(function (d) { return d.scope === prevPb; })) pb.value = prevPb;

  // 新建弹窗的 datalist
  const dl = $('qaScopeOptions');
  const dlOpts = ['global'].concat(names.filter(function (n) { return n !== 'global'; })).map(function (n) {
    const o = el('option');
    o.value = n;
    o.label = scopeLabel(n);
    return o;
  });
  dl.replaceChildren.apply(dl, dlOpts);

  // 演员筛选
  const actorSel = $('memActor');
  const prevActor = actorSel.value;
  const actorOpts = [el('option', '', '全部来源')];
  actorOpts[0].value = '';
  (state.overview.actors || []).forEach(function (a) {
    const o = el('option', '', a);
    o.value = a;
    actorOpts.push(o);
  });
  actorSel.replaceChildren.apply(actorSel, actorOpts);
  if ((state.overview.actors || []).indexOf(prevActor) !== -1) actorSel.value = prevActor;

  // 合并项目按钮可用性
  $('mergeScopeBtn').disabled = projects.length < 2;
}

/* ==================== 首页：动态建议横幅 + 统计卡 + 上下文打包 ==================== */
function renderDynamicBanner() {
  const box = $('dynamicBanner');
  box.className = 'banner';
  const prompts = getEffectivePrompts();
  const findP = function (id) { return prompts.find(function (x) { return x.id === id; }); };

  // 1. 空库新手引导
  if (!state.overview.memories) {
    box.className = 'banner welcome';
    const copy = el('div', 'banner-copy');
    copy.appendChild(el('strong', '', '🌱 欢迎使用 MemHub · 5 分钟让所有 AI 都认识你'));
    copy.appendChild(el('span', '', '现在库里还是空的，不需要手写表单——点右侧按钮复制一段访谈提示词，发给已接入的 AI，让 AI 帮你自动整理第一批个人画像和项目记忆。'));
    const actions = el('div', 'row wrap gap-xs');
    actions.appendChild(btn('📋 复制新手初始化提示词', function () { usePrompt(findP('init_interview'), { trackUsage: false }); }, 'btn primary'));
    actions.appendChild(btn('手动记一条', function () { openQuickAdd(); }, 'btn ghost'));
    box.replaceChildren(copy, actions);
    box.hidden = false;
    return;
  }

  // 2. 有冲突优先提示
  const totalConflicts = (state.overview.conflicts || 0) + (state.overview.open_sync_conflicts || 0);
  if (totalConflicts > 0) {
    const copy = el('div', 'banner-copy');
    copy.appendChild(el('strong', '', '⚠️ 有 ' + totalConflicts + ' 条同步冲突待你拍板'));
    copy.appendChild(el('span', '', '建议先对照保留正确版本，避免后续同步受阻。'));
    box.replaceChildren(copy, btn('去处理冲突', function () {
      state.stab = state.overview.open_sync_conflicts ? 'cloud' : 'advanced';
      navigate('settings');
    }, 'btn primary sm'));
    box.hidden = false;
    return;
  }

  // 3. 个人画像还缺关键维度时温和引导补全
  const hasSlot = function (slotName) { return state.globalItems.some(function (m) { return m.slot === slotName; }); };
  const missingProfile = !hasSlot('profile.identity') || !hasSlot('profile.ai_stack') || !hasSlot('user_card');
  if (missingProfile) {
    const copy = el('div', 'banner-copy');
    copy.appendChild(el('strong', '', '🪪 你的个人画像还可以更丰满（今天 ' + todayLabel() + '）'));
    copy.appendChild(el('span', '', '补齐「我是谁与研究方向」「常用 AI 分工」后，每次换新 AI 都能 1 秒懂你。'));
    const actions = el('div', 'row wrap gap-xs');
    actions.appendChild(btn('📋 生成画像补全提示词', function () { usePrompt(findP('refresh_my_profile'), { trackUsage: false }); }, 'btn primary sm'));
    actions.appendChild(btn('去「我的画像」看看', function () { navigate('profile'); }, 'btn ghost sm'));
    box.replaceChildren(copy, actions);
    box.hidden = false;
    return;
  }

  // 4. 默认温和展示今天状态与活跃交接快捷入口
  const handoffs = (state.wakeupData && state.wakeupData.active_handoffs) || [];
  if (handoffs.length) {
    const h = handoffs[0];
    const copy = el('div', 'banner-copy');
    copy.appendChild(el('strong', '', '📌 今天是 ' + todayLabel() + ' · 手头正在推进：[' + scopeLabel(h.scope) + '] ' + h.title));
    copy.appendChild(el('span', '', '点右侧一键切到该项目并进入「新窗口接手进度」模式，随时交给任意 AI 接着干。'));
    box.replaceChildren(copy, pathControl(h.scope), btn('一键接力这个任务', function () {
      state.cmdScope = h.scope;
      selectPreset('quick_handoff');
      populateScopeControls();
      renderCommandStats();
      loadContextPack();
      showToast('已切换到「' + scopeLabel(h.scope) + '」的接手模式，点下方按钮直接复制');
    }, 'btn primary sm'));
    box.hidden = false;
    return;
  }

  box.hidden = true;
}

function renderCommandStats() {
  const scopeName = state.cmdScope;
  $('statScopeName').textContent = scopeLabel(scopeName) || '全部项目';
  const matching = state.overview.scopes.filter(s => !s.archived_at && (!scopeName || s.scope === scopeName));
  const count = matching.reduce((sum, s) => sum + s.active_count, 0);
  $('statScopeHint').textContent = count + ' 条有效记忆' + (scopeName ? '' : '（共 ' + activeProjectScopes().length + ' 个项目）');

  const rules = state.allActive.filter(function (m) {
    return m.pinned && (!scopeName || m.scope === scopeName || m.scope === 'global');
  });
  $('statRulesCount').textContent = rules.length + ' 条置顶规矩';
  $('statRulesHint').textContent = rules.length ? rules[0].title : '暂无置顶规矩，可在「我的画像」设为置顶';
  $('statCardRules').classList.add('clickable');
  $('statCardRules').onclick = function () {
    $('memScope').value = scopeName || '';
    navigate('profile');
  };

  const handoffs = ((state.wakeupData && state.wakeupData.active_handoffs) || [])
    .filter(m => !scopeName || m.scope === scopeName);
  const handoffCount = matching.reduce((sum, s) => sum + s.active_handoff_count, 0);
  $('handoffPath').replaceChildren(pathControl(handoffs.length ? handoffs[0].scope : scopeName));
  $('statHandoffTitle').textContent = handoffs.length ? handoffs[0].title : handoffCount ? '未完交接' : '暂无进行中进度';
  $('statHandoffHint').textContent = handoffCount ? ('共 ' + handoffCount + ' 项 · 点此用接手模式打包') : '干完阶段任务可让 AI 用 memory_handoff 记下断点';
  $('statCardHandoff').classList.toggle('clickable', handoffCount > 0);
  $('statCardHandoff').onclick = handoffCount ? function () {
    if (!state.cmdScope && handoffs.length) {
      state.cmdScope = handoffs[0].scope;
      populateScopeControls();
      renderCommandStats();
    }
    selectPreset('quick_handoff');
  } : null;
}

function selectPreset(preset) {
  state.preset = preset;
  document.querySelectorAll('#presetTabs button[data-preset]').forEach(function (b) {
    b.setAttribute('aria-pressed', b.dataset.preset === preset ? 'true' : 'false');
  });
  if (preset === 'coding') {
    $('optGlobal').checked = true;
    $('optCard').checked = true;
  } else {
    $('optGlobal').checked = false;
    $('optCard').checked = false;
  }
  loadContextPack();
}

function buildFinalPackText() {
  const base = (state.packData && state.packData.markdown) ? state.packData.markdown : '';
  const extra = [];
  if (state.attachedFiles.length) {
    extra.push('## 本机参考资料（请按需优先查阅）\n' + state.attachedFiles.map(function (f) {
      const snip = f.summary ? ('\n  摘录：' + f.summary.slice(0, 120).replace(/\s+/g, ' ')) : '';
      return '- [' + (SOURCE_TYPES[f.source_type] || f.source_type) + '] ' + f.title + '\n  路径：`' + f.path + '`' + snip;
    }).join('\n'));
  }
  const task = $('customTaskInput').value.trim();
  if (task) {
    extra.push('## 本次请你帮我做的事\n' + task);
  }
  if (!base && !extra.length) return '（当前范围内还没有可对外分享的记忆。你可以先点上方「随手记一句」，或用下方「新手访谈初始化」口令让 AI 帮你建档。）';
  return [base].concat(extra).filter(Boolean).join('\n\n');
}

function renderPackPreview() {
  const text = buildFinalPackText();
  $('packPreview').textContent = text;
  const hasRealContent = Boolean((state.packData && state.packData.items && state.packData.items.length) || state.attachedFiles.length || $('customTaskInput').value.trim());
  $('copyPackBtn').disabled = !hasRealContent;
  $('airdropSubmit').disabled = !($('airdropTargetDir').value.trim());

  if (!state.packData) {
    $('packMeta').textContent = '准备中…';
    return;
  }
  const d = state.packData;
  const parts = ['约 ' + text.length + ' 字', (d.items ? d.items.length : 0) + ' 条记忆'];
  if (state.attachedFiles.length) parts.push('+' + state.attachedFiles.length + ' 份参考资料');
  if (d.excluded_private_count) parts.push('已自动屏蔽 ' + d.excluded_private_count + ' 条仅本机私有内容');
  const redKeys = d.redactions ? Object.keys(d.redactions) : [];
  if (redKeys.length) parts.push('自动脱敏：' + redKeys.map(function (k) { return k + '×' + d.redactions[k]; }).join('、'));
  if (d.truncated) parts.push('已按长度预算截断');
  $('packMeta').textContent = parts.join(' · ');
}

async function loadContextPack() {
  const id = ++state.packReqId;
  const params = new URLSearchParams();
  if (state.cmdScope) params.set('scope', state.cmdScope);
  params.set('preset', state.preset);
  params.set('include_global', $('optGlobal').checked ? '1' : '0');
  params.set('include_user_card', $('optCard').checked ? '1' : '0');
  params.set('include_portfolio', $('optPortfolio').checked ? '1' : '0');
  if ($('optPlaybook').value) params.append('playbook', $('optPlaybook').value);
  $('packMeta').textContent = '正在组装上下文…';
  try {
    const data = await api('/api/context-pack?' + params.toString());
    if (id !== state.packReqId) return;
    state.packData = data;
    renderPackPreview();
  } catch (err) {
    if (id !== state.packReqId) return;
    $('packMeta').textContent = '加载失败：' + err.message;
  }
}

function renderAttachedFiles() {
  const bar = $('attachedFilesBar');
  const list = $('attachedFilesList');
  bar.hidden = state.attachedFiles.length === 0;
  const chips = state.attachedFiles.map(function (f) {
    const c = el('span', 'file-chip');
    c.appendChild(el('span', '', f.title));
    const rm = el('button', '', '×');
    rm.type = 'button';
    rm.setAttribute('aria-label', '移除 ' + f.title);
    rm.onclick = function () {
      state.attachedFiles = state.attachedFiles.filter(function (x) { return x.id !== f.id; });
      renderAttachedFiles();
      renderPackPreview();
      if (state.page === 'tools' && state.tool === 'catalog') renderCatalogDetail();
    };
    c.appendChild(rm);
    return c;
  });
  list.replaceChildren.apply(list, chips);
}

/* ==================== 动态快捷口令墙 ==================== */
function renderPromptGrid() {
  const grid = $('promptGrid');
  const prompts = getEffectivePrompts();
  const usage = state.uiPrefs.prompt_usage || {};
  const isEmpty = !state.overview.memories;

  const cards = prompts.map(function (p) {
    const used = usage[p.id] ? usage[p.id].count : 0;
    const card = el('div', 'prompt-card' + ((isEmpty && p.id === 'init_interview') ? ' highlight' : ''));
    const top = el('div', 'row between gap-xs');
    const tagRow = el('div', 'row gap-xs');
    tagRow.appendChild(el('span', 'tag blue', p.category || '常用'));
    if (p.aiManaged) tagRow.appendChild(el('span', 'tag green', '🤖 AI 同步'));
    top.appendChild(tagRow);
    if (used > 0) top.appendChild(el('small', 'hint', '已用 ' + used + ' 次'));
    else if (p.customized || p.isCustom) top.appendChild(el('span', 'tag green', '已自定义'));
    card.appendChild(top);
    card.appendChild(el('h3', '', p.title));
    card.appendChild(el('p', '', p.desc || '点下方复制动态提示词发给 AI'));

    const foot = el('div', 'prompt-foot');
    const leftBtns = el('div', 'row gap-xs');
    leftBtns.appendChild(btn('复制口令', function () { usePrompt(p); }, 'btn primary xs', 'ic-copy'));
    foot.appendChild(leftBtns);
    foot.appendChild(btn('编辑', function () { openPromptEditor(p); }, 'btn link xs'));
    card.appendChild(foot);
    return card;
  });
  grid.replaceChildren.apply(grid, cards);
}

let editingPromptObj = null;
function openPromptEditor(promptObj) {
  editingPromptObj = promptObj || null;
  $('promptDialogTitle').textContent = promptObj ? '微调口令：' + promptObj.title : '新建我的专属口令';
  $('pfTitle').value = promptObj ? promptObj.title : '';
  $('pfCategory').value = promptObj ? (promptObj.category || '常用') : '个人常用';
  $('pfDesc').value = promptObj ? (promptObj.desc || '') : '';
  $('pfTemplate').value = promptObj ? promptObj.template : '今天是 {日期}，针对项目「{项目}」：\n';
  $('pfError').hidden = true;
  const delBtn = $('pfDelete');
  const canResetOrDelete = Boolean(promptObj && (promptObj.customized || promptObj.isCustom || promptObj.aiManaged));
  delBtn.hidden = !canResetOrDelete;
  delBtn.textContent = (promptObj && (promptObj.isCustom || promptObj.aiManaged)) ? '删除这条口令' : '恢复默认文案';
  $('promptDialog').showModal();
}

$('promptForm').onsubmit = async function (e) {
  e.preventDefault();
  $('pfError').hidden = true;
  const title = $('pfTitle').value.trim();
  const desc = $('pfDesc').value.trim();
  const category = $('pfCategory').value.trim() || '常用';
  const template = $('pfTemplate').value.trim();
  if (!title || !template) {
    $('pfError').textContent = '请填写口令名称和提示词正文';
    $('pfError').hidden = false;
    return;
  }
  try {
    // AI 同步维护的口令（global / prompt.*）以及用户新建口令直接存入本机记忆库，让 AI 与跨机同步都能感知
    if (!editingPromptObj || editingPromptObj.aiManaged) {
      const tags = ['快捷口令'];
      if (category && category !== '快捷口令') tags.push(category);
      const proposal = editingPromptObj && editingPromptObj.memItem
        ? {
            action: 'supersede',
            mid: editingPromptObj.memItem.mid,
            expected_vuid: editingPromptObj.memItem.vuid,
            expected_visibility: editingPromptObj.memItem.visibility,
            visibility: editingPromptObj.memItem.visibility,
            title: title,
            body: template,
            tags: tags,
            actor: 'human',
            reason: '管理台更新快捷口令'
          }
        : {
            action: 'record',
            scope: 'global',
            kind: 'fact',
            slot: 'prompt.u_' + Date.now(),
            title: title,
            body: template,
            tags: tags,
            visibility: 'shareable',
            actor: 'human',
            force: true
          };
      await api('/api/import/apply', { items: [proposal] });
      $('promptDialog').close();
      showToast('✓ 已保存口令（AI 可见并可自动维护）');
      await refreshAll();
      return;
    }
    const id = editingPromptObj.id;
    const list = (state.uiPrefs.custom_prompts || []).filter(function (x) { return x.id !== id; });
    list.push({ id: id, title: title, desc: desc, category: category, template: template });
    state.uiPrefs = Object.assign({}, state.uiPrefs, { custom_prompts: list });
    state.uiPrefs = await api('/api/ui-prefs', state.uiPrefs, 'POST');
    $('promptDialog').close();
    renderPromptGrid();
    showToast('✓ 已保存口令');
  } catch (err) {
    $('pfError').textContent = err.message;
    $('pfError').hidden = false;
  }
};

$('pfDelete').onclick = async function () {
  if (!editingPromptObj) return;
  if (editingPromptObj.aiManaged && editingPromptObj.memItem) {
    try {
      await api('/api/memories/' + editingPromptObj.memItem.mid + '/archive', { archived: true });
      $('promptDialog').close();
      showToast('已删除该口令');
      await refreshAll();
    } catch (err) {
      $('pfError').textContent = err.message;
      $('pfError').hidden = false;
    }
    return;
  }
  const list = (state.uiPrefs.custom_prompts || []).filter(function (x) { return x.id !== editingPromptObj.id; });
  state.uiPrefs = Object.assign({}, state.uiPrefs, { custom_prompts: list });
  await saveUiPrefs();
  $('promptDialog').close();
  renderPromptGrid();
  showToast('✓ 已更新口令列表');
};

/* ==================== 第二页：我的画像（类网页端 AI 记忆库） ==================== */
function findGlobalBySlot(slotName) {
  return state.globalItems.find(function (m) { return m.slot === slotName; }) || null;
}

function renderProfileCards() {
  const grid = $('profileCards');
  const dims = [
    {
      icon: '🪪', title: '我是谁 & 研究方向', slot: 'profile.identity', kind: 'fact', visibility: 'shareable',
      hint: '记录你的身份、主攻研究/工作方向与阶段目标，让新 AI 一秒知道你在做什么。',
      promptAsk: '请根据我最近的对话，帮我更新 MemHub 中 global / profile.identity（我的身份、研究方向与当前主线目标）。'
    },
    {
      icon: '🤖', title: '常用 AI 工具与分工', slot: 'profile.ai_stack', kind: 'fact', visibility: 'shareable',
      hint: '记录你用过哪些 AI以及各自的协作分工。',
      promptAsk: '请帮我更新 MemHub 中 global / profile.ai_stack（我常用的 AI 工具清单与各自的分工习惯）。'
    },
    {
      icon: '💬', title: '我的沟通习惯（300 字个人说明书）', slot: 'user_card', kind: 'preference', visibility: 'shareable',
      hint: '每次发给新 AI 时一键附带，让所有 AI 都按你最舒服的方式说话和干活。',
      promptAsk: '请结合我平时的表达与工作习惯，帮我打磨并更新 MemHub 中 global / user_card（300 字以内、可外发的个人说明书）。'
    },
    {
      icon: '🚫', title: '绝对不能踩的全局规矩', slot: 'hard_redlines', kind: 'decision', visibility: 'shareable', pinned: true,
      hint: '所有项目共用的置顶硬红线，发给 AI 时会自动放在最醒目位置。',
      promptAsk: '请核对并更新 MemHub 中 global / hard_redlines（我的全局必守规矩与红线，保持 pinned=true）。'
    },
    {
      icon: '🗂️', title: '我的项目地图', slot: 'profile.projects', kind: 'fact', visibility: 'shareable', wide: true, showProjects: true,
      hint: '记录你正在做和做过的核心项目脉络，点击下方项目胶囊可直接筛选该项目记忆。',
      promptAsk: '请核对我本机和 MemHub 中的项目列表，帮我更新 global / profile.projects（我的项目地图总览）。'
    },
    {
      icon: '💻', title: '本机环境与私有备注', slot: 'profile.environment', kind: 'fact', visibility: 'private', wide: true,
      hint: '仅存本机（🔒 private），已接入的本机 AI 可读，发给网页 AI 时会自动屏蔽。',
      promptAsk: '请把对我本机环境有帮助的常用路径、解释器或本机工具习惯，以 visibility="private" 写入或更新到 MemHub 的 global / profile.environment。'
    }
  ];

  const cards = dims.map(function (d) {
    const item = findGlobalBySlot(d.slot);
    const card = el('article', 'profile-card' + (d.wide ? ' wide' : ''));
    const head = el('div', 'row wrap between');
    const titleWrap = el('div', 'row gap-xs');
    titleWrap.appendChild(el('h3', '', d.icon + ' ' + d.title));
    if (d.visibility === 'private' || (item && item.visibility === 'private')) {
      titleWrap.appendChild(el('span', 'tag red', '🔒 仅本机'));
    } else if (item && item.pinned) {
      titleWrap.appendChild(el('span', 'tag amber', '📌 置顶'));
    }
    head.appendChild(titleWrap);

    const actions = el('div', 'row gap-xs');
    actions.appendChild(btn(item ? '修改' : '填写', function () {
      openQuickAdd({
        editItem: item,
        scope: 'global',
        kind: d.kind,
        slot: d.slot,
        visibility: item ? item.visibility : d.visibility,
        pinned: item ? Boolean(item.pinned) : Boolean(d.pinned),
        title: item ? item.title : d.title
      });
    }, 'btn ghost xs', 'ic-edit'));
    actions.appendChild(btn('生成更新提示词', async function () {
      const cur = item ? ('\n当前内容：\n' + item.body) : '\n当前尚未填写。';
      const promptText = '今天是 ' + todayLabel() + '。' + d.promptAsk + cur;
      await copyText(promptText, '✓ 已复制更新提示词');
      showPromptResult('更新「' + d.title + '」的提示词', promptText);
    }, 'btn link xs', 'ic-spark'));
    head.appendChild(actions);
    card.appendChild(head);

    if (item) {
      card.appendChild(el('div', 'profile-body', item.body));
      card.appendChild(el('small', 'hint', '更新于 ' + fmtDate(item.created_at, true) + ' · 来源：' + item.actor));
    } else {
      card.appendChild(el('p', 'profile-empty', d.hint));
    }

    if (d.showProjects) {
      const chipRow = el('div', 'row wrap gap-xs');
      activeProjectScopes().forEach(function (s) {
        const b = el('button', 'pill-btn', (s.display_name || s.scope) + ' · ' + s.active_count + ' 条');
        appendProjectDetail(b, s);
        b.type = 'button';
        b.onclick = function () {
          $('memScope').value = s.scope;
          loadMemories();
          $('memSplit').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        };
        chipRow.appendChild(b);
      });
      if (chipRow.childNodes.length) card.appendChild(chipRow);
    }
    return card;
  });

  // 额外展示 global 中 AI 平时自动沉淀的零散习惯/避坑（排除固定画像槽位与 prompt.* 快捷口令）
  const fixedSlots = { 'profile.identity': 1, 'profile.ai_stack': 1, 'user_card': 1, 'hard_redlines': 1, 'profile.projects': 1, 'profile.environment': 1 };
  const extras = state.globalItems.filter(function (m) {
    return !fixedSlots[m.slot] && !(m.slot && m.slot.indexOf('prompt.') === 0);
  });
  if (extras.length) {
    const extraCard = el('article', 'profile-card wide');
    extraCard.appendChild(el('h3', '', '✨ AI 平时顺手记住的其他个人习惯与备注（' + extras.length + ' 条）'));
    const row = el('div', 'row wrap gap-xs');
    extras.forEach(function (m) {
      const b = el('button', 'pill-btn', (m.visibility === 'private' ? '🔒 ' : '') + m.title);
      b.type = 'button';
      b.onclick = function () {
        $('memScope').value = 'global';
        state.selectedMid = m.mid;
        loadMemories();
      };
      row.appendChild(b);
    });
    extraCard.appendChild(row);
    cards.push(extraCard);
  }

  grid.replaceChildren.apply(grid, cards);
}

/* ==================== 记忆列表、详情与页内直接编辑 ==================== */
async function loadMemories() {
  const id = ++state.memReqId;
  const params = new URLSearchParams();
  if ($('memScope').value) params.set('scope', $('memScope').value);
  if ($('memKind').value) params.set('kind', $('memKind').value);
  if ($('memActor').value) params.set('actor', $('memActor').value);
  if ($('memStatus').value) params.set('status', $('memStatus').value);
  const q = $('memQuery').value.trim();
  if (q) params.set('query', q);
  params.set('limit', '80');
  $('memClear').hidden = !q;

  try {
    const data = await api('/api/memories?' + params.toString());
    if (id !== state.memReqId) return;
    state.memItems = data.items || [];
    $('memCount').textContent = '共找到 ' + data.total_matched + ' 条记忆' + (data.items.length < data.total_matched ? ('（当前显示前 ' + data.items.length + ' 条）') : '');
    if (!state.memItems.length) {
      $('memSplit').hidden = true;
      $('memEmpty').hidden = false;
      const fresh = !state.overview.memories;
      $('memEmptyTitle').textContent = fresh ? '还没有记下任何内容' : '当前筛选条件下没有找到记忆';
      $('memEmptyHint').textContent = fresh
        ? '点下方复制“新手初始化提示词”发给 AI，几分钟帮你自动建好个人画像和项目记忆。'
        : '可以清空搜索词、切换项目或改选状态筛选。';
      $('memEmptyInitPrompt').hidden = !fresh;
      return;
    }
    $('memSplit').hidden = false;
    $('memEmpty').hidden = true;
    if (!state.memItems.some(function (x) { return x.mid === state.selectedMid; })) {
      state.selectedMid = state.memItems[0].mid;
      state.editingMid = null;
    }
    renderMemoryList();
    renderMemoryDetail();
  } catch (err) {
    if (id !== state.memReqId) return;
    showToast('加载记忆失败：' + err.message);
  }
}

function renderMemoryList() {
  const list = $('memList');
  const nodes = state.memItems.map(function (m) {
    const item = el('button', 'list-item' + (m.mid === state.selectedMid ? ' active' : ''));
    item.type = 'button';
    const meta = el('div', 'row wrap gap-xs');
    meta.appendChild(el('span', 'tag ' + (KIND_COLOR[m.kind] || ''), KIND_LABEL[m.kind] || m.kind));
    meta.appendChild(el('span', 'tag', m.scope === 'global' ? '全局' : scopeLabel(m.scope) + (m.scope_archived ? ' · 已归档项目' : '')));
    if (m.pinned) meta.appendChild(el('span', 'tag amber', '📌 置顶'));
    if (m.visibility === 'private') meta.appendChild(el('span', 'tag red', '🔒 仅本机'));
    if (m.archived_at) meta.appendChild(el('span', 'tag', '已归档'));
    item.appendChild(meta);
    item.appendChild(el('strong', '', m.title));
    item.appendChild(el('p', '', m.body));
    item.onclick = function () {
      state.selectedMid = m.mid;
      state.editingMid = null;
      renderMemoryList();
      renderMemoryDetail();
    };
    return item;
  });
  list.replaceChildren.apply(list, nodes);
}

function renderMemoryDetail() {
  const panel = $('memDetail');
  const m = state.memItems.find(function (x) { return x.mid === state.selectedMid; });
  if (!m) {
    panel.replaceChildren(el('p', 'hint', '点左侧任一条记忆查看详情或直接编辑。'));
    return;
  }

  // 页内直接编辑模式
  if (state.editingMid === m.mid) {
    const form = el('form', 'stack-sm');
    form.appendChild(el('h3', '', '✏️ 直接编辑这条记忆（保存后自动留存历史版本）'));
    const titleInput = el('input', 'input');
    titleInput.value = m.title;
    titleInput.maxLength = 512;
    titleInput.required = true;
    const tagsInput = el('input', 'input');
    tagsInput.value = (m.tags || []).join(', ');
    tagsInput.placeholder = '标签（用逗号分隔，可选）';
    const bodyInput = el('textarea', 'textarea');
    bodyInput.rows = 8;
    bodyInput.value = m.body;
    bodyInput.required = true;
    const errBox = el('p', 'alert error');
    errBox.hidden = true;

    const L1 = el('label', '', '标题'); L1.appendChild(titleInput);
    const L2 = el('label', '', '标签'); L2.appendChild(tagsInput);
    const L3 = el('label', '', '正文内容'); L3.appendChild(bodyInput);
    form.appendChild(L1);
    form.appendChild(L2);
    form.appendChild(L3);
    form.appendChild(errBox);

    const bar = el('div', 'row end gap-xs');
    bar.appendChild(btn('取消', function () { state.editingMid = null; renderMemoryDetail(); }, 'btn ghost sm'));
    const saveBtn = el('button', 'btn primary sm', '保存修改');
    saveBtn.type = 'submit';
    bar.appendChild(saveBtn);
    form.appendChild(bar);

    form.onsubmit = async function (e) {
      e.preventDefault();
      errBox.hidden = true;
      saveBtn.disabled = true;
      const tags = tagsInput.value.split(/[,，]/).map(function (s) { return s.trim(); }).filter(Boolean);
      const proposal = {
        action: 'supersede',
        mid: m.mid,
        expected_vuid: m.vuid,
        expected_visibility: m.visibility,
        visibility: m.visibility,
        title: titleInput.value.trim(),
        body: bodyInput.value,
        tags: tags,
        actor: 'human',
        reason: '管理台页内编辑'
      };
      try {
        await api('/api/import/apply', { items: [proposal] });
        state.editingMid = null;
        showToast('✓ 修改已保存并同步');
        await refreshAll();
      } catch (err) {
        errBox.textContent = err.message;
        errBox.hidden = false;
        saveBtn.disabled = false;
      }
    };
    panel.replaceChildren(form);
    return;
  }

  // 阅读模式
  const badges = el('div', 'row wrap gap-xs');
  badges.appendChild(el('span', 'tag ' + (KIND_COLOR[m.kind] || ''), KIND_LABEL[m.kind] || m.kind));
  badges.appendChild(el('span', 'tag', m.scope === 'global' ? '全局' : scopeLabel(m.scope) + (m.scope_archived ? ' · 已归档项目' : '')));
  if (m.kind === 'handoff') badges.appendChild(pathControl(m.scope));
  if (m.pinned) badges.appendChild(el('span', 'tag amber', '📌 必守规矩'));
  badges.appendChild(el('span', 'tag ' + (m.visibility === 'private' ? 'red' : 'green'), m.visibility === 'private' ? '🔒 仅本机可见' : '🌐 可发给网页 AI'));
  if (m.archived_at) badges.appendChild(el('span', 'tag', '已归档'));

  const title = el('h2', '', m.title);
  const sub = el('small', 'hint', '记录于 ' + fmtDate(m.created_at, true) + ' · 来源：' + m.actor + (m.tags && m.tags.length ? (' · 标签：' + m.tags.join(' / ')) : ''));
  const body = el('div', 'detail-body', m.body);

  const actions = el('div', 'row wrap gap-xs');
  if (!m.archived_at) {
    actions.appendChild(btn('直接编辑', function () { state.editingMid = m.mid; renderMemoryDetail(); }, 'btn primary sm', 'ic-edit'));
  }
  actions.appendChild(btn(m.pinned ? '取消置顶' : '设为必守规矩', async function () {
    try {
      await api('/api/memories/' + m.mid + '/pin', { pinned: !m.pinned });
      showToast(m.pinned ? '已取消置顶' : '✓ 已设为必守规矩');
      await refreshAll();
    } catch (err) { showToast(err.message); }
  }, 'btn ghost sm', 'ic-pin'));

  actions.appendChild(btn(m.visibility === 'private' ? '改为可发给网页 AI' : '锁为仅本机', async function () {
    const nextVis = m.visibility === 'private' ? 'shareable' : 'private';
    try {
      await api('/api/memories/' + m.mid + '/visibility', { visibility: nextVis });
      showToast(nextVis === 'private' ? '🔒 已锁为仅本机可见' : '🌐 已允许打包发给网页 AI');
      await refreshAll();
    } catch (err) { showToast(err.message); }
  }, 'btn ghost sm'));

  actions.appendChild(btn(m.archived_at ? '恢复使用' : '收起归档', async function () {
    try {
      await api('/api/memories/' + m.mid + '/archive', { archived: !m.archived_at });
      showToast(m.archived_at ? '✓ 已恢复' : '已归档收起（随时可找回）');
      await refreshAll();
    } catch (err) { showToast(err.message); }
  }, 'btn ghost sm'));

  if (!m.archived_at && m.scope !== 'global' && !m.scope.startsWith('domain:')) {
    actions.appendChild(btn('升格为全局经验', function () { openPromoteModal(m); }, 'btn ghost sm'));
  }

  actions.appendChild(btn('生成更新提示词', async function () {
    const promptText =
      '今天是 ' + todayLabel() + '。请帮我检查并更新 MemHub 中这条记忆（scope=' + m.scope + '，mid=' + m.mid + '，当前 vuid=' + m.vuid + '）：\n' +
      '标题：' + m.title + '\n正文：\n' + m.body + '\n请结合最新真实情况调用 memory_supersede 帮我修订。';
    await copyText(promptText, '✓ 已复制更新提示词');
    showPromptResult('更新这条记忆的提示词', promptText);
  }, 'btn link sm', 'ic-spark'));

  // 折叠的高级详情与版本历史（把 vuid、Markdown 等技术项收起来不吓唬新手）
  const adv = el('details', 'sub-box');
  adv.appendChild(el('summary', 'hint', '高级信息与修改历史（Markdown / 版本对比 / vuid）'));
  const advInner = el('div', 'stack-sm mt-sm');
  const techInfo = el('div', 'mono hint', 'mid=' + m.mid + ' · rev=' + m.rev + ' · vuid=' + m.vuid + (m.slot ? (' · slot=' + m.slot) : ''));
  advInner.appendChild(techInfo);
  const advBtns = el('div', 'row wrap gap-xs');
  advBtns.appendChild(btn('打开本机 Markdown 文件', async function () {
    try {
      await api('/api/memories/' + m.mid + '/open-md', {});
      showToast('已用本机默认编辑器打开 Markdown');
    } catch (err) { showToast(err.message); }
  }, 'btn ghost xs', 'ic-file'));
  const timelineWrap = el('div', 'stack-sm');
  advBtns.appendChild(btn('查看版本变化历史', async function () {
    timelineWrap.replaceChildren(el('small', 'hint', '正在加载历史…'));
    try {
      const data = await api('/api/memories/' + m.mid + '/timeline');
      const items = data.items || [];
      if (!items.length) {
        timelineWrap.replaceChildren(el('small', 'hint', '无历史记录'));
        return;
      }
      const listNodes = items.map(function (v) {
        const box = el('div', 'row-card');
        box.appendChild(el('strong', '', '第 ' + v.rev + ' 版（v' + v.vid + '）· ' + fmtDate(v.created_at, true) + ' · ' + v.actor));
        if (v.reason) box.appendChild(el('small', 'hint', '修改说明：' + v.reason));
        if (v.diff) box.appendChild(el('pre', 'code-box sm', v.diff));
        return box;
      });
      timelineWrap.replaceChildren.apply(timelineWrap, listNodes);
    } catch (err) {
      timelineWrap.replaceChildren(el('p', 'alert error', err.message));
    }
  }, 'btn ghost xs'));
  advInner.appendChild(advBtns);
  advInner.appendChild(timelineWrap);
  adv.appendChild(advInner);

  panel.replaceChildren(badges, title, sub, body, actions, adv);
}

/* ==================== 随手记一条 / 修改画像弹窗 ==================== */
let qaEditItem = null;
function openQuickAdd(preset) {
  const opts = preset || {};
  qaEditItem = opts.editItem || null;
  $('quickAddTitle').textContent = qaEditItem ? '修改记忆内容' : '随手记一条给 AI';
  $('qaScope').value = opts.scope || state.cmdScope || 'global';
  $('qaScope').disabled = Boolean(qaEditItem);
  $('qaKind').value = opts.kind || (qaEditItem ? qaEditItem.kind : 'fact');
  $('qaKind').disabled = Boolean(qaEditItem);
  $('qaSlot').value = opts.slot || (qaEditItem && qaEditItem.slot ? qaEditItem.slot : '');
  $('qaSlot').disabled = Boolean(qaEditItem);
  $('qaVisibility').value = opts.visibility || (qaEditItem ? qaEditItem.visibility : 'shareable');
  $('qaVisibility').disabled = Boolean(qaEditItem && qaEditItem.visibility === 'private');
  $('qaTitle').value = opts.title !== undefined ? opts.title : (qaEditItem ? qaEditItem.title : '');
  $('qaBody').value = qaEditItem ? qaEditItem.body : '';
  $('qaPinned').checked = opts.pinned !== undefined ? Boolean(opts.pinned) : Boolean(qaEditItem && qaEditItem.pinned);
  $('qaTags').value = qaEditItem && qaEditItem.tags ? qaEditItem.tags.join(', ') : '';
  $('qaError').hidden = true;
  updateQaSlotHint();
  $('quickAddDialog').showModal();
}

function updateQaSlotHint() {
  const k = $('qaKind').value;
  $('qaPath').replaceChildren(pathControl(k === 'handoff' ? $('qaScope').value.trim() : ''));
  const needSlot = k === 'decision' || k === 'preference' || k === 'handoff';
  $('qaSlot').required = needSlot && !qaEditItem;
  if (k === 'handoff') $('qaSlot').placeholder = '填写简短任务代号（如：proposal-review）';
  else if (needSlot) $('qaSlot').placeholder = '填写简短英文或中文槽位名（必填）';
  else $('qaSlot').placeholder = '选填（留空即可）';
}

$('qaScope').oninput = updateQaSlotHint;
$('qaKind').onchange = updateQaSlotHint;

$('quickAddForm').onsubmit = async function (e) {
  e.preventDefault();
  $('qaError').hidden = true;
  const submit = $('qaSubmit');
  submit.disabled = true;
  const tags = $('qaTags').value.split(/[,，]/).map(function (s) { return s.trim(); }).filter(Boolean);
  const title = $('qaTitle').value.trim();
  const body = $('qaBody').value;
  const kind = $('qaKind').value;
  const scope = $('qaScope').value.trim() || 'global';
  const slot = $('qaSlot').value.trim();
  const vis = $('qaVisibility').value;
  const pinned = $('qaPinned').checked;

  let proposal;
  if (qaEditItem) {
    proposal = {
      action: 'supersede',
      mid: qaEditItem.mid,
      expected_vuid: qaEditItem.vuid,
      expected_visibility: qaEditItem.visibility,
      visibility: qaEditItem.visibility === 'private' ? 'private' : vis,
      title: title,
      body: body,
      tags: tags,
      actor: 'human',
      reason: '管理台更新画像/记忆'
    };
  } else if (kind === 'handoff') {
    proposal = {
      action: 'handoff',
      scope: scope,
      task: slot || ('task-' + Date.now()),
      title: title,
      body: body,
      tags: tags,
      visibility: vis,
      pinned: pinned,
      actor: 'human'
    };
  } else {
    proposal = {
      action: 'record',
      scope: scope,
      kind: kind,
      title: title,
      body: body,
      tags: tags,
      visibility: vis,
      pinned: pinned,
      actor: 'human',
      force: true
    };
    if (slot) proposal.slot = slot;
    else if (kind === 'decision' || kind === 'preference') proposal.slot = kind + '_' + Date.now();
  }

  try {
    await api('/api/import/apply', { items: [proposal] });
    if (qaEditItem && Boolean(qaEditItem.pinned) !== pinned) {
      await api('/api/memories/' + qaEditItem.mid + '/pin', { pinned: pinned });
    }
    $('quickAddDialog').close();
    showToast('✓ 已保存到本机记忆库');
    await refreshAll();
  } catch (err) {
    $('qaError').textContent = err.message;
    $('qaError').hidden = false;
  } finally {
    submit.disabled = false;
  }
};

/* ==================== 升格经验弹窗 ==================== */
function openPromoteModal(m) {
  openModal('升格为全局或跨项目经验', function (box) {
    box.appendChild(el('p', 'hint', '原项目记忆会保留，同时复制一份到全局（global）或领域方法（domain:*），方便所有项目共享。'));
    const targetInput = el('input', 'input');
    targetInput.value = 'global';
    targetInput.placeholder = '填 global 或 domain:名称（如 domain:playbook）';
    const L = el('label', '', '升格目标'); L.appendChild(targetInput);
    box.appendChild(L);
    return async function () {
      const targetScope = targetInput.value.trim();
      await api('/api/memories/' + m.mid + '/promote', { expected_vuid: m.vuid, target_scope: targetScope });
      showToast('✓ 已升格到 ' + targetScope);
      await refreshAll();
    };
  });
}

/* ==================== 第三页：小工具库（资料架 / 网页结论 / 桌面 / 成果） ==================== */
async function searchCatalog() {
  const id = ++state.catReqId;
  const params = new URLSearchParams();
  const q = $('catalogQuery').value.trim();
  if (q) params.set('q', q);
  if ($('catalogType').value) params.set('source_type', $('catalogType').value);
  params.set('limit', '100');
  try {
    const data = await api('/api/catalog/search?' + params.toString());
    if (id !== state.catReqId) return;
    state.catalogItems = data.items || [];
    $('catalogCount').textContent = '显示 ' + state.catalogItems.length + ' 条';
    if (!state.catalogItems.length) {
      $('catalogSplit').hidden = true;
      $('catalogEmpty').hidden = false;
      return;
    }
    $('catalogSplit').hidden = false;
    $('catalogEmpty').hidden = true;
    if (!state.catalogItems.some(function (x) { return x.id === state.selectedCatalogId; })) {
      state.selectedCatalogId = state.catalogItems[0].id;
    }
    renderCatalogList();
    renderCatalogDetail();
  } catch (err) {
    if (id !== state.catReqId) return;
    $('catalogCount').textContent = '搜索失败：' + err.message;
  }
}

function renderCatalogList() {
  const list = $('catalogList');
  const nodes = state.catalogItems.map(function (it) {
    const b = el('button', 'list-item' + (it.id === state.selectedCatalogId ? ' active' : ''));
    b.type = 'button';
    const row = el('div', 'row wrap gap-xs');
    row.appendChild(el('span', 'tag blue', SOURCE_TYPES[it.source_type] || it.source_type));
    if (state.attachedFiles.some(function (x) { return x.id === it.id; })) {
      row.appendChild(el('span', 'tag green', '已加入发给 AI'));
    }
    b.appendChild(row);
    b.appendChild(el('strong', '', it.title));
    b.appendChild(el('p', '', it.summary || it.path));
    b.onclick = function () {
      state.selectedCatalogId = it.id;
      renderCatalogList();
      renderCatalogDetail();
    };
    return b;
  });
  list.replaceChildren.apply(list, nodes);
}

function renderCatalogDetail() {
  const panel = $('catalogDetail');
  const it = state.catalogItems.find(function (x) { return x.id === state.selectedCatalogId; });
  if (!it) {
    panel.replaceChildren(el('p', 'hint', '点左侧条目查看完整路径、摘录与快捷操作。'));
    return;
  }
  const isApi = it.path.indexOf('http://') === 0 || it.path.indexOf('https://') === 0;
  const attached = state.attachedFiles.some(function (x) { return x.id === it.id; });

  const top = el('div', 'row wrap gap-xs');
  top.appendChild(el('span', 'tag blue', SOURCE_TYPES[it.source_type] || it.source_type));
  if (!isApi && it.file_size) top.appendChild(el('span', 'tag', fmtBytes(it.file_size)));

  const actions = el('div', 'row wrap gap-xs');
  if (!isApi) {
    actions.appendChild(btn('直接打开文件', async function () {
      try {
        await api('/api/catalog/open', { id: it.id, mode: 'file' });
        showToast('✓ 已打开本机文件');
      } catch (err) { showToast(err.message); }
    }, 'btn primary sm', 'ic-file'));
    actions.appendChild(btn('打开所在文件夹', async function () {
      try {
        await api('/api/catalog/open', { id: it.id, mode: 'folder' });
        showToast('✓ 已打开所在文件夹');
      } catch (err) { showToast(err.message); }
    }, 'btn ghost sm', 'ic-folder'));
  }

  actions.appendChild(btn(attached ? '移出发给 AI 清单' : '+ 加入「发给 AI」清单', function () {
    if (attached) {
      state.attachedFiles = state.attachedFiles.filter(function (x) { return x.id !== it.id; });
      showToast('已移出参考清单');
    } else {
      state.attachedFiles = state.attachedFiles.concat([it]);
      showToast('✓ 已加入「发给 AI」参考清单，回到首页即可一键打包');
    }
    renderAttachedFiles();
    renderPackPreview();
    renderCatalogList();
    renderCatalogDetail();
  }, attached ? 'btn ghost sm' : 'btn primary sm'));

  actions.appendChild(btn('让 AI 读这篇并提炼记忆', async function () {
    const scopeName = state.cmdScope || 'global';
    const promptText =
      '今天是 ' + todayLabel() + '。请你帮我读取这份本机资料：\n' +
      '- 标题：' + it.title + '\n- 路径：' + it.path + '\n' +
      '读完后请提炼出最值得长期记住的关键结论、方法或坑点，写入 MemHub（建议项目：' + scopeName + '）。';
    await copyText(promptText, '✓ 已复制提示词');
    showPromptResult('让 AI 读取《' + it.title + '》的提示词', promptText);
  }, 'btn ghost sm', 'ic-spark'));

  actions.appendChild(btn('复制路径', function () { copyText(it.path, '✓ 已复制路径'); }, 'btn link sm', 'ic-copy'));

  panel.replaceChildren(
    top,
    el('h2', '', it.title),
    el('div', 'mono hint', it.path),
    actions,
    el('div', 'detail-body', it.summary || '暂无正文摘录')
  );
}

async function runCatalogScan(rebuild) {
  $('catalogScanReport').textContent = rebuild ? '正在重建索引…' : '正在增量更新索引…';
  $('catalogScanBtn').disabled = true;
  $('catalogRebuildBtn').disabled = true;
  try {
    const res = await api('/api/catalog/scan', { rebuild: Boolean(rebuild) });
    let msg = '完成：新增/更新 ' + res.indexed + ' 条，未变跳过 ' + res.skipped + ' 条，清理 ' + res.removed + ' 条';
    if (res.warnings && res.warnings.length) msg += '（另有 ' + res.warnings.length + ' 条提示：' + res.warnings[0] + '）';
    $('catalogScanReport').textContent = msg;
    await searchCatalog();
  } catch (err) {
    $('catalogScanReport').textContent = '扫描失败：' + err.message;
  } finally {
    $('catalogScanBtn').disabled = false;
    $('catalogRebuildBtn').disabled = false;
  }
}

async function openSourcesDialog() {
  const sel = $('srcType');
  const opts = Object.keys(SOURCE_TYPES).map(function (k) {
    const o = el('option', '', SOURCE_TYPES[k]);
    o.value = k;
    return o;
  });
  sel.replaceChildren.apply(sel, opts);
  $('srcStatus').textContent = '';
  $('sourcesDialog').showModal();
  await loadCatalogSources();
}

async function loadCatalogSources() {
  const list = $('srcList');
  try {
    const data = await api('/api/catalog/sources');
    const sources = data.sources || [];
    if (!sources.length) {
      list.replaceChildren(el('p', 'hint', '暂无白名单来源，请在上方添加目录或 Zotero 本机只读 API。'));
      return;
    }
    const rows = sources.map(function (s) {
      const card = el('div', 'row-card');
      const top = el('div', 'row wrap between');
      const left = el('div', 'row wrap gap-xs');
      left.appendChild(el('span', 'tag blue', SOURCE_TYPES[s.source_type] || s.source_type));
      left.appendChild(el('strong', '', s.label || '未命名'));
      top.appendChild(left);
      top.appendChild(btn('移除', async function () {
        try {
          await api('/api/catalog/sources/' + s.id, {}, 'DELETE');
          $('srcStatus').textContent = '已移除来源：' + s.label;
          await loadCatalogSources();
          await searchCatalog();
        } catch (err) { $('srcStatus').textContent = err.message; }
      }, 'btn danger xs'));
      card.appendChild(top);
      card.appendChild(el('div', 'mono hint', s.api_url || s.path));
      return card;
    });
    list.replaceChildren.apply(list, rows);
  } catch (err) {
    list.replaceChildren(el('p', 'alert error', err.message));
  }
}

$('sourceForm').onsubmit = async function (e) {
  e.preventDefault();
  const type = $('srcType').value;
  const loc = $('srcLocation').value.trim();
  const label = $('srcLabel').value.trim();
  const body = { source_type: type };
  if (type === 'zotero' && (loc.indexOf('http://') === 0 || loc.indexOf('https://') === 0)) {
    body.api_url = loc;
  } else {
    body.path = loc;
  }
  if (label) body.label = label;
  try {
    await api('/api/catalog/sources', body);
    $('srcLocation').value = '';
    $('srcLabel').value = '';
    $('srcStatus').textContent = '✓ 已添加，关闭后点「更新索引」即可生效';
    await loadCatalogSources();
  } catch (err) {
    $('srcStatus').textContent = '添加失败：' + err.message;
  }
};

/* ---------- 工具 2：存回网页聊天结论 ---------- */
async function copyDistillPack() {
  const id = ++state.distillReqId;
  const scope = $('feedbackScope').value;
  const qs = scope ? ('?scope=' + encodeURIComponent(scope)) : '';
  $('distillStats').textContent = '正在准备总结模板…';
  try {
    const data = await api('/api/export/distill' + qs);
    if (id !== state.distillReqId) return;
    $('distillPreview').textContent = data.markdown || '';
    $('distillPreviewWrap').hidden = false;
    $('distillStats').textContent = '已打包最近 ' + (data.items ? data.items.length : 0) + ' 条公开记忆，复制后贴给网页 AI 即可';
    await copyText(data.markdown || '', '✓ 已复制总结模板！粘贴发给网页 AI，再把回复粘到下方');
  } catch (err) {
    if (id !== state.distillReqId) return;
    $('distillStats').textContent = '准备失败：' + err.message;
  }
}

function buildImportProposal(report) {
  const item = Object.assign({}, report.item);
  if (report.current_vuid && !item.expected_vuid && (item.action === 'supersede' || item.action === 'promote' || item.action === 'handoff')) {
    item.expected_vuid = report.current_vuid;
  }
  if (item.action !== 'promote' && report.effective_visibility) {
    item.expected_visibility = report.effective_visibility;
    item.visibility = report.effective_visibility;
  }
  return item;
}

function renderImportRows() {
  const box = $('importRows');
  const rows = state.importReports.map(function (rep, idx) {
    const card = el('div', 'row-card');
    const head = el('div', 'row wrap between');
    const cb = el('input');
    cb.type = 'checkbox';
    cb.className = 'imp-check';
    cb.dataset.index = String(idx);
    cb.checked = Boolean(rep.ok);
    cb.disabled = !rep.ok;
    cb.onchange = updateImportApplyBtn;

    const label = el('label', 'row gap-xs');
    label.appendChild(cb);
    const actMap = { record: '新增', supersede: '更新', handoff: '进度交接', promote: '升格经验' };
    label.appendChild(el('span', 'tag blue', actMap[rep.item.action] || rep.item.action));
    label.appendChild(el('strong', '', rep.item.title || rep.current_title || '（沿用原标题）'));
    head.appendChild(label);

    const vis = rep.effective_visibility || rep.item.visibility || 'shareable';
    head.appendChild(el('span', 'tag ' + (vis === 'private' ? 'red' : 'green'), vis === 'private' ? '🔒 仅本机' : '🌐 可外发'));
    card.appendChild(head);

    if (rep.item.body) card.appendChild(el('p', 'hint', rep.item.body));
    if (rep.warnings && rep.warnings.length) {
      card.appendChild(el('div', 'alert warn', rep.warnings.join('；')));
    }
    if (!rep.ok && rep.error) {
      card.appendChild(el('div', 'alert error', rep.error.message || '校验未通过'));
    }
    return card;
  });
  box.replaceChildren.apply(box, rows);
  updateImportApplyBtn();
}

function updateImportApplyBtn() {
  const checked = document.querySelectorAll('#importRows .imp-check:checked').length;
  $('importApplyBtn').disabled = checked === 0;
  $('importApplyBtn').textContent = checked ? ('确认存进记忆库（' + checked + ' 条）') : '确认存进记忆库';
}

/* ---------- 工具 3：桌面散落文件整理 ---------- */
async function refreshInbox() {
  const id = ++state.inboxReqId;
  $('inboxStatus').textContent = '正在扫描桌面…';
  try {
    const res = await Promise.all([api('/api/inbox/scan'), api('/api/inbox/history?limit=15')]);
    if (id !== state.inboxReqId) return;
    state.inboxData = res[0];
    $('inboxDesktopPath').textContent = res[0].desktop_dir || '—';
    renderInboxRows(res[0].items || []);
    renderInboxHistory(res[1].items || []);
    $('inboxStatus').textContent = (res[0].items && res[0].items.length)
      ? ('共检测到 ' + res[0].items.length + ' 个桌面散落文件，勾选并核对目标目录后才移动')
      : '桌面非常整洁，没有顶层散落文件！';
  } catch (err) {
    if (id !== state.inboxReqId) return;
    $('inboxStatus').textContent = '读取桌面失败：' + err.message;
  }
}

function renderInboxRows(items) {
  const box = $('inboxRows');
  if (!items.length) {
    box.replaceChildren();
    $('inboxApplyBtn').disabled = true;
    return;
  }
  const nodes = items.map(function (it, idx) {
    const card = el('div', 'row-card');
    card.dataset.index = String(idx);
    const top = el('div', 'row wrap between');
    const left = el('label', 'row gap-xs');
    const cb = el('input');
    cb.type = 'checkbox';
    cb.className = 'inbox-cb';
    cb.disabled = Boolean(it.occupied || !it.sha256);
    cb.onchange = updateInboxApplyBtn;
    left.appendChild(cb);
    left.appendChild(el('span', 'tag blue', it.category));
    left.appendChild(el('strong', '', it.src_path.split(/[\\/]/).pop()));
    top.appendChild(left);
    top.appendChild(el('small', 'hint', fmtBytes(it.file_size)));
    card.appendChild(top);

    if (it.error) card.appendChild(el('small', 'alert warn', it.error));

    const ctrl = el('div', 'row wrap gap-xs');
    const dst = el('input', 'input grow inbox-dst');
    dst.value = it.suggested_dst_dir || '';
    dst.placeholder = '输入已有的本机目标目录路径';
    const conflictSel = el('select', 'select-sm inbox-conflict');
    const o1 = el('option', '', '重名时自动改名保留'); o1.value = 'rename';
    const o2 = el('option', '', '重名时跳过'); o2.value = 'skip';
    conflictSel.appendChild(o1);
    conflictSel.appendChild(o2);
    const picker = btn('选择文件夹…');
    bindPicker(picker, dst, '选择整理目标目录');
    ctrl.append(dst, picker);
    ctrl.appendChild(conflictSel);
    card.appendChild(ctrl);
    return card;
  });
  box.replaceChildren.apply(box, nodes);
  updateInboxApplyBtn();
}

function updateInboxApplyBtn() {
  const count = document.querySelectorAll('#inboxRows .inbox-cb:checked').length;
  $('inboxApplyBtn').disabled = count === 0;
}

function renderInboxHistory(items) {
  const box = $('inboxHistory');
  if (!items.length) {
    box.replaceChildren(el('small', 'hint', '暂无移动记录。'));
    return;
  }
  const batches = {};
  const order = [];
  items.forEach(function (r) {
    if (!batches[r.batch_id]) { batches[r.batch_id] = []; order.push(r.batch_id); }
    batches[r.batch_id].push(r);
  });
  const nodes = order.map(function (bid) {
    const rows = batches[bid];
    const card = el('div', 'row-card');
    const head = el('div', 'row wrap between');
    head.appendChild(el('strong', '', '批次 ' + bid.slice(0, 8) + ' · ' + fmtDate(rows[0].created_at, true) + '（' + rows.length + ' 项）'));
    const canUndo = rows.some(function (r) { return r.status === 'moved' || r.status === 'undoing'; });
    if (canUndo) {
      head.appendChild(btn('一键撤销这批', async function () {
        try {
          await api('/api/inbox/undo', { batch_id: bid, on_conflict: 'rename' });
          showToast('✓ 已撤销移动并恢复原位');
          await refreshInbox();
        } catch (err) { showToast('撤销失败：' + err.message); }
      }, 'btn ghost xs'));
    }
    card.appendChild(head);
    rows.forEach(function (r) {
      const name = r.src_path.split(/[\\/]/).pop();
      const statusText = r.status === 'moved' ? '已移动' : (r.status === 'undone' ? '已撤销' : (r.status === 'undoing' ? '撤销待核对' : r.status));
      card.appendChild(el('small', 'hint', name + ' → ' + r.dst_path + ' [' + statusText + ']'));
    });
    return card;
  });
  box.replaceChildren.apply(box, nodes);
}

/* ---------- 工具 4：成果证据账本 ---------- */
let latestPortfolioMd = '';
async function loadPortfolio(doCopy) {
  const id = ++state.portfolioReqId;
  const scope = $('portfolioScope').value;
  const qs = scope ? ('?scope=' + encodeURIComponent(scope)) : '';
  $('portfolioStats').textContent = '正在汇总真实成果…';
  try {
    const data = await api('/api/portfolio' + qs);
    if (id !== state.portfolioReqId) return;
    latestPortfolioMd = data.markdown || '';
    const items = data.items || [];
    $('copyPortfolioBtn').disabled = !items.length;
    $('portfolioStats').textContent = items.length ? ('共找到 ' + items.length + ' 条可分享真实成果') : '暂无记录。可在项目中写入 portfolio.overview / portfolio.metrics / portfolio.highlights。';
    const box = $('portfolioLedger');
    if (!items.length) {
      box.replaceChildren(el('p', 'hint', '提示：在项目里让 AI 记录概况（portfolio.overview）、已核实指标（portfolio.metrics）与贡献亮点（portfolio.highlights）即可在此自动汇聚。'));
      return;
    }
    const cards = items.map(function (it) {
      const c = el('div', 'row-card');
      const top = el('div', 'row wrap gap-xs');
      top.appendChild(el('span', 'tag blue', it.scope));
      top.appendChild(el('span', 'tag', it.slot || it.kind));
      top.appendChild(el('strong', '', it.title));
      c.appendChild(top);
      c.appendChild(el('p', 'hint', it.body));
      return c;
    });
    box.replaceChildren.apply(box, cards);
    if (doCopy && latestPortfolioMd) await copyText(latestPortfolioMd, '✓ 已复制履历素材包');
  } catch (err) {
    if (id !== state.portfolioReqId) return;
    $('portfolioStats').textContent = '读取失败：' + err.message;
  }
}

/* ==================== 第四页：设置与同步 ==================== */
async function loadPlatforms() {
  try {
    const data = await api('/api/platforms');
    state.platformsList = data.items || [];
    if (!state.platformsList.some(function (p) { return p.id === state.selectedPlatformId; })) {
      state.selectedPlatformId = state.platformsList.length ? state.platformsList[0].id : null;
    }
    renderPlatformList();
    renderPlatformDetail();
  } catch (err) {
    $('platformGroups').replaceChildren(el('p', 'alert error', err.message));
  }
}

function renderPlatformList() {
  const box = $('platformGroups');
  const nodes = state.platformsList.map(function (p) {
    const b = el('button', 'list-item' + (p.id === state.selectedPlatformId ? ' active' : ''));
    b.type = 'button';
    const top = el('div', 'row between');
    top.appendChild(el('strong', '', p.name));
    top.appendChild(el('span', 'tag', p.format));
    b.appendChild(top);
    b.appendChild(el('small', 'hint', 'agent=' + p.agent + (p.exported && p.exported.exists ? ' · 已导出片段' : '')));
    b.onclick = function () { state.selectedPlatformId = p.id; renderPlatformList(); renderPlatformDetail(); };
    return b;
  });
  box.replaceChildren.apply(box, nodes);
}

function renderPlatformDetail() {
  const panel = $('platformPreview');
  const p = state.platformsList.find(function (x) { return x.id === state.selectedPlatformId; });
  if (!p) {
    panel.replaceChildren(el('p', 'hint', '点左侧平台查看接入配置与协作规则。'));
    return;
  }
  const fmtSel = el('select', 'select-sm');
  [['mcp_json', 'MCP JSON'], ['mcp_toml', 'MCP TOML'], ['cli', '命令行 CLI']].forEach(function (pair) {
    const o = el('option', '', pair[1]);
    o.value = pair[0];
    fmtSel.appendChild(o);
  });
  fmtSel.value = p.format;

  const snippetPre = el('pre', 'code-box sm', (p.previews && p.previews[p.format]) || '');
  fmtSel.onchange = function () {
    snippetPre.textContent = (p.previews && p.previews[fmtSel.value]) || '';
  };

  const top = el('div', 'row wrap between');
  top.appendChild(el('h3', '', p.name + ' 接入配置'));
  const btns = el('div', 'row wrap gap-xs');
  btns.appendChild(fmtSel);
  btns.appendChild(btn('复制配置', function () { copyText(snippetPre.textContent, '✓ 已复制 ' + p.name + ' 接入配置'); }, 'btn primary xs', 'ic-copy'));
  btns.appendChild(btn('导出到 integrations/', async function () {
    try {
      const r = await api('/api/platforms/' + p.id + '/export', { format: fmtSel.value });
      showToast('✓ 已导出至 ' + r.path);
      await loadPlatforms();
    } catch (err) { showToast(err.message); }
  }, 'btn ghost xs'));
  if (!p.builtin) {
    btns.appendChild(btn('删除平台', async function () {
      try {
        await api('/api/platforms/' + p.id, {}, 'DELETE');
        showToast('已删除自定义平台');
        await loadPlatforms();
      } catch (err) { showToast(err.message); }
    }, 'btn danger xs'));
  }
  top.appendChild(btns);

  const rulesDetails = el('details', 'sub-box');
  rulesDetails.appendChild(el('summary', '', '协作规则模板（可粘贴到该平台的全局规则中）'));
  const rulesWrap = el('div', 'stack-sm mt-sm');
  rulesWrap.appendChild(btn('一键复制协作规则', function () { copyText(p.rules_template || '', '✓ 已复制协作规则模板'); }, 'btn ghost xs', 'ic-copy'));
  rulesWrap.appendChild(el('pre', 'code-box sm', p.rules_template || ''));
  rulesDetails.appendChild(rulesWrap);

  panel.replaceChildren(top, snippetPre, rulesDetails);
}

/* ---------- 设置 2：云盘同步 ---------- */
async function loadCloud() {
  const id = ++state.cloudReqId;
  $('cloudError').hidden = true;
  try {
    const res = await Promise.all([api('/api/cloud/status'), api('/api/cloud/conflicts')]);
    if (id !== state.cloudReqId) return;
    state.cloudState = res[0];
    renderCloudState(res[0]);
    renderCloudConflicts(res[1].items || []);
  } catch (err) {
    if (id !== state.cloudReqId) return;
    $('cloudError').textContent = err.message;
    $('cloudError').hidden = false;
  }
}

function setCloudBusy(flag) {
  state.cloudBusy = flag;
  $('cloudPushBtn').disabled = flag || !(state.cloudState && state.cloudState.cloud_dir);
  $('cloudPullBtn').disabled = flag || !(state.cloudState && state.cloudState.remote_heads && state.cloudState.remote_heads.length);
  $('cloudConfigBtn').disabled = flag;
}

function renderCloudState(c) {
  $('cloudBody').hidden = false;
  $('cloudDirText').textContent = c.cloud_dir ? ('云盘目录：' + c.cloud_dir) : '尚未配置私有云盘目录（如 G:\\我的云端硬盘\\MemHub）';
  $('cloudBackupAge').textContent = c.days_since_last_push === null || c.days_since_last_push === undefined
    ? '尚未推送备份'
    : ('距上次成功备份 ' + c.days_since_last_push + ' 天');
  $('cloudBackupHint').textContent = c.last_push ? ('最近写入：' + fmtDate(c.last_push, true)) : (c.message || '配置目录后即可推送不可变快照');

  const tags = $('cloudStateTags');
  const tagNodes = [];
  if (c.dirty) tagNodes.push(el('span', 'tag amber', '有未备份改动'));
  else if (c.cloud_dir) tagNodes.push(el('span', 'tag green', '本地已备份'));
  if (c.pending_pull) tagNodes.push(el('span', 'tag blue', '有远端新快照可拉取'));
  if (c.has_open_conflicts) tagNodes.push(el('span', 'tag red', '存在待裁决冲突'));
  if (!tagNodes.length) tagNodes.push(el('span', 'tag', '未配置'));
  tags.replaceChildren.apply(tags, tagNodes);

  const heads = c.remote_heads || [];
  $('cloudRemoteSummary').textContent = heads.length ? ('检测到 ' + heads.length + ' 台其他设备的快照') : '暂无其他设备快照';

  const sel = $('cloudRemoteSelect');
  sel.hidden = heads.length <= 1;
  const opts = heads.map(function (h) {
    const o = el('option', '', h.device_id.slice(0, 8) + ' · ' + fmtDate(h.created_at, true));
    o.value = h.snapshot_id;
    return o;
  });
  sel.replaceChildren.apply(sel, opts);

  const warns = c.warnings || [];
  const copyWarns = warns.filter(function (w) { return w.indexOf('冲突副本') !== -1; });
  const otherWarns = warns.filter(function (w) { return w.indexOf('冲突副本') === -1; });
  $('cloudCopyWarn').hidden = !copyWarns.length;
  $('cloudCopyWarn').textContent = copyWarns.join('；');
  $('cloudWarn').hidden = !otherWarns.length;
  $('cloudWarn').textContent = otherWarns.join('；');

  setCloudBusy(state.cloudBusy);
}

function renderCloudConflicts(items) {
  const box = $('cloudConflicts');
  box.hidden = !items.length;
  if (!items.length) { box.replaceChildren(); return; }
  const nodes = items.map(function (c) {
    const card = el('div', 'row-card');
    card.appendChild(el('strong', '', '冲突 #' + c.id + ' · ' + c.remote.scope + ' · ' + c.remote.title));
    const cols = el('div', 'diff-cols');
    const L = el('div', 'sub-box'); L.appendChild(el('strong', '', '远端版本')); L.appendChild(el('p', 'hint', c.remote.body));
    const R = el('div', 'sub-box'); R.appendChild(el('strong', '', '本地版本')); R.appendChild(el('p', 'hint', c.local.body));
    cols.appendChild(L); cols.appendChild(R);
    card.appendChild(cols);
    if (c.diff) {
      const det = el('details');
      det.appendChild(el('summary', 'hint', '查看逐行差异'));
      det.appendChild(el('pre', 'code-box sm', c.diff));
      card.appendChild(det);
    }
    const draft = state.cloudDrafts[c.id] || { title: c.remote.title, body: c.remote.body };
    const titleIn = el('input', 'input'); titleIn.value = draft.title;
    const bodyIn = el('textarea', 'textarea'); bodyIn.rows = 3; bodyIn.value = draft.body;
    titleIn.oninput = function () { state.cloudDrafts[c.id] = { title: titleIn.value, body: bodyIn.value }; };
    bodyIn.oninput = function () { state.cloudDrafts[c.id] = { title: titleIn.value, body: bodyIn.value }; };
    card.appendChild(titleIn);
    card.appendChild(bodyIn);

    const btns = el('div', 'row wrap gap-xs');
    Object.keys(RESOLUTIONS).forEach(function (resKey) {
      btns.appendChild(btn(RESOLUTIONS[resKey], async function () {
        setCloudBusy(true);
        const payload = { resolution: resKey, expected_vuid: c.local.vuid };
        if (c.fingerprint) payload.fingerprint = c.fingerprint;
        if (resKey === 'merged') {
          payload.title = titleIn.value.trim();
          payload.body = bodyIn.value;
        }
        try {
          await api('/api/cloud/conflicts/' + c.id + '/resolve', payload);
          delete state.cloudDrafts[c.id];
          showToast('✓ 冲突已裁决');
          await refreshAll();
        } catch (err) {
          if (err.code === 'VERSION_CONFLICT') {
            showToast('数据库已有新版，已保留你的合并草稿，请刷新状态后确认');
          } else {
            showToast('裁决失败：' + err.message);
          }
          await loadCloud();
        } finally {
          setCloudBusy(false);
        }
      }, resKey === 'merged' ? 'btn primary xs' : 'btn ghost xs'));
    });
    card.appendChild(btns);
    return card;
  });
  box.replaceChildren.apply(box, nodes);
}

/* ---------- 设置 3：Markdown 同步与冲突 ---------- */
async function loadMdConflicts() {
  $('mdViewsPath').textContent = '视图目录：' + (state.overview.views_dir || 'views/');
  $('mdSyncSummary').textContent = '待发布 ' + (state.overview.pending || 0) + ' 条 · 未解决冲突 ' + (state.overview.conflicts || 0) + ' 条';
  try {
    const data = await api('/api/conflicts');
    const pending = data.pending || [];
    const pBox = $('mdPendingBox');
    pBox.hidden = !pending.length;
    if (pending.length) {
      pBox.replaceChildren(
        el('summary', '', '待发布到 Markdown 的队列（' + pending.length + ' 条）'),
        el('div', 'stack-sm mt-sm', pending.map(function (p) { return p.scope + ' / ' + p.title; }).join('\n'))
      );
    }
    const box = $('mdConflicts');
    const items = data.items || [];
    if (!items.length) {
      box.replaceChildren(el('p', 'hint', '暂无未解决的 Markdown 手改冲突。'));
      return;
    }
    const cards = items.map(function (c) {
      const card = el('div', 'row-card');
      card.appendChild(el('strong', '', 'Markdown 冲突 #' + c.id + ' · ' + c.memory.scope + ' · ' + c.current.title));
      if (c.db_advanced) card.appendChild(el('div', 'alert warn', '提示：冲突登记后数据库版本已更新，请核对最新差异。'));
      if (c.diff) card.appendChild(el('pre', 'code-box sm', c.diff));
      const btns = el('div', 'row wrap gap-xs');
      btns.appendChild(btn('以数据库为准', async function () {
        await api('/api/conflicts/' + c.id + '/resolve', { expected_vid: c.current.vid, use: 'db' });
        showToast('✓ 已采用数据库版本');
        await refreshAll();
      }, 'btn primary xs'));
      if (c.can_use_file) {
        btns.appendChild(btn('以 Markdown 文件为准', async function () {
          await api('/api/conflicts/' + c.id + '/resolve', { expected_vid: c.current.vid, use: 'file' });
          showToast('✓ 已采用文件快照');
          await refreshAll();
        }, 'btn ghost xs'));
      }
      card.appendChild(btns);
      return card;
    });
    box.replaceChildren.apply(box, cards);
  } catch (err) {
    $('mdConflicts').replaceChildren(el('p', 'alert error', err.message));
  }
}

/* ==================== 项目管理 ==================== */
const manager = {
  statusId: 0, statuses: new Map(), busy: false, scan: null, paths: new Map(), tab: 'projectList'
};

function readablePath(path) {
  return manager.paths.get(path) || path;
}

const projectTabs = [
  ['activeTab', 'projectList', '点击项目即可选用。名称随记忆库同步，置顶、目录和归档仅在本机生效。'],
  ['scanTab', 'organizer', '仅扫描第一层，每个目录最多 500 项。选择后自动保存常用目录。'],
  ['archiveTab', 'archivedList', '点击项目翻阅历史记忆。恢复使用时可选择收起旧交接。']
];

function switchProjectTab(panel) {
  manager.tab = panel;
  projectTabs.forEach(function (entry) {
    const active = panel === entry[1];
    const tab = $(entry[0]);
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
    $(entry[1]).hidden = !active;
    if (active) $('projectHint').textContent = entry[2];
  });
  $('projectSearch').disabled = panel === 'organizer';
  $('projectsDialog').scrollTop = 0;
  if (panel === 'organizer' && !manager.scan) return projectTask(() => scanProjects());
}

projectTabs.forEach(function (entry, index) {
  const tab = $(entry[0]);
  tab.onclick = () => switchProjectTab(entry[1]);
  tab.onkeydown = function (event) {
    const count = projectTabs.length;
    const next = {ArrowRight: (index + 1) % count, ArrowLeft: (index + count - 1) % count,
      Home: 0, End: count - 1}[event.key];
    if (next === undefined) return;
    event.preventDefault();
    $(projectTabs[next][0]).focus();
    switchProjectTab(projectTabs[next][1]);
  };
});

function actorLine(actors) {
  return (actors || []).map(function (a) {
    return (a.kind === 'human' ? '人工记录' : a.actor) + ' · ' + fmtDate(a.last_active_at);
  }).join('　');
}

function matchingStatus(project, row) {
  return row && row.scope === project.scope && row.paths.length === project.paths.length &&
    row.paths.every(p => project.paths.indexOf(p.path) !== -1);
}

async function probeProjects() {
  const id = ++manager.statusId;
  manager.statuses.clear();
  renderProjects();
  try {
    const data = await api('/api/projects/status', {});
    if (id !== manager.statusId || !$('projectsDialog').open) return;
    const projects = new Map(allProjectScopes().map(s => [s.scope, s]));
    data.scopes.forEach(function (row) {
      const s = projects.get(row.scope);
      if (s && matchingStatus(s, row)) {
        manager.statuses.set(row.scope, row);
        row.paths.forEach(p => manager.paths.set(p.path, p.display_path || p.path));
      }
    });
    renderProjects();
  } catch (err) {
    if (id === manager.statusId && $('projectsDialog').open) {
      $('projectList').prepend(el('p', 'hint', '暂时无法核对目录，仍可翻阅记忆。'));
    }
  }
}

function renderProjects() {
  const query = $('projectSearch').value.trim().toLowerCase();
  const groups = [[], []];
  const projects = allProjectScopes();
  const active = projects.filter(s => !s.archived_at);
  $('activeCount').textContent = active.length;
  $('archiveCount').textContent = projects.length - active.length;
  const byScope = new Map(projects.map(s => [s.scope, s]));
  projectOrder(projects, state.topIds).map(scope => byScope.get(scope)).forEach(function (s) {
    const names = [s.display_name, s.scope, s.origin_dir_name].concat(s.paths.map(p => p.split(/[\\/]/).pop()));
    if (!names.some(n => n && n.toLowerCase().includes(query))) return;
    const row = manager.statuses.get(s.scope);
    groups[s.archived_at ? 1 : 0].push(projectCard(s, matchingStatus(s, row) ? row : null));
  });
  ['projectList', 'archivedList'].forEach(function (id, index) {
    const list = $(id);
    list.replaceChildren.apply(list, groups[index]);
    if (!groups[index].length) list.appendChild(el('p', 'project-empty hint',
      query ? '没有匹配的项目' : index ? '暂无归档项目' : '暂无项目，点击「添加项目」或从本机扫描。'));
  });
}

function browseProject(scope) {
  $('projectsDialog').close();
  $('memScope').value = scope;
  ['memQuery', 'memKind', 'memActor'].forEach(id => { $(id).value = ''; });
  $('memStatus').value = 'with_expired';
  state.editingMid = null;
  navigate('profile');
  $('memScope').scrollIntoView({block: 'center'});
}

function confirmProjectAction(title, message, submit) {
  openModal(title, function (box) {
    box.appendChild(el('p', 'project-location', message));
    $('modalSubmit').textContent = title;
    return submit;
  });
}

function projectCard(s, status) {
  const card = el('article', 'project-row');
  const head = el('div', 'project-head');
  const label = s.display_name || s.scope;
  const select = function () {
    if (manager.busy) return;
    if (s.archived_at) return browseProject(s.scope);
    $('projectsDialog').close();
    selectCommandScope(s.scope);
  };
  card.onclick = function (event) {
    if (!event.target.closest('button, details') && !window.getSelection().toString()) select();
  };
  if (!s.archived_at) {
    const pin = btn(s.pinned ? '★' : '☆',
      () => changeProject(s, {pinned: !s.pinned}, s.pinned ? '已取消置顶' : '已置顶'), 'project-pin');
    pin.title = s.pinned ? '取消置顶' : '置顶';
    pin.setAttribute('aria-label', pin.title);
    pin.setAttribute('aria-pressed', String(!!s.pinned));
    head.appendChild(pin);
  }
  const title = btn(label, select, 'project-name');
  title.title = s.archived_at ? '翻阅历史记忆' : '切换到此项目';
  head.appendChild(title);
  appendProjectDetail(head, s);
  const actors = (status ? status.actors : s.actors) || [];
  const stats = el('small', 'project-stats', (s.count || 0) + ' 条记忆 · ' +
    (s.active_handoff_count || 0) + ' 项交接');
  if (actors.length) {
    const recent = actors.slice(0, 2).map(a =>
      (a.kind === 'human' ? '人工记录' : a.actor) + ' · ' + fmtDate(a.last_active_at).slice(5));
    stats.appendChild(el('span', '', recent.join('　') + (actors.length > 2 ? ' +' + (actors.length - 2) : '')));
    stats.title = actorLine(actors);
  }
  head.appendChild(stats);
  const menu = el('details', 'project-menu');
  const more = el('summary', '', '⋯');
  more.setAttribute('aria-label', label + ' 的更多操作');
  const actions = el('div', 'project-actions');
  menu.append(more, actions);
  menu.ontoggle = function () {
    if (menu.open) actions.scrollIntoView({block: 'nearest'});
  };
  const archive = () => changeProject(s, {archive: true}, '已归档，未完交接原样保留');
  const bind = () => editProject(s, '');
  const copy = path => btn('复制路径', async function () {
    const ok = await copyText(readablePath(path), '路径已复制');
    this.textContent = ok ? '已复制' : '复制失败';
    setTimeout(() => { this.textContent = '复制路径'; }, 1600);
  }, 'project-link');
  if (s.archived_at) head.appendChild(btn('恢复使用', () => chooseHandoffs(s), 'project-link'));
  else if (s.paths.length === 1) head.appendChild(copy(s.paths[0]));
  head.appendChild(menu);
  card.appendChild(head);
  actions.append(btn('翻阅历史', () => browseProject(s.scope)), btn('改显示名', () => editProject(s)),
    btn('关联文件夹', bind));
  if (!s.paths.length) {
    const line = el('div', 'project-path');
    line.append(el('span', '', '纯主题项目'), btn('关联文件夹', bind, 'project-link'));
    card.appendChild(line);
  }
  s.paths.forEach(function (path) {
    const info = status && status.paths.find(p => p.path === path);
    const display = (info && info.display_path) || readablePath(path);
    const line = el('div', 'project-path');
    const name = el('span', 'path-text', display);
    name.title = display;
    line.appendChild(name);
    if (s.paths.length > 1 || s.archived_at) line.appendChild(copy(path));
    const relocate = () => editProject(s, path);
    if (info && info.status === 'missing') {
      line.append(el('span', '', '暂未连接（可能离线或已移动）'), btn('重新定位', relocate, 'project-link'));
      if (!s.archived_at) line.appendChild(btn('直接归档', archive, 'project-link'));
    }
    card.appendChild(line);
    const group = el('div', 'project-path-actions');
    if (s.paths.length > 1) group.appendChild(el('small', 'hint', display));
    group.append(btn('重新定位', relocate), btn('解绑', function () {
      confirmProjectAction('解除关联', '仅解除此目录的关联，保留文件和记忆。' + display,
        () => updateProject(s, {old_path: path, unbind: true}, '已解除关联'));
    }));
    actions.appendChild(group);
  });
  if (!s.archived_at) actions.appendChild(btn('归档', archive));
  if (s.can_remove === true) actions.appendChild(btn('移出清单', function () {
    confirmProjectAction('移出清单', '移出空项目「' + label + '」？保留硬盘文件、圆桌历史和目录推荐。', async function () {
      const data = await api('/api/projects/remove', {scope: s.scope});
      feedback(data.status === 'ok' ? '已移出清单' : data.status === 'skipped' ?
        '项目状态已变化，已跳过' : '已移出记录，本机目录状态待核对');
      await refreshProjects();
    });
  }));
  return card;
}

$('projectsDialog').onclick = function (event) {
  const keep = event.target.closest('.project-menu summary');
  this.querySelectorAll('.project-menu[open]').forEach(function (menu) {
    if (!keep || !menu.contains(keep)) menu.open = false;
  });
};
$('projectsDialog').oncancel = function (event) {
  const menu = this.querySelector('.project-menu[open]');
  if (menu) {
    event.preventDefault();
    menu.open = false;
    menu.querySelector('summary').focus();
  }
};

// 写操作串行执行。弹窗内显示一次结果，关闭后不再回放。
function feedback(message) {
  const box = $('projectFeedback');
  box.replaceChildren(el('strong', '', message));
  box.scrollIntoView({block: 'nearest'});
  return box;
}

async function projectTask(task) {
  if (manager.busy) return;
  manager.busy = true;
  const dialog = $('projectsDialog');
  dialog.setAttribute('aria-busy', 'true');
  try {
    await task();
  } catch (err) {
    feedback(err.message);
  } finally {
    manager.busy = false;
    dialog.removeAttribute('aria-busy');
  }
}

async function refreshProjects() {
  ++manager.statusId;
  await refreshAll();
  if (!$('projectsDialog').open) return;
  probeProjects();
  if (manager.scan) {
    manager.scan = null;
    $('scanCount').hidden = true;
    if (manager.tab === 'organizer') {
      try { await scanProjects(); }
      catch (err) { $('scanResults').replaceChildren(el('p', 'hint', err.message)); }
    }
  }
}

async function pickDirectory(title, initial) {
  const options = {title: title};
  if (initial && !/^https?:/i.test(initial)) options.initial_dir = initial;
  const result = await api('/api/pick-directory', options);
  if (result.cancelled) return null;
  manager.paths.set(result.normalized_path, result.path);
  return result.path;
}

function bindPicker(button, input, title, selected, initial, errorBox) {
  button.onclick = async function () {
    if (button.disabled) return;
    button.disabled = true;
    if (errorBox === $('modalError')) errorBox.hidden = true;
    else if (errorBox) errorBox.textContent = '';
    try {
      const path = await pickDirectory(title, input.value.trim() || initial);
      if (!path || input.isConnected === false) return;
      input.value = path;
      if (selected) selected(path);
    } catch (err) {
      if (input.isConnected === false) return;
      if (!errorBox) return showToast(err.message);
      errorBox.textContent = err.message;
      errorBox.hidden = false;
    } finally {
      button.disabled = false;
    }
  };
}

function modalDirectory(box, label, value, required, title, selected, initial) {
  const row = el('div', 'directory-field');
  const wrap = el('label', '', label);
  const input = el('input', 'input');
  input.value = value;
  input.required = required;
  wrap.appendChild(input);
  const picker = btn('选择文件夹…');
  bindPicker(picker, input, title, selected, initial, $('modalError'));
  row.append(wrap, picker);
  box.appendChild(row);
  return input;
}

bindPicker($('sourcePick'), $('srcLocation'), '选择资料目录', null, '', $('srcStatus'));
bindPicker($('airdropPick'), $('airdropTargetDir'), '选择项目目录', () => $('airdropTargetDir').oninput());

function editProject(project, oldPath) {
  const binding = oldPath !== undefined;
  const title = !project ? '添加项目' : binding ? (oldPath ? '重新定位' : '关联文件夹') : '修改显示名称';
  openModal(title, function (box) {
    function field(label, value, required) {
      const wrap = el('label', '', label);
      const input = el('input', 'input');
      input.required = required;
      input.value = value;
      wrap.appendChild(input);
      box.appendChild(wrap);
      return input;
    }
    if (project) {
      const heading = el('strong', '', project.display_name || project.scope);
      appendProjectDetail(heading, project);
      box.appendChild(heading);
    }
    if (project && !binding) box.appendChild(el('p', 'hint', '仅修改在 MemHub 中的称呼，不动硬盘目录'));
    if (oldPath) box.appendChild(el('p', 'hint project-location', '原位置 · ' + readablePath(oldPath)));
    const name = !binding && field('显示名称', project ? project.display_name || project.scope : '', true);
    const path = (!project || binding) && modalDirectory(box,
      binding ? '新位置（绝对路径）' : '关联文件夹（选填绝对路径）', '', binding, title, function (value) {
        if (!project && !name.value.trim()) name.value = value.split(/[\\/]/).pop();
      }, readablePath(oldPath));
    return async function () {
      if (!project) {
        const body = {display_name: name.value.trim()};
        if (path.value.trim()) body.workspace_path = path.value.trim();
        const data = await api('/api/projects', body);
        feedback(data.status === 'pending' ? '项目已创建，文件夹待重新关联' : '已添加项目');
        $('projectSearch').value = '';
        switchProjectTab('projectList');
        await refreshProjects();
      } else {
        const body = binding ? {new_path: path.value.trim()} : {display_name: name.value.trim()};
        if (oldPath) body.old_path = oldPath;
        await updateProject(project, body, binding ? '已更新关联目录' : '已修改显示名称');
      }
    };
  });
}

function changeProject(project, body, message) {
  return projectTask(() => updateProject(project, body, message));
}

async function updateProject(project, body, message) {
  const data = await api('/api/projects/update', Object.assign({scope: project.scope}, body));
  const box = feedback(data.status === 'skipped' ? '项目状态已变化，已跳过' : message);
  if (data.status === 'ok' && (body.archive || (body.old_path && body.new_path))) {
    showReceipt(box, [data], body.archive ? [data] : []);
  }
  await refreshProjects();
}

function showReceipt(box, projects, archives) {
  if (!projects.length) return;
  const details = el('details');
  details.appendChild(el('summary', '', '善后回执 · ' + projects.length + ' 个项目'));
  projects.forEach(function (p) {
    const row = el('div', 'stack-sm project-location mt-sm');
    row.append(el('strong', '', '原名称 · ' + p.former_name),
      el('div', '', '原位置 · ' + (p.old_paths.map(readablePath).join('、') || '未关联')),
      el('div', '', '现位置 · ' + (p.new_paths.map(readablePath).join('、') || '未关联')));
    if (p.actors.length) row.appendChild(el('small', '', actorLine(p.actors)));
    details.appendChild(row);
  });
  box.appendChild(details);
  if (archives.length) box.appendChild(btn('撤销归档', () => projectTask(async function () {
    let restored = 0;
    for (const item of archives) {
      const data = await api('/api/projects/update', {
        scope: item.scope, undo_archive: true, expected_archived_at: item.archived_at
      });
      if (data.status === 'ok') restored++;
    }
    feedback('已撤销归档 ' + restored + ' 项，跳过 ' + (archives.length - restored) + ' 项。目录位置保持不变。');
    await refreshProjects();
  })));
}

function chooseHandoffs(project) {
  const scope = project.scope;
  const id = manager.statusId;
  return projectTask(async function () {
    const data = await api('/api/projects/status', {scope: scope});
    if (id !== manager.statusId || !$('projectsDialog').open) return;
    const row = data.scopes.find(s => s.scope === scope);
    const current = allProjectScopes().find(s => s.scope === scope);
    if (!current || current.archived_at !== project.archived_at || !matchingStatus(current, row)) {
      throw new Error('项目状态已变化，请刷新后重试');
    }
    openModal('恢复使用 · ' + projectLabel(project), function (box) {
      box.appendChild(el('p', 'hint', '不勾选的交接将继续推进。勾选要收起的旧交接，收起结果会随记忆库同步。'));
      const choices = data.active_handoffs.map(function (h) {
        const label = el('label', 'project-check');
        const check = el('input');
        check.type = 'checkbox';
        label.append(check, el('span', '', h.title + ' · ' + h.slot + ' · ' + fmtDate(h.created_at)));
        box.appendChild(label);
        return {check: check, handoff: h};
      });
      if (!choices.length) box.appendChild(el('span', '', '没有未完交接'));
      $('modalSubmit').textContent = '恢复使用';
      return function () {
        const selected = choices.filter(c => c.check.checked).map(c => ({
          mid: c.handoff.mid, expected_vuid: c.handoff.vuid
        }));
        return restoreProject(scope, project.archived_at, selected);
      };
    });
  });
}

async function restoreProject(scope, stamp, selected) {
  const body = {scope: scope, restore: true, expected_archived_at: stamp};
  if (selected) body.archive_handoffs = selected;
  const data = await api('/api/projects/update', body);
  const pending = data.status === 'pending';
  const message = pending ? '本机项目尚未解档' : data.status === 'skipped' ? '归档状态已变化，已跳过' : '已恢复使用';
  const box = feedback(message + (selected ? ' · 收起 ' + data.archived_handoffs.length +
    ' 项交接，跳过 ' + data.skipped_handoffs.length + ' 项' : ''));
  if (data.sync_status === 'pending') box.appendChild(el('small', '', 'Markdown 目录待刷新'));
  if (pending) box.appendChild(btn('仅重试本机解档', () => projectTask(() => restoreProject(scope, stamp))));
  await refreshProjects();
}

/* ==================== 第一层目录整理 ==================== */
function projectBatches(action, items) {
  const removing = action === 'remove';
  const make = list => removing ? {receipts: list} : {action: action, items: list};
  const encoder = new TextEncoder();
  const size = value => encoder.encode(JSON.stringify(value)).length;
  const empty = size(make([]));
  const limit = 48 * 1024;
  const batches = [];
  let batch = [], bytes = empty;
  items.forEach(function (item) {
    const length = size(item);
    if (length + empty > limit) throw new Error('单项目路径或凭证过长，请缩短后重试');
    if (batch.length && bytes + 1 + length > limit) {
      batches.push(make(batch));
      batch = [];
      bytes = empty;
    }
    bytes += length + (batch.length ? 1 : 0);
    batch.push(item);
  });
  if (batch.length) batches.push(make(batch));
  return batches;
}

async function submitBatches(action, items) {
  const url = action === 'remove' ? '/api/projects/remove' : '/api/projects/organize';
  const projects = new Map();
  const results = [];
  let error = '';
  for (const batch of projectBatches(action, items)) {
    try {
      const data = await api(url, batch);
      data.results.forEach(r => results.push(r));
      if (data.receipt) data.receipt.projects.forEach(function (p) {
        // 同一项目可能跨批移动多个目录，保留首次旧位置与最终新位置。
        const first = projects.get(p.scope);
        if (first) first.new_paths = p.new_paths;
        else projects.set(p.scope, p);
      });
    } catch (err) {
      error = err.message;
      break; // 不自动重放状态未知的写请求，保留前面各批的结果和凭证
    }
  }
  return {results: results, projects: Array.from(projects.values()), error: error};
}

async function organizeProjects(action, items) {
  if (!items.length) throw new Error('请先勾选要处理的目录');
  const adding = action === 'batch_add';
  const removing = action === 'remove';
  const archived = new Set(allProjectScopes().filter(s => s.archived_at).map(s => s.scope));
  const data = await submitBatches(action, items);
  const completed = data.results.filter(r => r.status === 'ok' || r.status === 'removed').length;
  const pending = data.results.filter(r => r.status === 'pending').length;
  const skipped = data.results.length - completed - pending;
  const title = removing ? '撤销添加' : adding ? '添加项目' : action === 'link_existing' ?
    '关联已有项目' : action === 'rebind_only' ? '更新位置' : '更新位置并归档';
  const box = feedback(title + ' · 完成 ' + completed + ' 项，跳过 ' + skipped + ' 项，待处理 ' + pending + ' 项');
  if (data.error) box.appendChild(el('span', '', (items.length - data.results.length) + ' 项未确认，请重新核对。' + data.error));
  if (pending || skipped) {
    const details = el('details');
    details.appendChild(el('summary', '', '查看未完成项'));
    data.results.forEach(function (r) {
      if (r.status === 'ok' || r.status === 'removed') return;
      const reason = r.status === 'pending' ?
        (adding ? '已创建，请重新关联目录' : removing ? '已移出记录，请核对本机目录' : '位置已更新，请单独归档') :
        '已跳过，项目或目录可能已变化';
      details.appendChild(el('p', 'hint', (readablePath(r.path) || r.scope) + ' · ' + reason + (r.message ? ' · ' + r.message : '')));
    });
    box.appendChild(details);
  }
  const receipts = adding ? data.results.filter(r => r.receipt).map(r => r.receipt) :
    removing && data.error ? items.slice(data.results.length) : [];
  if (receipts.length) box.appendChild(btn(removing ? '重试撤销未确认项' : '撤销本次添加',
    () => projectTask(() => organizeProjects('remove', receipts))));
  const undo = new Map();
  data.results.forEach(function (r) {
    if (r.status === 'ok' && r.archived_at && !archived.has(r.scope)) undo.set(r.scope, r);
  });
  showReceipt(box, data.projects, Array.from(undo.values()));
  await refreshProjects();
}

function scanRoots() {
  return manager.scan.roots.map(r => r.path);
}

async function scanProjects(roots) {
  if (roots) {
    await api('/api/projects/organize', {action: 'save_scan_roots', scan_roots: roots});
  }
  const data = await api('/api/projects/scan-dirs', {});
  manager.scan = data;
  data.roots.concat(data.link_candidates, data.moved_candidates, data.untracked_dirs).forEach(function (row) {
    manager.paths.set(row.path, row.display_path || row.path);
  });
  data.ignored_dirs.forEach(path => manager.paths.set(path, (data.ignored_display_paths || {})[path] || path));
  renderScan(data);
}

async function addScanRoot(path) {
  if (!path || !$('projectsDialog').open) return;
  if (!manager.scan) await scanProjects();
  await scanProjects(scanRoots().concat(path));
  $('scanRootInput').value = '';
  $('manualRoot').hidden = true;
  $('manualToggle').setAttribute('aria-expanded', 'false');
}

function toggleRecommendation(path, ignore) {
  return projectTask(async function () {
    await api('/api/projects/organize', {action: ignore ? 'ignore_dir' : 'unignore_dir', path: path});
    await scanProjects();
    feedback(ignore ? '已停止推荐该目录，仍可手动添加。' : '已恢复推荐');
  });
}

function renderScan(data) {
  const chips = $('scanRoots');
  chips.replaceChildren();
  const box = $('scanResults');
  box.replaceChildren();
  data.roots.forEach(function (root) {
    const chip = el('span', 'scan-chip');
    const remove = btn('×', () => projectTask(() => scanProjects(scanRoots().filter(p => p !== root.path))),
      'project-link');
    remove.setAttribute('aria-label', '移除扫描目录 ' + readablePath(root.path));
    chip.append(el('span', '', readablePath(root.path)), remove);
    chips.appendChild(chip);
    if (root.truncated || root.status === 'missing') {
      box.appendChild(el('p', 'hint', readablePath(root.path) +
        (root.truncated ? ' · 仅扫描前 500 项' : ' · 暂不可访问，已跳过')));
    }
  });

  const links = [], moves = [], adds = [];
  const movePaths = new Set(data.moved_candidates.map(r => r.path));
  const count = new Set(data.link_candidates.concat(data.moved_candidates, data.untracked_dirs).map(r => r.path)).size;
  $('scanCount').textContent = count;
  $('scanCount').hidden = false;
  if (!count) box.appendChild(el('p', 'project-empty hint', data.roots.length ?
    '本次没有发现待整理的目录。' : '选择常用根目录，查找可以关联、更新位置或添加的文件夹。'));

  function section(title) {
    const group = el('section', 'scan-group');
    const head = el('div', 'row wrap between');
    const actions = el('div', 'row wrap gap-xs');
    head.append(el('h3', '', title), actions);
    group.appendChild(head);
    box.appendChild(group);
    return {list: group, actions: actions};
  }
  function choice(group, list, item, title, path) {
    const row = el('div', 'scan-item');
    const label = el('label', 'project-check');
    const check = el('input');
    check.type = 'checkbox';
    const text = el('span');
    text.append(el('strong', '', title), el('small', 'hint', path));
    label.append(check, text);
    row.appendChild(label);
    group.list.appendChild(row);
    list.push({check: check, item: item});
    check.onchange = function () {
      if (check.checked && item.new_path) links.concat(moves).forEach(function (other) {
        const sameOld = item.old_path && item.old_path === other.item.old_path && item.scope === other.item.scope;
        if (check !== other.check && (item.new_path === other.item.new_path || sameOld)) other.check.checked = false;
      });
      syncButtons();
    };
    return {check: check, row: row};
  }
  const selected = list => list.filter(c => c.check.checked).map(c => c.item);
  const apply = (action, list) => projectTask(() => organizeProjects(action, selected(list)));
  const link = btn('关联所选项目', () => apply('link_existing', links), 'btn primary sm');
  const move = btn('仅更新位置', () => apply('rebind_only', moves));
  const archive = btn('更新位置并归档', () => apply('rebind_and_archive', moves));
  const add = btn('', () => apply('batch_add', adds), 'btn primary sm');
  function syncButtons() {
    link.disabled = !selected(links).length;
    move.disabled = archive.disabled = !selected(moves).length;
    const total = selected(adds).length;
    add.disabled = !total;
    add.textContent = '添加所选（' + total + '）';
  }
  if (data.link_candidates.length) {
    const group = section('直接关联到已有项目');
    group.actions.appendChild(link);
    data.link_candidates.forEach(function (row) {
      row.matches.forEach(function (m) {
        const label = m.display_name + (row.ambiguous ? ' · ' + m.scope : '');
        const entry = choice(group, links, {scope: m.scope, new_path: row.path},
          '关联到已有项目：' + label + '（' + m.memory_count + ' 条记忆，未关联文件夹）', row.display_path);
        entry.check.checked = !row.ambiguous && !movePaths.has(row.path);
      });
    });
  }
  if (data.moved_candidates.length) {
    const group = section('可能已搬家的项目');
    group.actions.append(move, archive);
    data.moved_candidates.forEach(function (row) {
      row.candidates.forEach(function (c) {
        choice(group, moves, {scope: c.scope, old_path: c.old_path, new_path: row.path},
          scopeLabel(c.scope), readablePath(c.old_path) + ' → ' + row.display_path);
      });
    });
  }
  if (data.untracked_dirs.length) {
    const group = section('尚未收录的新文件夹');
    group.actions.appendChild(add);
    data.untracked_dirs.forEach(function (row) {
      const entry = choice(group, adds, {workspace_path: row.path, display_name: row.name}, row.name, row.display_path);
      entry.row.appendChild(btn('不再推荐', () => toggleRecommendation(row.path, true), 'project-link'));
    });
  }
  syncButtons();
  if (data.ignored_dirs.length) {
    const ignored = el('details');
    ignored.appendChild(el('summary', '', '不再推荐的文件夹（' + data.ignored_dirs.length + '）'));
    data.ignored_dirs.forEach(function (path) {
      const row = el('div', 'scan-item');
      row.append(el('span', 'hint', readablePath(path)), btn('恢复推荐', () => toggleRecommendation(path, false), 'project-link'));
      ignored.appendChild(row);
    });
    box.appendChild(ignored);
  }
}

$('manageProjects').onclick = function () {
  if (manager.busy) return;
  $('projectSearch').value = '';
  $('projectFeedback').replaceChildren();
  $('manualRoot').hidden = true;
  $('manualToggle').setAttribute('aria-expanded', 'false');
  $('scanRootInput').value = '';
  $('scanResults').replaceChildren();
  $('scanRoots').replaceChildren();
  $('scanCount').hidden = true;
  manager.scan = null;
  switchProjectTab('projectList');
  $('projectsDialog').showModal();
  probeProjects();
};
$('projectsDialog').onclose = function () {
  ++manager.statusId;
  $('projectFeedback').replaceChildren();
};
$('projectSearch').oninput = renderProjects;
$('projectAdd').onclick = () => editProject();
$('scanProjects').onclick = () => projectTask(() => scanProjects());
$('pickScanRoot').onclick = () => projectTask(async function () {
  const path = await pickDirectory('选择扫描根目录');
  if (path) await addScanRoot(path);
});
$('manualToggle').onclick = function () {
  const form = $('manualRoot');
  form.hidden = !form.hidden;
  this.setAttribute('aria-expanded', String(!form.hidden));
  if (!form.hidden) $('scanRootInput').focus();
};
$('manualRoot').onsubmit = function (event) {
  event.preventDefault();
  return projectTask(() => addScanRoot($('scanRootInput').value.trim()));
};

/* ==================== 通用模态框 ==================== */
let modalSubmitFn = null;
function openModal(title, builder) {
  $('modalTitle').textContent = title;
  $('modalError').hidden = true;
  $('modalSubmit').textContent = '确认';
  const body = $('modalBody');
  body.replaceChildren();
  modalSubmitFn = builder(body);
  $('modal').showModal();
}

$('modalForm').onsubmit = async function (e) {
  e.preventDefault();
  if (!modalSubmitFn) { $('modal').close(); return; }
  $('modalError').hidden = true;
  $('modalSubmit').disabled = true;
  try {
    await modalSubmitFn();
    $('modal').close();
  } catch (err) {
    $('modalError').textContent = err.message;
    $('modalError').hidden = false;
  } finally {
    $('modalSubmit').disabled = false;
  }
};
$('modalCancel').onclick = function () { $('modal').close(); };
$('modalClose').onclick = function () { $('modal').close(); };

/* ==================== 事件绑定 ==================== */
document.querySelectorAll('.nav button[data-page]').forEach(function (b) {
  b.onclick = function () { navigate(b.dataset.page); };
});

document.querySelectorAll('[data-theme-choice]').forEach(function (b) {
  b.onclick = function () {
    applyTheme(b.dataset.themeChoice);
    state.uiPrefs = Object.assign({}, state.uiPrefs, { theme: b.dataset.themeChoice });
    saveUiPrefs();
  };
});

document.querySelectorAll('[data-close]').forEach(function (b) {
  b.onclick = function () {
    const dlg = b.closest('dialog');
    if (dlg) dlg.close();
  };
});

$('refreshAll').onclick = refreshAll;
$('openQuickAdd').onclick = function () { openQuickAdd(); };
$('profileAddBtn').onclick = $('memEmptyAction').onclick = function () {
  openQuickAdd({ scope: $('memScope').value || 'global' });
};
$('memEmptyInitPrompt').onclick = function () {
  const p = getEffectivePrompts().find(function (x) { return x.id === 'init_interview'; });
  if (p) usePrompt(p, { trackUsage: false });
};

$('copyUserCardQuick').onclick = function () {
  if (state.userCardData && state.userCardData.markdown) {
    copyText(state.userCardData.markdown, '✓ 已复制 300 字个人习惯，可直接发给任意新 AI');
  }
};

document.querySelectorAll('#presetTabs button[data-preset]').forEach(function (b) {
  b.onclick = function () { selectPreset(b.dataset.preset); };
});
['optGlobal', 'optCard', 'optPortfolio', 'optPlaybook'].forEach(function (id) {
  $(id).onchange = loadContextPack;
});
$('customTaskInput').oninput = renderPackPreview;

$('copyPackBtn').onclick = function () {
  copyText(buildFinalPackText(), '✓ 已复制上下文开场白！直接 Ctrl+V 贴给网页 AI 或新窗口');
};

$('clearAttachedFiles').onclick = function () {
  state.attachedFiles = [];
  renderAttachedFiles();
  renderPackPreview();
};

$('toggleAirdrop').onclick = function () {
  const box = $('airdropBox');
  box.hidden = !box.hidden;
  $('airdropSubmit').disabled = !$('airdropTargetDir').value.trim();
};
$('airdropTargetDir').oninput = function () {
  $('airdropSubmit').disabled = !$('airdropTargetDir').value.trim();
};
$('airdropSubmit').onclick = async function () {
  const targetDir = $('airdropTargetDir').value.trim();
  if (!targetDir) return;
  $('airdropSubmit').disabled = true;
  $('airdropResult').textContent = '正在写入…';
  const payload = {
    target_dir: targetDir,
    preset: state.preset,
    include_global: $('optGlobal').checked,
    include_user_card: $('optCard').checked,
    include_portfolio: $('optPortfolio').checked
  };
  if (state.cmdScope) payload.scope = state.cmdScope;
  if ($('optPlaybook').value) payload.playbooks = [$('optPlaybook').value];
  try {
    const res = await api('/api/brief/airdrop', payload);
    $('airdropResult').textContent = '✓ 已写入：' + res.path;
    showToast('✓ 已写入 .memhub/ACTIVE_BRIEF.md');
  } catch (err) {
    $('airdropResult').textContent = '写入失败：' + err.message;
  } finally {
    $('airdropSubmit').disabled = false;
  }
};

$('addCustomPromptBtn').onclick = function () { openPromptEditor(null); };
$('copyProfileRefreshPrompt').onclick = function () {
  const p = getEffectivePrompts().find(function (x) { return x.id === 'refresh_my_profile'; });
  if (p) usePrompt(p, { trackUsage: false });
};

// 我的画像筛选
['memScope', 'memKind', 'memActor', 'memStatus'].forEach(function (id) {
  $(id).onchange = loadMemories;
});
$('memQuery').oninput = function () {
  clearTimeout(state.memTimer);
  state.memTimer = setTimeout(loadMemories, 200);
};
$('memClear').onclick = function () { $('memQuery').value = ''; loadMemories(); };

// 工具栏切换
document.querySelectorAll('.tool-tile[data-tool]').forEach(function (b) {
  b.onclick = function () { switchTool(b.dataset.tool); };
});
$('catalogQuery').oninput = function () {
  clearTimeout(state.catalogTimer);
  state.catalogTimer = setTimeout(searchCatalog, 220);
};
$('catalogType').onchange = searchCatalog;
$('catalogScanBtn').onclick = function () { runCatalogScan(false); };
$('catalogRebuildBtn').onclick = function () { runCatalogScan(true); };
$('catalogSourcesBtn').onclick = openSourcesDialog;

$('distillCopyBtn').onclick = copyDistillPack;
$('importPreviewBtn').onclick = async function () {
  const raw = $('importInput').value.trim();
  if (!raw) { $('importStatus').textContent = '请先粘贴网页 AI 的回复内容'; return; }
  $('importStatus').textContent = '正在校验…';
  try {
    const data = await api('/api/import/preview', { text: raw });
    state.importReports = data.items || [];
    $('importStatus').textContent = '识别到 ' + state.importReports.length + ' 条建议，请核对后勾选入库';
    renderImportRows();
  } catch (err) {
    $('importStatus').textContent = '识别失败：' + err.message;
    state.importReports = [];
    $('importRows').replaceChildren();
    updateImportApplyBtn();
  }
};

$('importApplyBtn').onclick = async function () {
  const selected = [];
  document.querySelectorAll('#importRows .imp-check:checked').forEach(function (cb) {
    const rep = state.importReports[Number(cb.dataset.index)];
    if (rep) selected.push(buildImportProposal(rep));
  });
  if (!selected.length) return;
  $('importApplyBtn').disabled = true;
  $('importStatus').textContent = '正在保存…';
  try {
    const res = await api('/api/import/apply', { items: selected });
    $('importStatus').textContent = '✓ 成功保存 ' + res.applied + ' 条记忆！';
    $('importInput').value = '';
    state.importReports = [];
    $('importRows').replaceChildren();
    showToast('✓ 已存进本机记忆库');
    await refreshAll();
  } catch (err) {
    $('importStatus').textContent = '部分或全部保存失败：' + err.message;
  } finally {
    updateImportApplyBtn();
  }
};

$('inboxScanBtn').onclick = refreshInbox;
$('inboxCopyPromptBtn').onclick = function () {
  const p = getEffectivePrompts().find(function (x) { return x.id === 'desktop_organize_prompt'; });
  if (p) usePrompt(p, { trackUsage: false });
};
function collectInboxMoves(items, cards) {
  const moves = [];
  cards.forEach(function (card) {
    const cb = card.querySelector('.inbox-cb');
    if (!cb || !cb.checked) return;
    const it = items[Number(card.dataset.index)];
    if (!it) return;
    moves.push({
      confirmed: true,
      src_path: it.src_path,
      dst_dir: card.querySelector('.inbox-dst').value.trim(),
      expected_size: it.file_size,
      expected_mtime_ns: it.mtime_ns_text,
      expected_sha256: it.sha256,
      on_conflict: card.querySelector('.inbox-conflict').value
    });
  });
  return moves;
}

$('inboxApplyBtn').onclick = async function () {
  if (!state.inboxData || !state.inboxData.items) return;
  const moves = collectInboxMoves(state.inboxData.items, Array.from(document.querySelectorAll('#inboxRows .row-card')));
  if (!moves.length) return;
  $('inboxApplyBtn').disabled = true;
  $('inboxResults').textContent = '正在安全校验并移动…';
  try {
    const res = await api('/api/inbox/apply', { moves: moves });
    $('inboxResults').textContent = '完成：移动 ' + res.moved + ' 个，跳过 ' + res.skipped + ' 个，失败 ' + res.failed + ' 个';
    showToast('✓ 桌面整理执行完成（可随时一键撤销）');
    await refreshInbox();
  } catch (err) {
    $('inboxResults').textContent = '移动失败：' + err.message;
  } finally {
    updateInboxApplyBtn();
  }
};

$('portfolioScope').onchange = function () { loadPortfolio(false); };
$('copyPortfolioBtn').onclick = function () { loadPortfolio(true); };

// 设置页事件
document.querySelectorAll('#settingsTabs button[data-stab]').forEach(function (b) {
  b.onclick = function () { switchSettingsTab(b.dataset.stab); };
});

$('addPlatformBtn').onclick = function () {
  openModal('新增自定义 AI 平台', function (box) {
    const idIn = el('input', 'input'); idIn.placeholder = '小写字母/数字（如 cursor）'; idIn.required = true;
    const nameIn = el('input', 'input'); nameIn.placeholder = '显示名称（如 Cursor）'; nameIn.required = true;
    const fmtIn = el('select', 'select-sm');
    [['mcp_json', 'MCP JSON'], ['mcp_toml', 'MCP TOML'], ['cli', 'CLI']].forEach(function (pair) {
      const o = el('option', '', pair[1]); o.value = pair[0]; fmtIn.appendChild(o);
    });
    const L1 = el('label', '', '平台 ID'); L1.appendChild(idIn);
    const L2 = el('label', '', '名称'); L2.appendChild(nameIn);
    const L3 = el('label', '', '接入格式'); L3.appendChild(fmtIn);
    box.appendChild(L1); box.appendChild(L2); box.appendChild(L3);
    return async function () {
      await api('/api/platforms', { id: idIn.value.trim(), name: nameIn.value.trim(), format: fmtIn.value });
      showToast('✓ 已添加平台');
      await loadPlatforms();
    };
  });
};

$('cloudConfigBtn').onclick = function () {
  openModal('配置私有云盘同步目录', function (box) {
    box.appendChild(el('p', 'hint', '请填写已挂载云盘中的专用子目录（例如 G:\\我的云端硬盘\\MemHub），活跃数据库仍留在本机。'));
    const dirIn = modalDirectory(box, '云盘目录绝对路径',
      (state.cloudState && state.cloudState.cloud_dir) || '', true, '选择私有云盘同步目录');
    dirIn.placeholder = 'G:\\我的云端硬盘\\MemHub';
    return async function () {
      await api('/api/cloud/config', { cloud_dir: dirIn.value.trim() });
      showToast('✓ 云盘目录已保存');
      await loadCloud();
    };
  });
};

$('cloudPushBtn').onclick = async function () {
  setCloudBusy(true);
  try {
    const r = await api('/api/cloud/push', {});
    showToast(r.message || '✓ 已推送快照到云盘目录');
    await loadCloud();
  } catch (err) {
    showToast('推送失败：' + err.message);
  } finally {
    setCloudBusy(false);
  }
};

$('cloudPullBtn').onclick = async function () {
  setCloudBusy(true);
  const body = {};
  if (!$('cloudRemoteSelect').hidden && $('cloudRemoteSelect').value) {
    body.snapshot_id = $('cloudRemoteSelect').value;
  }
  try {
    await api('/api/cloud/pull', body);
    showToast('✓ 已从云盘拉取并合并');
    await refreshAll();
  } catch (err) {
    showToast('拉取失败：' + err.message);
  } finally {
    setCloudBusy(false);
  }
};

$('mdCheckBtn').onclick = async function () {
  try {
    const r = await api('/api/sync', { check: true });
    $('mdSyncReport').hidden = false;
    $('mdSyncReport').textContent = '预览结果：预计导入 ' + r.imported + ' 条，导出 ' + r.exported + ' 条，新增冲突 ' + r.new_conflicts + ' 条';
  } catch (err) { showToast(err.message); }
};

$('mdApplyBtn').onclick = async function () {
  try {
    const r = await api('/api/sync', { check: false });
    $('mdSyncReport').hidden = false;
    $('mdSyncReport').textContent = '同步完成：导入 ' + r.imported + ' 条，导出 ' + r.exported + ' 条，新增冲突 ' + r.new_conflicts + ' 条';
    showToast('✓ Markdown 同步完成');
    await refreshAll();
  } catch (err) { showToast(err.message); }
};

$('mergeScopeBtn').onclick = function () {
  openModal('合并两个重复项目', function (box) {
    const projects = activeProjectScopes();
    const src = el('select', 'select-sm');
    const dst = el('select', 'select-sm');
    projects.forEach(function (s) {
      const o1 = el('option', '', projectLabel(s)); o1.value = s.scope; src.appendChild(o1);
      const o2 = el('option', '', projectLabel(s)); o2.value = s.scope; dst.appendChild(o2);
    });
    if (projects.length > 1) dst.selectedIndex = 1;
    const L1 = el('label', '', '要迁出的旧项目名'); L1.appendChild(src);
    const L2 = el('label', '', '保留的目标项目名'); L2.appendChild(dst);
    box.appendChild(L1); box.appendChild(L2);
    return async function () {
      if (src.value === dst.value) throw new Error('请选择两个不同的项目');
      await api('/api/scopes/merge', { source_scope: src.value, target_scope: dst.value, preview: false });
      showToast('✓ 已合并项目，旧名保留为别名');
      await refreshAll();
    };
  });
};

/* ==================== 启动与独立窗口保活 ==================== */
if (document.documentElement.dataset.appMode === 'true' && typeof EventSource !== 'undefined') {
  const es = new EventSource('/api/lifecycle');
  window.addEventListener('beforeunload', function () { es.close(); });
}

refreshAll();
