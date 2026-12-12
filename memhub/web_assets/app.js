'use strict';

const lifecycle = document.documentElement.dataset.appMode === 'true'
  ? new EventSource('/api/lifecycle') : null;

const $ = id => document.getElementById(id);
const kinds = {fact: '事实', decision: '决策', preference: '偏好', pitfall: '避坑', handoff: '交接'};
const formats = {mcp_json: 'MCP JSON', mcp_toml: 'MCP TOML', cli: '通用 CLI'};
const pages = {browse: '记忆浏览', sync: '同步与备份', platforms: '平台接入'};
let page = 'browse', overview, kind = '', selected, platformId;
let refreshId = 0, searchId = 0, readerId = 0, timer, toastTimer;

function el(tag, cls = '', text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

function option(label, value) {
  const node = el('option', '', label);
  node.value = value;
  return node;
}

function icon(name) {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  const use = document.createElementNS(ns, 'use');
  use.setAttribute('href', '#' + name);
  svg.setAttribute('aria-hidden', 'true');
  svg.append(use);
  return svg;
}

function button(label, action, cls = '', symbol) {
  const node = el('button', cls, label);
  node.type = 'button';
  if (symbol) node.prepend(icon(symbol));
  node.addEventListener('click', action);
  return node;
}

function toast(message, bad = false) {
  clearTimeout(toastTimer);
  $('toast').textContent = message;
  $('toast').classList.toggle('bad', bad);
  $('toast').hidden = false;
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, bad ? 6500 : 3100);
}

async function api(url, body, method = 'POST') {
  const response = await fetch(url, body === undefined ? {} : {
    method, headers: {'Content-Type': 'application/json', 'X-MemHub-CSRF': overview.csrf_token},
    body: JSON.stringify(body)
  });
  const result = await response.json();
  if (!result.ok) {
    throw Object.assign(new Error(result.error.message), {
      status: response.status, code: result.error.code, data: result.data
    });
  }
  return result.data;
}

function failure(error, inDialog = false) {
  const message = error instanceof TypeError ? '无法连接本地服务，请确认管理台已启动。' : error.message;
  if (inDialog && $('modal').open) $('modalError').textContent = message;
  else toast(message, true);
}

async function copyText(text, status, current = () => true) {
  try {
    await navigator.clipboard.writeText(text);
    if (!current()) return;
    if (status) status.textContent = '已复制 · ' + status.textContent.replace(/^已复制 · /, '');
    else toast('已复制到剪贴板');
  } catch {
    if (!current()) return;
    const input = el('textarea');
    input.readOnly = true;
    input.rows = 6;
    input.value = text;
    input.className = 'wide';
    showDialog('请手动复制', input, '完成', async () => {});
    input.select();
  }
}

function showDialog(title, content, label, action) {
  const modal = $('modal');
  $('modalTitle').textContent = title;
  $('modalBody').replaceChildren(content);
  $('modalError').textContent = '';
  $('submit').disabled = false;
  $('submit').textContent = label;
  $('modalForm').onsubmit = async event => {
    event.preventDefault();
    if ($('submit').disabled) return;
    $('cancel').disabled = $('submit').disabled = true;
    try {
      if (await action() !== false) modal.close();
    } catch (error) {
      if (error.status === 409) {
        modal.close();
        if (await refresh()) toast(error.message + '。已刷新，请重新核对。', true);
      } else failure(error, true);
    } finally {
      $('cancel').disabled = $('submit').disabled = false;
    }
  };
  modal.showModal();
}

$('cancel').addEventListener('click', () => $('modal').close());
$('modal').addEventListener('cancel', event => {
  if ($('cancel').disabled) event.preventDefault();
});

let catalogMode = false, catalogId = 0, scanId = 0, catalogTimer;

function updateBrowseMode() {
  const browsing = page === 'browse';
  $('browseMode').hidden = !browsing;
  $('showCore').setAttribute('aria-pressed', !catalogMode);
  $('showCatalog').setAttribute('aria-pressed', catalogMode);
  $('browse').hidden = !browsing || catalogMode;
  $('catalog').hidden = !browsing || !catalogMode;
  clearTimeout(timer);
  clearTimeout(catalogTimer);
  ++searchId;
  ++readerId;
  ++wakeId;
  ++catalogId;
  ++scanId;
  $('scanReport').replaceChildren();
}

function switchBrowseMode(catalog) {
  if (catalogMode === catalog) return;
  catalogMode = catalog;
  updateBrowseMode();
  refresh();
}

$('showCore').onclick = () => switchBrowseMode(false);
$('showCatalog').onclick = () => switchBrowseMode(true);

function navigate(next) {
  page = next;
  $('heading').textContent = pages[next];
  $('refreshText').textContent = next === 'sync' ? '刷新状态' : '刷新';
  document.title = pages[next] + ' · MemHub';
  for (const link of document.querySelectorAll('nav button')) {
    const active = link.dataset.page === page;
    if (active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
    $(link.dataset.page).hidden = !active;
  }
  updateBrowseMode();
  window.scrollTo(0, 0);
  refresh();
}

for (const link of document.querySelectorAll('nav button')) {
  link.addEventListener('click', () => navigate(link.dataset.page));
}
$('refresh').addEventListener('click', () => refresh());

async function refresh() {
  const id = ++refreshId;
  $('refresh').disabled = true;
  try {
    if (page === 'browse' && catalogMode) return await searchCatalog();
    const state = await api('/api/overview');
    if (id !== refreshId) return;
    overview = state;
    $('showCatalog').disabled = false;
    $('stats').textContent = state.memories + ' 条记忆 · ' + state.versions + ' 个版本';
    $('online').classList.add('connected');
    const conflicts = state.conflicts + state.open_sync_conflicts;
    $('badge').hidden = !conflicts;
    $('badge').textContent = conflicts;
    const scope = $('scope').value, actor = $('actor').value;
    $('scope').replaceChildren(option('全部作用域', ''));
    for (const s of state.scopes) {
      const entry = option(scopeLabel(s) + ' · ' + s.count, s.scope);
      entry.title = '活跃 ' + s.active_count + (s.aliases.length ? ' · 别名 ' + s.aliases.join('、') : '');
      $('scope').add(entry);
    }
    if (state.scopes.some(s => s.scope === scope)) $('scope').value = scope;
    $('actor').replaceChildren(option('全部来源', ''), ...state.actors.map(a => option(a, a)));
    if (state.actors.includes(actor)) $('actor').value = actor;
    $('mergeScope').disabled = state.scopes.length < 2 || !state.scopes.some(canMove);
    if (page === 'browse') {
      loadWakeup();
      return await search();
    }
    if (page === 'sync') {
      const [md, cloud, conflicts] = await Promise.allSettled([
        api('/api/conflicts'), api('/api/cloud/status'), api('/api/cloud/conflicts')
      ]);
      if (id !== refreshId) return;
      if (md.status === 'fulfilled') renderSync(md.value);
      else {
        $('syncSummary').textContent = '读取失败';
        $('pending').replaceChildren();
        $('conflicts').replaceChildren(el('p', 'error', md.reason.message));
      }
      $('cloudError').hidden = cloud.status === 'fulfilled';
      $('cloudInfo').hidden = !$('cloudError').hidden;
      if ($('cloudError').hidden) renderCloud(cloud.value);
      else $('cloudError').textContent = cloud.reason.message;
      if (conflicts.status === 'fulfilled') renderCloudConflicts(conflicts.value.items);
      else {
        $('cloudConflicts').hidden = false;
        $('cloudConflicts').replaceChildren(el('p', 'error', conflicts.reason.message));
      }
    } else {
      const data = await api('/api/platforms');
      if (id === refreshId) renderPlatforms(data.items);
    }
    return id === refreshId;
  } catch (error) {
    if (id !== refreshId) return;
    $('online').classList.remove('connected');
    $('stats').textContent = '加载失败，请刷新';
    if (page === 'sync') {
      $('conflicts').replaceChildren();
      $('cloudConflicts').replaceChildren();
      $('cloudInfo').hidden = true;
    }
    failure(error);
    return false;
  } finally {
    if (id === refreshId) $('refresh').disabled = false;
  }
}

function diff(text) {
  const pre = el('pre', 'diff');
  text.split('\n').forEach((line, i) => {
    let cls = '';
    if (i < 2 || line.startsWith('@@')) cls = 'hunk';
    else if (line.startsWith('+')) cls = 'added';
    else if (line.startsWith('-')) cls = 'removed';
    pre.append(el('span', cls, line || ' '));
  });
  return pre;
}

function date(value, full = false) {
  return new Date(value).toLocaleString('zh-CN', full
    ? {dateStyle: 'medium', timeStyle: 'short'} : {month: 'short', day: 'numeric'});
}

function pill(key) {
  return el('span', 'pill ' + key, kinds[key]);
}

function tags(item) {
  const row = el('div', 'row wrap');
  for (const tag of item.tags) row.append(el('span', 'tag', '#' + tag));
  return row;
}

function renderKinds() {
  const chips = Object.entries({'': '全部', ...kinds}).map(([key, label]) => {
    const chip = button(label, () => {
      kind = key;
      renderKinds();
      search();
    }, key);
    chip.setAttribute('aria-pressed', key === kind);
    return chip;
  });
  $('kinds').replaceChildren(...chips);
}

$('query').addEventListener('input', () => {
  $('clear').hidden = !$('query').value;
  ++searchId;
  clearTimeout(timer);
  timer = setTimeout(search, 250);
});
$('clear').addEventListener('click', () => {
  $('query').value = '';
  $('clear').hidden = true;
  $('query').focus();
  search();
});
for (const key of ['scope', 'actor', 'status']) $(key).addEventListener('change', search);
$('scope').addEventListener('change', loadWakeup);

const slots = {
  'portfolio.overview': '项目概况', 'portfolio.metrics': '实测指标', 'portfolio.highlights': '贡献亮点'
};
let wakeId = 0;

function scoped(path) {
  return path + ($('scope').value ? '?' + new URLSearchParams({scope: $('scope').value}) : '');
}

function locate(item) {
  $('wakeupCard').open = false;
  $('scope').value = item.scope;
  kind = $('query').value = $('actor').value = '';
  $('clear').hidden = true;
  $('status').value = 'active';
  renderKinds();
  loadWakeup();
  search({jumpMid: item.mid});
}

function wakeGroup(title, items) {
  const group = el('div', 'wake-group');
  group.append(el('h3', '', title));
  if (!items.length) group.append(el('small', '', '暂无记录'));
  for (const item of items) {
    const entry = button('', () => locate(item), 'wake-entry');
    const meta = item.scope + (item.visibility === 'private' ? ' · 仅自用' : '');
    entry.append(el('small', '', meta), el('strong', '', item.title), el('span', 'excerpt', item.body));
    group.append(entry);
  }
  return group;
}

async function loadWakeup() {
  const id = ++wakeId, scope = $('scope').value;
  const strip = $('handoffStrip'), content = $('wakeContent');
  strip.replaceChildren(el('small', '', '正在读取…'));
  content.replaceChildren();
  try {
    const data = await api(scoped('/api/wakeup'));
    if (id !== wakeId) return;
    strip.replaceChildren();
    for (const item of data.active_handoffs) {
      const chip = button('', event => {
        event.preventDefault();
        locate(item);
      }, 'handoff-chip');
      chip.title = item.scope + ' · ' + item.title;
      chip.append(el('span', 'ellipsis', chip.title));
      strip.append(chip);
    }
    if (!strip.childElementCount) strip.append(el('small', '', '暂无活跃交接'));
    const redlines = wakeGroup('⚠️ 已排除方案与硬红线', data.pinned_redlines);
    redlines.classList.add('redlines');
    const recent = el('div', 'wake-recent');
    recent.append(wakeGroup('近期决策', data.recent_decisions), wakeGroup('近期避坑', data.recent_pitfalls));
    const summary = el('div', 'wake-group');
    summary.append(el('h3', '', '成果证据摘要'));
    const evidence = Object.entries(data.portfolio_summary);
    for (const [name, available] of evidence) {
      summary.append(el('p', 'hint', name + ' · ' + available.map(slot => slots[slot]).join(' / ')));
    }
    if (!evidence.length) summary.append(el('small', '', '暂无成果证据'));
    content.append(redlines, wakeGroup('活跃交接', scope ? data.scope_handoffs : data.active_handoffs),
      recent, summary);
    $('playbook').replaceChildren(option('不附加工作流', ''),
      ...data.available_playbooks.map(name => option(name, name)));
  } catch (error) {
    if (id !== wakeId) return;
    strip.replaceChildren(el('small', 'danger', '交接读取失败'));
    content.replaceChildren(el('p', 'error', error.message));
  }
}

function scopeLabel(s) {
  return s.display_name ? s.display_name + '（' + s.scope + '）' : s.scope;
}

function canMove(s) {
  return s.count > 0 && s.scope !== 'global' && !s.scope.startsWith('domain:');
}

$('mergeScope').addEventListener('click', () => {
  const fields = el('div', 'fields merge-fields');
  function picker(label, scopes) {
    const field = el('label', '', label);
    const select = el('select');
    select.add(option('请选择作用域', ''));
    for (const s of scopes) select.add(option(scopeLabel(s), s.scope));
    select.addEventListener('change', preflight);
    field.append(select);
    fields.append(field);
    return select;
  }
  const sources = overview.scopes.filter(canMove);
  const source = picker('迁出所有记忆', sources);
  const target = picker('合并到', overview.scopes);
  if (sources.some(s => s.scope === $('scope').value)) source.value = $('scope').value;
  else if (sources.length === 1) source.value = sources[0].scope;
  const report = el('div');
  report.setAttribute('aria-live', 'polite');
  fields.append(report);
  let requestId = 0, approved;
  async function preflight() {
    const id = ++requestId;
    approved = null;
    $('submit').disabled = true;
    $('modalError').textContent = '';
    if (!source.value || !target.value || source.value === target.value) {
      report.replaceChildren(el('small', '', '选择两个不同的作用域后自动预检。'));
      return;
    }
    const pair = {source_scope: source.value, target_scope: target.value};
    report.replaceChildren(el('small', '', '正在检查槽位和 Markdown 视图…'));
    try {
      const data = await api('/api/scopes/merge', {...pair, preview: true});
      if (id !== requestId || !fields.isConnected || !$('modal').open) return;
      report.replaceChildren();
      if (!data.can_merge) {
        for (const c of data.conflicts) {
          const detail = c.code === 'SLOT_CONFLICT'
            ? kinds[c.kind] + ' · 槽位「' + c.slot + '」已占用\n源 ' + c.source_mid + '\n目标 ' + c.target_mid
            : c.message;
          report.append(el('p', 'error', detail));
        }
        return;
      }
      const binding = target.value === 'global' || target.value.startsWith('domain:')
        ? '清除原项目的本机绑定' : '更新本机映射';
      report.append(el('p', 'warning', '将迁移 ' + data.move_count + ' 条记忆及其视图，' +
        binding + '。原作用域将成为目标的别名。'));
      approved = pair;
      $('submit').disabled = false;
    } catch (error) {
      if (id !== requestId || !fields.isConnected || !$('modal').open) return;
      report.replaceChildren();
      failure(error, true);
    }
  }
  showDialog('合并作用域', fields, '确认合并', async () => {
    if (!approved) return false;
    source.disabled = target.disabled = true;
    try {
      const result = await api('/api/scopes/merge', {...approved, preview: false});
      $('scope').value = result.target_scope;
      const pending = result.sync.errors.length || result.sync.pending || result.sync.new_conflicts;
      toast(pending ? '作用域已合并，请检查 Markdown 同步。' : '已合并 ' + result.move_count + ' 条记忆', !!pending);
      await refresh();
    } finally {
      source.disabled = target.disabled = false;
    }
  });
  preflight();
});

async function search({jumpMid} = {}) {
  clearTimeout(timer);
  if (!overview || page !== 'browse') return;
  const id = ++searchId;
  const params = new URLSearchParams({query: $('query').value, limit: 100, status: $('status').value});
  if ($('actor').value) params.set('actor', $('actor').value);
  if ($('scope').value) params.set('scope', $('scope').value);
  if (kind) params.set('kind', kind);
  try {
    const {items, total_matched: count} = await api('/api/memories?' + params);
    if (id !== searchId || page !== 'browse') return;
    // 置顶条目或交接可能早于浏览列表的前 100 条。
    let history;
    if (jumpMid && !items.some(item => item.mid === jumpMid)) {
      history = await api('/api/memories/' + jumpMid + '/timeline');
      if (id !== searchId || page !== 'browse') return;
      const current = history.items[0];
      if (current.scope !== $('scope').value || current.archived_at ||
          (current.expires_at && new Date(current.expires_at) <= new Date())) {
        throw new Error('条目已变更，请刷新后重新定位。');
      }
      items.unshift(current);
    }
    $('count').textContent = (count > items.length ? '显示 ' + items.length + ' 条，' : '') + '共 ' + count + ' 条';
    $('list').replaceChildren();
    $('reader').replaceChildren();
    $('empty').hidden = !!items.length;
    $('results').hidden = !items.length;
    if (!items.length) {
      const fresh = !overview.memories;
      $('emptyTitle').textContent = fresh ? '从第一条记忆开始' : '没有找到符合条件的记忆';
      $('emptyHint').textContent = fresh
        ? '先接入一个智能体，或通过命令行记录一条记忆。完成后点击刷新，即可在这里查看正文和版本变化。'
        : '可以更换关键词、切换作用域，或查看已过期的记忆。';
      $('emptyAction').textContent = fresh ? '查看平台接入' : '重置筛选';
      $('emptyAction').onclick = () => {
        if (fresh) return navigate('platforms');
        kind = $('query').value = $('scope').value = '';
        $('clear').hidden = true;
        $('actor').value = '';
        $('status').value = 'active';
        renderKinds();
        loadWakeup();
        search();
      };
      return true;
    }
    for (const item of items) {
      const tile = button('', () => read(item, true), 'tile');
      tile.dataset.mid = item.mid;
      const meta = el('span', 'row');
      meta.append(pill(item.kind), el('small', 'ellipsis', item.scope),
                  el('time', 'push', date(item.created_at)));
      tile.append(meta, el('strong', 'ellipsis', item.title), el('span', 'excerpt', item.body), badges(item, true));
      $('list').append(tile);
    }
    read(items.find(item => item.mid === (jumpMid || selected)) || items[0], !!jumpMid, history);
    if (jumpMid && !matchMedia('(max-width: 760px)').matches) {
      $('list').querySelector('[aria-pressed=true]')?.scrollIntoView({block: 'nearest'});
    }
    return true;
  } catch (error) {
    if (id === searchId) failure(error);
  }
}

function badges(item, compact = false) {
  const row = el('span', 'row wrap badges');
  if (item.pinned) row.append(el('span', 'pill handoff', '硬红线置顶'));
  row.append(el('span', 'tag', item.visibility === 'private' ? '仅自用' : '公开'));
  if (item.archived_at) row.append(el('span', 'pill pitfall', '已归档'));
  const version = el('code', '', 'vuid ' + (compact ? item.vuid.slice(0, 8) : item.vuid));
  version.title = item.vuid;
  row.append(version);
  return row;
}

function governance(item) {
  const actions = el('div', 'row wrap govern');
  const action = (label, route, body, message, cls = '') => button(label, async () => {
    for (const control of actions.children) control.disabled = true;
    try {
      const result = await api('/api/memories/' + item.mid + '/' + route, body);
      if (route === 'archive' && actions.isConnected) {
        $('status').value = result.archived_at ? 'archived' :
          item.expires_at && new Date(item.expires_at) <= new Date() ? 'with_expired' : 'active';
      }
      const pending = result.sync_status === 'pending';
      toast(message + (pending ? '，Markdown 目录待刷新' : ''), pending);
      await refresh();
    } catch (error) {
      failure(error);
    } finally {
      for (const control of actions.children) control.disabled = false;
    }
  }, cls);
  const privateOnly = item.visibility === 'private';
  actions.append(
    action('打开 Markdown', 'open-md', {}, '已请求打开 Markdown', 'primary'),
    action(item.pinned ? '取消置顶' : '置顶硬红线', 'pin', {pinned: !item.pinned},
      item.pinned ? '已取消置顶' : '已置顶硬红线'),
    action(privateOnly ? '切换公开' : '切换仅自用', 'visibility',
      {visibility: privateOnly ? 'shareable' : 'private'}, privateOnly ? '已设为公开' : '已设为仅自用'),
    action(item.archived_at ? '恢复' : '归档', 'archive', {archived: !item.archived_at},
      item.archived_at ? '已恢复记忆' : '已归档记忆')
  );
  if (!item.archived_at) actions.append(button('升格经验', () => promote(item)));
  return actions;
}

function promote(item) {
  const fields = el('div', 'fields merge-fields');
  const target = el('select');
  target.setAttribute('aria-label', '升格目标');
  target.append(option('global · 全局', 'global'), option('domain:playbook · 工作流', 'domain:playbook'),
    option('自定义 domain:*', 'custom'));
  const custom = el('input');
  custom.placeholder = 'domain:领域名';
  custom.setAttribute('aria-label', '自定义领域作用域');
  custom.hidden = true;
  target.onchange = () => {
    custom.hidden = target.value !== 'custom';
    custom.required = !custom.hidden;
    if (!custom.hidden) custom.focus();
  };
  fields.append(el('strong', '', item.title), target, custom,
    el('p', 'hint', '将新建一条经验并保留原记忆，继承原记忆提交时的 visibility（当前为 ' +
      item.visibility + '）。'), el('code', 'hint', 'vuid ' + item.vuid));
  showDialog('升格经验', fields, '确认升格', async () => {
    const scope = target.value === 'custom' ? custom.value.trim() : target.value;
    if (target.value === 'custom' && !/^domain:\s*\S/.test(scope)) throw new Error('请填写 domain:领域名');
    const result = await api('/api/memories/' + item.mid + '/promote', {
      target_scope: scope, expected_vuid: item.vuid
    });
    if (await refresh()) toast('已升格到 ' + scope + ' · ' + result.visibility +
      (result.sync_status === 'pending' ? ' · Markdown 待同步' : ''));
  });
}

async function read(item, jump = false, timeline) {
  const id = ++readerId;
  selected = item.mid;
  for (const tile of $('list').children) tile.setAttribute('aria-pressed', tile.dataset.mid === selected);
  const panel = $('reader');
  const head = el('div', 'row wrap');
  const copy = button('复制 Markdown 路径', () => copyText(item.md_abs_path), 'plain push', 'copy');
  copy.title = item.md_abs_path;
  head.append(pill(item.kind), el('small', '', item.scope), copy);
  const meta = el('div', 'meta');
  meta.append(el('span', '', item.actor), el('time', '', date(item.created_at, true)),
              el('span', '', '第 ' + item.rev + ' 版'), el('span', '', '权重 ' + item.importance));
  if (item.slot) meta.append(el('span', '', '槽位 ' + item.slot));
  if (item.expires_at) {
    const expired = new Date(item.expires_at) <= new Date();
    meta.append(el('span', expired ? 'danger' : '', (expired ? '已过期 ' : '有效至 ') + date(item.expires_at, true)));
  }
  const history = el('div', 'history');
  const title = el('h3', 'row');
  title.append(icon('history'), '版本时间线');
  history.append(title);
  panel.replaceChildren(head, el('h2', '', item.title), meta, badges(item), governance(item),
    el('p', 'hint', '仅自用限制对外出站。私有快照仍会备份，本机接入的云端模型也可能读取。'),
    el('div', 'body', item.body), tags(item), history);
  panel.scrollTop = 0;
  if (jump && matchMedia('(max-width: 760px)').matches) panel.scrollIntoView();
  try {
    const {items} = timeline || await api('/api/memories/' + selected + '/timeline');
    if (id !== readerId) return;
    if (items[0].vid !== item.vid || items[0].vuid !== item.vuid) {
      history.append(el('p', 'warning', '这条记忆已更新，刷新后可查看最新内容。'));
    }
    for (const [index, version] of items.entries()) {
      const row = el('details');
      const summary = el('summary', 'row wrap');
      summary.append('第 ' + version.rev + ' 版', el('small', '', version.actor),
                     el('small', '', date(version.created_at, true)));
      row.append(summary);
      row.append(el('code', 'hint', 'vuid ' + version.vuid));
      if (version.reason) row.append(el('p', 'hint', version.reason));
      if (version.diff) row.append(diff(version.diff));
      else if (version.rev === 1) row.append(el('p', 'hint', '初始版本'), el('div', 'body', version.body));
      else row.append(el('p', 'hint', index + 1 === items.length ? '仅显示最近 1,000 版' : '正文与字段未变化'));
      row.open = index === 0 && !!version.diff;
      history.append(row);
    }
  } catch (error) {
    if (id === readerId) failure(error);
  }
}

for (const dialog of document.querySelectorAll('dialog.tool')) {
  const close = dialog.querySelector('[data-close]');
  close.onclick = () => dialog.close();
  dialog.oncancel = event => { if (close.disabled) event.preventDefault(); };
  dialog.onclose = () => { if (!dialog.open) invalidateTool(dialog.id); };
}

let toolRequestId = 0;
const toolRequests = new Map();
function toolRequest(dialogId, channel = dialogId) {
  const id = ++toolRequestId, scope = $('scope').value;
  toolRequests.set(channel, id);
  return () => toolRequests.get(channel) === id && $(dialogId).open && $('scope').value === scope;
}

function invalidateTool(id) {
  toolRequests.delete(id);
  if (id === 'packDialog') toolRequests.delete('card');
  if (id === 'sourcesDialog') toolRequests.delete('sourceList');
  if (id === 'inboxDialog') toolRequests.delete('inboxHistory');
  if (id === 'feedbackDialog') {
    ++importId;
    $('distill').disabled = false;
  }
}

function openTool(id) {
  // close 事件可能在快速重开后才送达。
  invalidateTool(id);
  const dialog = $(id);
  const scope = dialog.querySelector('.tool-scope');
  if (scope) scope.textContent = $('scope').value ||
    (id === 'packDialog' ? '全部项目 · global 和工作流单独选择' : '全部作用域');
  dialog.showModal();
  dialog.scrollTop = 0;
}

function packStats(data) {
  const hits = Object.entries(data.redactions).map(([label, count]) => label + ' ' + count);
  return '已排除 private ' + data.excluded_private_count + ' 条 · 脱敏 ' +
    (hits.join('、') || '0 处') + (data.truncated ? ' · 内容已截断' : '');
}

function report(node, text, error = false) {
  node.className = error ? 'error' : 'hint';
  node.textContent = text;
}

async function loadCard(copy = false) {
  const current = toolRequest('packDialog', 'card');
  const state = $('cardState');
  $('copyCard').disabled = true;
  report(state, '正在读取…');
  try {
    const card = await api('/api/user-card');
    if (!current()) return;
    if (!card.items.length) {
      report(state, card.excluded_private ? 'private · 已排除' : '尚未设置 global / user_card');
      return;
    }
    report(state, 'shareable · ' + packStats(card));
    $('copyCard').disabled = false;
    if (copy && current()) await copyText(card.markdown, state, current);
  } catch (error) {
    if (current()) report(state, error.message, true);
  }
}

function choosePreset(preset) {
  for (const tab of $('presets').children) {
    tab.setAttribute('aria-pressed', tab.dataset.preset === preset);
  }
  $('packGlobal').checked = $('packCard').checked = preset === 'coding';
  $('packPortfolio').checked = false;
  $('playbook').value = '';
  loadPack();
}

function packOptions() {
  const options = {
    preset: $('presets').querySelector('[aria-pressed=true]').dataset.preset,
    include_global: $('packGlobal').checked, include_user_card: $('packCard').checked,
    include_portfolio: $('packPortfolio').checked
  };
  if ($('scope').value) options.scope = $('scope').value;
  if ($('playbook').value) options.playbooks = [$('playbook').value];
  return options;
}

async function loadPack(copy = false) {
  const current = toolRequest('packDialog'), stats = $('packStats'), preview = $('packText');
  const previous = preview.textContent;
  $('copyPack').disabled = $('airdrop').disabled = true;
  $('dropResult').textContent = '';
  preview.textContent = '';
  report(stats, '正在生成预览…');
  try {
    const {playbooks = [], ...options} = packOptions();
    const query = new URLSearchParams(options);
    for (const name of playbooks) query.append('playbook', name);
    const pack = await api('/api/context-pack?' + query);
    if (!current()) return;
    preview.textContent = pack.markdown;
    preview.scrollTop = 0;
    report(stats, packStats(pack));
    $('copyPack').disabled = $('airdrop').disabled = false;
    // 复制前按实时可见性重新生成，内容变化时等待用户核对。
    if (copy && previous === pack.markdown && current()) await copyText(pack.markdown, stats, current);
    else if (copy) report(stats, '内容有变化，请核对后再复制。' + packStats(pack), true);
  } catch (error) {
    if (current()) report(stats, error.message, true);
  }
}

$('openPack').onclick = () => {
  openTool('packDialog');
  $('targetDir').value = '';
  choosePreset('coding');
  loadCard();
};
$('copyCard').onclick = () => loadCard(true);
$('copyPack').onclick = () => loadPack(true);
for (const tab of $('presets').children) tab.onclick = () => choosePreset(tab.dataset.preset);
$('packOptions').onchange = () => loadPack();
$('targetDir').oninput = () => $('dropResult').replaceChildren();
$('airdrop').onclick = async () => {
  const target = $('targetDir').value.trim(), result = $('dropResult');
  if (!target) return report(result, '请填写目标目录的绝对路径。', true);
  const options = packOptions();
  const controls = $('packDialog').querySelectorAll('button:not(#copyCard), input, select');
  for (const control of controls) control.disabled = true;
  report(result, '正在写入简报…');
  try {
    const drop = await api('/api/brief/airdrop', {...options, target_dir: target});
    report(result, '已写入 ' + drop.path + (drop.git_exclude_updated ? ' · 已更新 Git 本地排除规则' : '') +
      ' · ' + packStats(drop));
  } catch (error) {
    report(result, error.message, true);
  } finally {
    for (const control of controls) control.disabled = false;
  }
};

async function loadPortfolio(copy = false) {
  const current = toolRequest('portfolioDialog');
  const ledger = $('ledger'), stats = $('portfolioStats');
  $('copyPortfolio').disabled = true;
  ledger.replaceChildren();
  report(stats, '正在汇总…');
  try {
    const pack = await api(scoped('/api/portfolio'));
    if (!current()) return;
    report(stats, packStats(pack));
    const scopes = new Map();
    for (const item of pack.items) {
      if (!scopes.has(item.scope_key)) scopes.set(item.scope_key, []);
      scopes.get(item.scope_key).push(item);
    }
    for (const items of scopes.values()) {
      const group = el('article', 'ledger-group');
      group.append(el('h3', '', items[0].scope));
      for (const [slot, label] of Object.entries(slots)) {
        const section = el('div');
        section.append(el('strong', '', label), el('code', 'tag', slot));
        const records = items.filter(row => row.slot === slot);
        if (!records.length) section.append(el('p', 'hint', '暂无可分享证据'));
        for (const item of records) {
          section.append(el('p', 'hint', item.title + ' · ' + item.actor + ' · ' + date(item.created_at, true)),
            el('div', 'body', item.body));
        }
        group.append(section);
      }
      ledger.append(group);
    }
    if (!pack.items.length) {
      ledger.append(el('p', 'hint', '暂无可分享成果。可在项目中记录 ' + Object.keys(slots).join('、') + '。'));
      return;
    }
    $('copyPortfolio').disabled = false;
    if (copy && current()) await copyText(pack.markdown, stats, current);
  } catch (error) {
    if (current()) report(stats, error.message, true);
  }
}

$('openPortfolio').onclick = () => {
  openTool('portfolioDialog');
  loadPortfolio();
};
$('copyPortfolio').onclick = () => loadPortfolio(true);

$('distill').onclick = async () => {
  const current = toolRequest('feedbackDialog');
  const stats = $('distillStats');
  $('distill').disabled = true;
  $('distillResult').hidden = false;
  $('distillText').textContent = '';
  report(stats, '正在生成待提纯包…');
  try {
    const pack = await api(scoped('/api/export/distill'));
    if (!current()) return;
    $('distillText').textContent = pack.markdown;
    report(stats, packStats(pack));
    if (current()) await copyText(pack.markdown, stats, current);
  } catch (error) {
    if (current()) report(stats, error.message, true);
  } finally {
    if (current()) $('distill').disabled = false;
  }
};

let importId = 0;
function clearPreview() {
  ++importId;
  $('importRows').replaceChildren();
  $('importStatus').replaceChildren();
  $('applyImport').disabled = true;
  $('applyImport').onclick = null;
  $('previewImport').disabled = !$('importText').value.trim();
}

$('openFeedback').onclick = () => {
  clearPreview();
  $('distillResult').hidden = true;
  openTool('feedbackDialog');
};
$('importText').oninput = clearPreview;

function importRow(entry, index) {
  const {item, ok, error, current_vuid, effective_visibility} = entry;
  const row = el('article', 'import-row'), label = el('label', 'row wrap');
  const check = el('input');
  check.type = 'checkbox';
  check.disabled = !ok;
  label.append(check, el('strong', '', (index + 1) + '. ' + entry.action),
    el('span', 'pill ' + (ok ? 'decision' : 'handoff'), ok ? '校验通过' : error.code));
  const title = typeof item.title === 'string' ? item.title : entry.current_title;
  row.append(label, el('p', '', title || '未提供标题'),
    el('small', '', '当前 vuid ' + (current_vuid || '—') + ' · 生效可见性 ' + (effective_visibility || '—')));
  if (error) row.append(el('p', 'danger', error.message));
  const notes = [...entry.warnings];
  if (item.archive_source === true) notes.push('升格成功后将归档源记忆');
  if (item.force === true) notes.push('已指定强制新增，请确认近似条目');
  for (const candidate of entry.candidates) notes.push('近似条目 ' + candidate.title + ' · ' + candidate.mid);
  if (notes.length) row.append(el('p', 'warning', notes.join('\n')));
  row.append(el('pre', 'snippet', JSON.stringify(item, null, 2)));
  $('importRows').append(row);
  const proposal = {...item};
  if (ok && current_vuid) {
    proposal.expected_vuid = current_vuid;
    if ((item.action === 'supersede' || item.action === 'handoff') &&
        (entry.current_visibility === 'private' || effective_visibility === 'private')) {
      proposal.expected_visibility = 'private';
      proposal.visibility = 'private';
    }
  }
  return {check, proposal, index};
}

$('previewImport').onclick = async () => {
  clearPreview();
  const id = importId;
  $('previewImport').disabled = true;
  report($('importStatus'), '正在校验…');
  try {
    const data = await api('/api/import/preview', {text: $('importText').value});
    if (id !== importId || !$('feedbackDialog').open) return;
    const rows = data.items.map(importRow);
    function update() {
      const selected = rows.filter(row => row.check.checked);
      $('applyImport').disabled = !selected.length;
      $('applyImport').onclick = () => applySelection(selected);
      report($('importStatus'), '已勾选 ' + selected.length + ' / ' + rows.length + ' 条');
    }
    for (const row of rows) row.check.onchange = update;
    update();
  } catch (error) {
    if (id === importId) report($('importStatus'), error.message, true);
  } finally {
    if (id === importId) $('previewImport').disabled = false;
  }
};

async function applySelection(selected) {
  const status = $('importStatus'), close = $('feedbackDialog').querySelector('[data-close]');
  $('applyImport').disabled = $('previewImport').disabled = $('importText').disabled = close.disabled = true;
  $('applyImport').onclick = null;
  for (const check of $('importRows').querySelectorAll('input')) check.disabled = true;
  report(status, '正在逐条入库…');
  try {
    let data;
    try {
      data = await api('/api/import/apply', {items: selected.map(row => row.proposal)});
    } catch (error) {
      if (!error.data?.results) throw error;
      data = error.data;
    }
    const results = data.results.map((result, i) => {
      const row = el('article', 'import-row');
      row.append(el('strong', '', (selected[i].index + 1) + '. ' + result.action));
      if (result.ok) {
        row.append(el('p', '', '已入库 · ' + result.visibility +
          (result.sync_status === 'pending' ? ' · Markdown 待同步' : '')),
          el('code', 'hint', 'mid ' + result.mid + ' · vuid ' + result.vuid));
      } else {
        row.append(el('p', 'danger', result.error.code + ' · ' + result.error.message));
      }
      return row;
    });
    $('importRows').replaceChildren(...results);
    const failed = data.results.length - data.applied;
    report(status, '已入库 ' + data.applied + ' 条' +
      (failed ? '，失败 ' + failed + ' 条。请重读并只重试失败项。' : '。'), !!failed);
    if (data.applied) await refresh();
  } catch (error) {
    report(status, error.message + '。请先核对入库情况再重新预览。', true);
  } finally {
    $('previewImport').disabled = $('importText').disabled = close.disabled = false;
  }
}

const sourceTypes = new Map();
for (const entry of $('catalogType').options) {
  if (entry.value) {
    sourceTypes.set(entry.value, entry.textContent);
    $('sourceType').add(entry.cloneNode(true));
  }
}

function previewCatalog(item, tile, jump = false) {
  for (const node of $('catalogList').children) node.setAttribute('aria-pressed', node === tile);
  const panel = $('catalogPreview'), header = el('div', 'row wrap');
  header.append(el('span', 'pill decision', sourceTypes.get(item.source_type)),
    button('复制路径', () => copyText(item.path), 'plain push', 'copy'));
  const fields = el('dl', 'catalog-fields');
  const remote = item.source_type === 'zotero' && item.path.startsWith('http://');
  const details = [
    ['完整路径', item.path],
    ['修改时间', remote ? '本机 API 未提供' : date(item.mtime_ns / 1e6, true)],
    ['文件大小', remote ? '不适用' : item.file_size.toLocaleString('zh-CN') + ' 字节'],
    ...Object.entries(item.metadata)
  ];
  for (const [name, value] of details) fields.append(el('dt', '', name), el('dd', '', value));
  panel.replaceChildren(header, el('h2', '', item.title), fields, el('h3', 'drop', '摘录'),
    el('p', 'body', item.summary || '暂无摘录'));
  panel.scrollTop = 0;
  if (jump && matchMedia('(max-width: 760px)').matches) panel.scrollIntoView();
}

async function searchCatalog() {
  clearTimeout(catalogTimer);
  if ($('catalog').hidden) return;
  const id = ++catalogId, list = $('catalogList');
  const params = new URLSearchParams({q: $('catalogQuery').value, limit: 100});
  if ($('catalogType').value) params.set('source_type', $('catalogType').value);
  $('catalogCount').textContent = '正在查询…';
  try {
    const {items} = await api('/api/catalog/search?' + params);
    if (id !== catalogId) return;
    $('catalogCount').textContent = '显示 ' + items.length + ' 条' + (items.length === 100 ? '（最多 100 条）' : '');
    $('catalogEmpty').hidden = !!items.length;
    $('catalogResults').hidden = !items.length;
    $('catalogPreview').replaceChildren();
    list.replaceChildren(...items.map(item => {
      const tile = button('', () => previewCatalog(item, tile, true), 'tile');
      tile.append(el('span', 'pill decision', sourceTypes.get(item.source_type)),
        el('strong', 'ellipsis', item.title), el('span', 'excerpt', item.summary || item.path));
      return tile;
    }));
    list.scrollTop = 0;
    if (items.length) previewCatalog(items[0], list.firstElementChild);
    return true;
  } catch (error) {
    if (id !== catalogId) return;
    $('catalogResults').hidden = $('catalogEmpty').hidden = true;
    $('catalogCount').textContent = '查询失败';
    failure(error);
  }
}

$('catalogQuery').oninput = () => {
  ++catalogId;
  clearTimeout(catalogTimer);
  catalogTimer = setTimeout(searchCatalog, 250);
};
$('catalogType').onchange = searchCatalog;

async function scanCatalog(rebuild) {
  const id = ++scanId, status = $('scanReport');
  $('scanCatalog').disabled = $('rebuildCatalog').disabled = $('manageSources').disabled = true;
  report(status, rebuild ? '正在重建目录…' : '正在增量扫描…');
  try {
    const data = await api('/api/catalog/scan', {rebuild});
    if (id !== scanId) return;
    report(status, '已索引 ' + data.indexed + ' 条 · 跳过 ' + data.skipped + ' 个文件 · 清理 ' + data.removed + ' 个路径');
    if (data.warnings.length) {
      const warnings = el('details', 'warning');
      warnings.append(el('summary', '', data.warnings.length + ' 条扫描提示'));
      for (const text of data.warnings) warnings.append(el('p', '', text));
      status.append(warnings);
    }
    searchCatalog();
  } catch (error) {
    if (id === scanId) report(status, error.message, true);
  } finally {
    $('scanCatalog').disabled = $('rebuildCatalog').disabled = $('manageSources').disabled = false;
  }
}

$('scanCatalog').onclick = () => scanCatalog(false);
$('rebuildCatalog').onclick = () => showDialog(
  '重建本地资料目录',
  '将清空并重新扫描白名单资料。离线来源的旧索引也会清除，移动日志会保留。继续重建？',
  '确认重建',
  () => scanCatalog(true)
);

function setToolBusy(dialog, controls, busy) {
  $(controls).disabled = $(dialog).querySelector('[data-close]').disabled = busy;
}

async function loadSources(message = '') {
  const current = toolRequest('sourcesDialog', 'sourceList'), list = $('sourceList');
  report($('sourceStatus'), message);
  list.replaceChildren(el('small', '', '正在读取白名单…'));
  try {
    const {sources} = await api('/api/catalog/sources');
    if (!current()) return;
    list.replaceChildren(...sources.map(source => {
      const row = el('div', 'row'), info = el('div');
      info.append(el('strong', '', source.label), el('span', 'tag', sourceTypes.get(source.source_type)),
        el('p', 'hint', source.path || source.api_url));
      row.append(info, button('删除', () => showDialog(
        '删除目录来源',
        '移除「' + source.label + '」及其目录条目？原始文件会保留。',
        '确认删除',
        () => saveSource({}, source.id)
      ), 'danger push'));
      return row;
    }));
    if (!sources.length) list.append(el('small', '', '还没有白名单来源。'));
  } catch (error) {
    if (current()) list.replaceChildren(el('p', 'error', error.message));
  }
}

async function saveSource(body, id) {
  const current = toolRequest('sourcesDialog');
  setToolBusy('sourcesDialog', 'sourceControls', true);
  try {
    if (id) await api('/api/catalog/sources/' + encodeURIComponent(id), {}, 'DELETE');
    else await api('/api/catalog/sources', body);
  } catch (error) {
    if (current()) report($('sourceStatus'), error.message, true);
    return;
  } finally {
    if (current()) setToolBusy('sourcesDialog', 'sourceControls', false);
  }
  if (!current()) return;
  if (!id) $('sourceForm').reset();
  $('scanReport').replaceChildren();
  searchCatalog();
  loadSources(id ? '已移除来源和对应索引。' : '已添加。关闭弹窗后点「增量扫描」收录资料。');
}

$('manageSources').onclick = () => {
  setToolBusy('sourcesDialog', 'sourceControls', false);
  $('sourceForm').reset();
  openTool('sourcesDialog');
  loadSources();
};
$('sourceForm').onsubmit = event => {
  event.preventDefault();
  const location = $('sourceLocation').value.trim(), label = $('sourceLabel').value.trim();
  const body = {source_type: $('sourceType').value};
  if (/^https?:\/\//i.test(location)) body.api_url = location;
  else body.path = location;
  if (label) body.label = label;
  saveSource(body);
};

function suggestion(item) {
  const file = item.src_path.split(/[\\/]/).pop();
  const row = el('div', 'inbox-row'), label = el('label', 'row');
  const check = el('input'), destination = el('input'), policy = el('select');
  check.type = 'checkbox';
  check.disabled = !!(item.occupied || item.error || !item.sha256);
  label.append(check, el('strong', '', file), el('span', 'tag', item.category));
  row.append(label);
  const hints = [item.occupied && '文件被占用', item.error, item.conflict && '建议目录内已重名', item.target_warning];
  if (hints.some(Boolean)) row.append(el('small', 'danger', hints.filter(Boolean).join(' · ')));
  destination.value = item.suggested_dst_dir;
  destination.setAttribute('aria-label', file + ' 的目标目录');
  destination.spellcheck = false;
  policy.setAttribute('aria-label', file + ' 的重名策略');
  policy.append(option('重命名保留', 'rename'), option('跳过', 'skip'));
  const fields = el('div', 'row wrap');
  fields.append(destination, policy);
  row.append(fields);
  return {
    row, check, destination,
    move: () => ({
      confirmed: true, src_path: item.src_path, dst_dir: destination.value.trim(),
      expected_size: item.file_size, expected_mtime_ns: item.mtime_ns_text,
      expected_sha256: item.sha256, on_conflict: policy.value
    })
  };
}

function renderSuggestions(items) {
  const rows = items.map(suggestion), apply = $('applyInbox');
  $('inboxRows').replaceChildren(...rows.map(entry => entry.row));
  if (!rows.length) $('inboxRows').append(el('small', '', '桌面没有待整理的文件。'));
  const selected = () => rows.filter(entry => entry.check.checked && !entry.check.disabled);
  function update() {
    const checked = selected();
    const missing = checked.some(entry => !entry.destination.value.trim());
    apply.disabled = !checked.length || missing;
    report($('inboxStatus'), missing ? '请补全目标目录。' : '已勾选 ' + checked.length + ' / ' + rows.length + ' 项', missing);
  }
  $('inboxRows').oninput = update;
  update();
  apply.onclick = () => {
    const moves = selected().map(entry => entry.move());
    if (moves.length && !apply.disabled) writeInbox('/api/inbox/apply', {moves});
  };
}

function moveDetail(item) {
  const status = {pending: '移动待核对', moved: '已移动', skipped: '已跳过', failed: '移动失败',
    undoing: '撤销待核对', undone: '已撤销'};
  const line = el('div', 'move-detail');
  const path = item.status === 'undone' || (item.status === 'undoing' && item.restored_path)
    ? item.dst_path + ' → ' + item.restored_path : item.src_path + ' → ' + item.dst_path;
  line.append(el('span', 'tag', item.status === 'moved' && item.error ? '撤销失败' : status[item.status]), path);
  if (item.error) line.append(el('p', 'danger', item.error));
  return line;
}

function renderBatch(batchId, items) {
  const batch = el('div', 'move-batch'), details = el('details');
  const moved = items.filter(item => item.status === 'moved').length;
  const undone = items.filter(item => item.status === 'undone').length;
  const summary = date(items[0].created_at, true) + ' · ' + items.length + ' 项 · 已移动 ' + moved + ' · 已撤销 ' + undone;
  details.append(el('summary', '', summary), el('small', '', '批次 ' + batchId), ...items.map(moveDetail));
  batch.append(details);
  if (moved || items.some(item => item.status === 'pending' || item.status === 'undoing')) {
    const actions = el('div', 'row wrap end'), label = el('label'), rename = el('input');
    rename.type = 'checkbox';
    label.append(rename, ' 原位重名时改名恢复');
    actions.append(label, button('一键撤销', () => writeInbox('/api/inbox/undo', {
      batch_id: batchId, on_conflict: rename.checked ? 'rename' : 'error'
    }), '', 'history'));
    batch.append(actions);
  }
  return batch;
}

async function loadInboxHistory() {
  const current = toolRequest('inboxDialog', 'inboxHistory'), history = $('inboxHistory');
  history.replaceChildren(el('small', '', '正在读取移动记录…'));
  try {
    const {items} = await api('/api/inbox/history?limit=20');
    if (!current()) return;
    const batches = new Map();
    for (const item of items) {
      if (!batches.has(item.batch_id)) batches.set(item.batch_id, []);
      batches.get(item.batch_id).push(item);
    }
    history.replaceChildren(...Array.from(batches, ([id, rows]) => renderBatch(id, rows)));
    if (!items.length) history.append(el('small', '', '暂无移动记录。'));
  } catch (error) {
    if (current()) history.replaceChildren(el('p', 'error', error.message));
  }
}

async function refreshInbox() {
  const current = toolRequest('inboxDialog');
  $('applyInbox').disabled = true;
  $('applyInbox').onclick = $('inboxRows').oninput = null;
  $('inboxRows').replaceChildren();
  $('desktopPath').textContent = '正在读取…';
  report($('inboxStatus'), '正在检查桌面文件…');
  loadInboxHistory();
  try {
    const data = await api('/api/inbox/scan');
    if (!current()) return;
    $('desktopPath').textContent = data.desktop_dir;
    renderSuggestions(data.items);
  } catch (error) {
    if (!current()) return;
    $('desktopPath').textContent = '读取失败';
    report($('inboxStatus'), error.message, true);
  }
}

async function writeInbox(path, body) {
  const current = toolRequest('inboxDialog'), results = $('moveResults');
  toolRequests.delete('inboxHistory');
  setToolBusy('inboxDialog', 'inboxControls', true);
  results.replaceChildren(el('small', '', body.moves ? '正在移动…' : '正在撤销…'));
  try {
    const data = await api(path, body);
    if (!current()) return;
    const message = body.moves ? '已移动 ' + data.moved + ' · 已跳过 ' + data.skipped : '已撤销 ' + data.undone;
    results.replaceChildren(el('strong', data.failed ? 'danger' : '', message + ' · 失败 ' + data.failed),
      ...data.items.map(moveDetail));
  } catch (error) {
    if (!current()) return;
    const hint = error.status === 413 ? '请减少单次勾选数量。' : '请重新扫描并核对移动记录。';
    results.replaceChildren(el('p', 'error', error.message + '。' + hint));
    if (error.status === 413) {
      loadInboxHistory();
      return;
    }
  } finally {
    if (current()) setToolBusy('inboxDialog', 'inboxControls', false);
  }
  if (current()) refreshInbox();
}

$('openInbox').onclick = () => {
  setToolBusy('inboxDialog', 'inboxControls', false);
  $('moveResults').replaceChildren();
  openTool('inboxDialog');
  refreshInbox();
};
$('scanInbox').onclick = () => {
  $('moveResults').replaceChildren();
  refreshInbox();
};

let cloudState, cloudBusy = false;

function renderCloud(state) {
  cloudState = state;
  const age = $('backupAge');
  if (state.days_since_last_push === null) age.textContent = '本机尚未备份';
  else age.replaceChildren('距上次成功备份 ', el('b', '', state.days_since_last_push), ' 天');
  $('backupStatus').textContent = state.last_push ? state.message :
    state.cloud_dir ? '推送快照后，可在另一台设备拉取。' : '先选择私有云盘中的专用目录。';
  $('directory').textContent = state.cloud_dir || '尚未配置云盘目录';
  $('directory').title = state.cloud_dir || '';
  $('copyWarning').hidden = !state.warnings.length;
  $('copyWarning').textContent = '发现云盘冲突副本，已暂停拉取。请先核对并处理 ' + state.warnings.join('、');
  const select = $('remoteDevice');
  const previous = select.value;
  select.replaceChildren();
  for (const h of state.remote_heads) select.add(option('设备 ' + h.device_id.slice(0, 8), h.device_id));
  select.hidden = state.remote_heads.length < 2;
  if (state.remote_heads.some(h => h.device_id === previous)) select.value = previous;
  renderRemote();
}

function remoteHead() {
  return cloudState.remote_heads.find(h => h.device_id === $('remoteDevice').value);
}

function renderRemote() {
  const s = cloudState, remote = remoteHead();
  const flags = $('cloudState');
  const flag = (text, tone) => flags.append(el('span', 'pill ' + tone, text));
  flags.replaceChildren();
  if (!s.cloud_dir) flag('未配置', 'fact');
  else if (s.pending_push) flag('待续传', 'pitfall');
  else if (s.dirty) flag('待备份', 'pitfall');
  else flag('记忆无待备份变更', 'decision');
  if (remote?.diverged) flag('双机分叉', 'handoff');
  else if (remote?.needs_pull) flag('待拉取', 'fact');
  if (s.has_open_conflicts) flag('待裁决', 'handoff');
  $('remoteSummary').textContent = remote
    ? '设备 ' + remote.device_id.slice(0, 8) + ' · ' + date(remote.created_at, true) +
      (remote.needs_pull ? '' : ' · 已合入')
    : s.cloud_dir ? '暂未发现其他设备的快照' : '活跃数据库始终保存在本机';
  const warnings = [];
  if (s.has_open_conflicts) warnings.push('请先裁决本机冲突。仍可推送备份，对端暂不能拉取。');
  else if (s.pending_merge_parents) warnings.push('合并结果待推送，请生成包含两台设备历史的新快照。');
  if (remote?.has_open_conflicts) warnings.push('远端快照含未决冲突，请在对端处理后重新推送。');
  if (remote && !remote.compatible) warnings.push('两端数据库版本不一致，请先升级。');
  if (s.needs_head_repair) warnings.push('已从清单找回本机快照。重新保存目录可修复头指针。');
  $('cloudWarning').hidden = !warnings.length;
  $('cloudWarning').textContent = warnings.join(' ');
  $('cloudPush').disabled = cloudBusy || !s.cloud_dir;
  $('cloudPull').disabled = cloudBusy || !remote?.needs_pull || !remote.compatible ||
    remote.has_open_conflicts || s.has_open_conflicts || !!s.warnings.length;
}

$('remoteDevice').addEventListener('change', renderRemote);

function setCloudBusy(busy) {
  cloudBusy = busy;
  for (const control of $('cloudConflicts').querySelectorAll('.decisions button')) {
    control.disabled = cloudBusy;
  }
}

async function cloudWrite(path, body, message) {
  if (cloudBusy) return false;
  setCloudBusy(true);
  $('cloudCard').setAttribute('aria-busy', 'true');
  $('cloudPush').disabled = $('cloudPull').disabled = $('configureCloud').disabled = true;
  try {
    const result = await api('/api/cloud/' + path, body);
    $('report').hidden = true;
    const pending = result.sync?.errors?.length || result.sync?.pending || result.sync?.new_conflicts;
    if (await refresh()) toast(pending ? '数据库已更新，请检查 Markdown 待办或文件冲突。' :
      result.has_open_conflicts && path === 'pull' ? '拉取完成，请核对双机合并冲突。' :
      path === 'push' ? result.message : message, !!pending);
    return true;
  } finally {
    setCloudBusy(false);
    $('cloudCard').removeAttribute('aria-busy');
    $('configureCloud').disabled = false;
    if (cloudState) renderRemote();
  }
}

$('configureCloud').addEventListener('click', () => {
  const fields = el('div', 'fields merge-fields');
  const label = el('label', '', '私有云盘中的专用目录');
  const input = el('input');
  input.name = 'cloud_dir';
  input.value = cloudState?.cloud_dir || '';
  input.placeholder = '例如 G:\\我的云端硬盘\\MemHub';
  input.required = true;
  label.append(input);
  fields.append(label, el('small', '', '输入绝对路径。仅存放快照，请勿将整个项目或活跃数据库放进云盘。'));
  showDialog('配置云盘目录', fields, '保存目录', () =>
    cloudWrite('config', {cloud_dir: input.value.trim()}, '云盘目录已保存'));
});

$('cloudPush').addEventListener('click', () => {
  cloudWrite('push', {}, '快照已写入本地目录').catch(error => failure(error));
});
$('cloudPull').addEventListener('click', () => {
  const head = remoteHead();
  showDialog('拉取合并？', '来源设备 ' + head.device_id.slice(0, 8) + ' · ' + date(head.created_at, true) +
    '\n\n将先备份本机数据库，再合入所选快照并刷新 Markdown 视图。请先保存并同步手动编辑。', '拉取合并',
    () => cloudWrite('pull', {snapshot_id: head.snapshot_id, device_id: head.device_id}, '拉取完成'));
});

function mergeCloud(item, submit) {
  const fields = el('div', 'fields merge-fields');
  function field(name, text, type, value) {
    const label = el('label', '', text);
    const input = el(type);
    input.name = name;
    input.value = value;
    label.append(input);
    fields.append(label);
    return input;
  }
  let primary;
  if (item.entity_type === 'slot_collision') {
    primary = field('primary_mid', '保留为主记忆，另一条将归档', 'select', '');
    for (const [side, entry] of [['远端', item.remote], ['本地', item.local]]) {
      primary.add(option(side + ' · ' + entry.title, entry.mid));
    }
  }
  const title = field('title', '标题', 'input', item.remote.title);
  title.maxLength = 512;
  title.required = true;
  const body = field('body', '正文', 'textarea', item.remote.body);
  const labels = field('tags', '标签（英文逗号分隔）', 'input', item.remote.tags.join(', '));
  const review = el('div');
  fields.append(review);
  let expected = item.current_vuid;
  showDialog('合并内容', fields, '保存合并版', async () => {
    try {
      return await submit('merged', {
        title: title.value, body: body.value, tags: labels.value.split(',').map(t => t.trim()).filter(Boolean),
        primary_mid: primary?.value, expected_vuid: expected
      });
    } catch (error) {
      if (error.status !== 409) throw error;
      $('modalError').textContent = error.message + '。已保留了合并草稿，请核对后再提交。';
      const {items} = await api('/api/cloud/conflicts');
      const fresh = items.find(c => c.id === item.id && c.fingerprint === item.fingerprint);
      if (fresh && fresh.current_vuid !== expected) {
        expected = fresh.current_vuid;
        review.replaceChildren(el('h3', '', '最新主链 · ' + fresh.current.title),
          tags(fresh.current), el('div', 'body', fresh.current.body));
        $('submit').textContent = '已核对，保存合并版';
      }
      return false;
    }
  });
}

function renderCloudConflicts(items) {
  const panel = $('cloudConflicts');
  panel.hidden = !items.length;
  panel.replaceChildren();
  if (!items.length) return;
  panel.append(el('h2', '', '双机合并冲突（' + items.length + '）'));
  for (const item of items) {
    const slot = item.entity_type === 'slot_collision';
    const card = el('article', 'card');
    card.dataset.conflict = item.entity_type;
    const head = el('div', 'row wrap');
    head.append(el('span', 'pill ' + (slot ? 'pitfall' : 'handoff'), slot ? '槽位冲突' : '版本分叉'),
      el('strong', '', item.remote.scope + (item.remote.slot ? ' / ' + item.remote.slot : '')),
      el('small', 'push', date(item.created_at, true)));
    const compare = el('div', 'compare');
    for (const [name, tip] of [['远端', item.remote], ['本地', item.local]]) {
      const side = el('div');
      side.append(el('small', '', name + ' · 第 ' + tip.rev + ' 版 · ' + tip.actor + ' · ' +
        date(tip.created_at, true) + (tip.visibility === 'private' ? ' · 私有' : '')),
        el('h3', '', tip.title), tags(tip), el('div', 'body', tip.body));
      compare.append(side);
    }
    card.append(head, compare);
    if (item.db_advanced) {
      const current = item.current;
      card.append(el('p', 'warning', '冲突登记后主链已推进至第 ' + current.rev + ' 版，请先核对最新内容。'),
        el('h3', '', current.title), tags(current), el('div', 'body', current.body));
    }
    if (item.diff) {
      const changes = el('details');
      changes.append(el('summary', '', '逐行差异 · 远端 → 本地'), diff(item.diff));
      card.append(changes);
    }
    const submit = (resolution, extra = {}) => cloudWrite('conflicts/' + item.id + '/resolve',
      {resolution, fingerprint: item.fingerprint, expected_vuid: item.current_vuid, ...extra}, '冲突已裁决，请推送合并结果。');
    const actions = el('div', 'row wrap decisions');
    const choose = (text, action, hint, cls) => button(text, () => {
      showDialog(text + '？', hint, text, () => submit(action));
    }, cls);
    actions.append(
      choose('保留远端', 'keep_remote', slot ? '保留远端记忆，归档本地记忆。' : '保留远端主链，本地分支留在裁决记录中。'),
      choose('保留本地', 'keep_local', slot ? '归档远端记忆，启用本地记忆。' : '把本地内容作为新版本追加到主链。'),
      button('合并内容', () => mergeCloud(item, submit), 'primary'),
      choose('双方归档', 'archive_both', slot ? '归档两条记忆并释放槽位。' : '归档这条记忆，保留主链和分支记录。', 'danger push')
    );
    card.append(actions);
    panel.append(card);
  }
  setCloudBusy(cloudBusy);
}

function renderSync({items, pending}) {
  $('syncSummary').textContent = pending.length + ' 条待同步 · ' + items.length + ' 个冲突';
  $('views').textContent = overview.views_dir;
  $('pending').replaceChildren(el('summary', '', '待同步队列（' + pending.length + '）'));
  for (const item of pending) {
    const row = el('div', 'queue');
    row.append(pill(item.kind), item.scope, el('strong', '', item.title),
               el('small', 'push', 'v' + item.vid + ' · 失败 ' + item.failures + ' 次'));
    $('pending').append(row);
  }
  const conflicts = $('conflicts');
  conflicts.replaceChildren();
  if (!items.length) {
    const empty = el('div', 'card empty');
    empty.append(icon('sync-icon'), el('h2', '', '暂无未解决的冲突'),
                 el('p', '', '编辑 Markdown 后，可先检查同步，再决定是否应用。'));
    conflicts.append(empty);
  }
  for (const item of items) {
    const {memory, current, conflict, file_fields: file} = item;
    const card = el('article', 'card');
    const head = el('div', 'row wrap');
    head.append(pill(memory.kind), memory.scope, el('strong', '', conflict.reason),
                el('small', 'push', date(conflict.created_at, true)));
    card.append(head, el('p', 'hint', memory.md_rel_path));
    if (item.db_advanced) {
      card.append(el('p', 'warning', '冲突登记后，数据库已从 v' + conflict.db_vid + ' 更新至 v' +
        current.vid + '。采用文件将覆盖这期间的更改，请核对所有字段。'));
    }
    const compare = el('div', 'compare');
    for (const use of ['db', 'file']) {
      const db = use === 'db';
      const fields = db ? current : file;
      const label = db ? '采用数据库版本' : '采用文件版本';
      const side = el('div');
      side.append(el('small', '', db ? '数据库 · v' + current.vid + ' · ' + current.actor :
        'Markdown 快照 · ' + (item.base_vid ? '基线 v' + item.base_vid : '无基线')));
      if (fields) {
        side.append(el('h3', '', fields.title), tags(fields), el('div', 'body', fields.body));
      } else {
        side.append(el('p', 'error', item.file_parse_error), el('pre', 'body', item.file_text || '快照为空'));
      }
      const choose = button(label, () => {
        const explanation = db ? '当前数据库版本将写入 Markdown，替换冲突文件。' :
          '冻结的文件快照将覆盖数据库当前的标题、标签和正文，历史版本仍可追溯。';
        showDialog(label + '？', '「' + current.title + '」 · v' + current.vid + '\n\n' + explanation, label,
          async () => {
            await api('/api/conflicts/' + item.id + '/resolve', {use, expected_vid: current.vid});
            $('report').hidden = true;
            if (await refresh()) toast('冲突已解决');
          });
      });
      choose.disabled = !db && !item.can_use_file;
      side.append(choose);
      compare.append(side);
    }
    card.append(compare);
    if (item.diff) {
      const changes = el('details');
      changes.append(el('summary', '', '逐行差异 · 数据库 → Markdown'), diff(item.diff));
      card.append(changes);
    }
    conflicts.append(card);
  }
}

async function synchronize(check) {
  $('check').disabled = $('apply').disabled = true;
  try {
    const data = await api('/api/sync', {check});
    const metrics = el('div', 'metrics');
    for (const [key, label] of Object.entries({imported: '导入', exported: '导出', new_conflicts: '新增冲突',
      conflicts: '未解决', pending: '待同步', intents: '未完成发布'})) {
      const value = el('div');
      value.append(el('small', '', label), el('strong', '', data[key]));
      metrics.append(value);
    }
    const report = $('report');
    report.hidden = false;
    report.replaceChildren(el('h3', '', check ? '同步预览 · 未应用更改' : '同步报告'), metrics);
    if (check) report.append(el('p', 'hint', '导入、导出和新增冲突为预计值，其他数字为当前状态。'));
    for (const error of data.errors) report.append(el('p', 'error', error.item + ' · ' + error.message));
    if (!await refresh()) return;
    toast(data.errors.length ? '同步发现 ' + data.errors.length + ' 个错误，请查看报告。' :
      (check ? '检查完成' : '同步完成'), !!data.errors.length);
  } finally {
    $('check').disabled = $('apply').disabled = false;
  }
}

$('check').addEventListener('click', () => synchronize(true).catch(failure));
$('apply').addEventListener('click', () => showDialog('立即同步？',
  '将导入 Markdown 编辑并发布数据库更新。冲突的记忆会被冻结，等待你选择版本。', '立即同步',
  () => synchronize(false)));

function platformFields(item = {}) {
  const fields = el('div', 'fields');
  for (const [key, title, max] of [['id', '平台 ID', 48], ['name', '显示名称', 64], ['format', '默认模板'],
    ['server_name', 'MCP 服务名', 48], ['agent', '操作者', 64], ['notes', '接入说明', 500]]) {
    const label = el('label', '', title);
    const input = el(key === 'format' ? 'select' : key === 'notes' ? 'textarea' : 'input');
    input.name = key;
    if (max) input.maxLength = max;
    if (key === 'format') {
      for (const [value, text] of Object.entries(formats)) input.add(option(text, value));
    }
    input.value = item[key] ?? (key === 'format' ? 'mcp_json' : key === 'server_name' ? 'memhub' : '');
    if (key === 'id') {
      input.readOnly = !!item.id;
      input.placeholder = '如 my-agent';
    }
    if (key === 'agent') input.placeholder = '默认使用平台 ID';
    input.required = ['id', 'name', 'server_name'].includes(key);
    label.append(input);
    fields.append(label);
  }
  return fields;
}

async function savePlatform(form) {
  const data = Object.fromEntries(new FormData(form));
  if (!data.agent) data.agent = data.id;
  const saved = await api('/api/platforms', data);
  platformId = saved.id;
  if (await refresh()) toast('平台设置已保存');
}

let cards = [];
$('add').addEventListener('click', () => {
  showDialog('新增平台', platformFields(), '添加平台', async () => {
    const form = $('modalForm');
    const id = form.elements.namedItem('id').value;
    if (cards.some(item => item.id === id)) throw new Error('此平台 ID 已存在，请选择其他 ID。');
    await savePlatform(form);
  });
});

function renderPlatforms(items) {
  cards = items;
  const groups = $('groups');
  groups.replaceChildren();
  for (const builtin of [true, false]) {
    groups.append(el('h3', '', builtin ? '常用内置' : '预留 / 自定义'));
    for (const item of items.filter(p => (p.category === 'builtin') === builtin)) {
      const tile = button('', () => preview(item), 'tile');
      tile.dataset.id = item.id;
      const color = new Map([['codex', 'fact'], ['dsh', 'preference'], ['workbuddy', 'pitfall']]);
      const info = el('span');
      info.append(el('strong', '', item.name), el('small', '', formats[item.format]));
      tile.append(el('span', 'monogram ' + (color.get(item.id) || 'decision'), item.name[0].toUpperCase()), info);
      groups.append(tile);
    }
  }
  preview(items.find(p => p.id === platformId) || items[0]);
}

function preview(item) {
  platformId = item.id;
  for (const tile of $('groups').querySelectorAll('button')) {
    tile.setAttribute('aria-pressed', tile.dataset.id === item.id);
  }
  const head = el('div', 'row wrap');
  head.append(el('h2', '', item.name), el('span', 'tag', item.id));
  if (item.customized) head.append(el('small', 'push', '已调整'));
  const tabs = el('div', 'row tabs');
  const code = el('pre', 'snippet');
  const status = el('p', 'hint');
  let format = item.format;
  const exported = item.exported_formats;

  function choose(fmt) {
    format = fmt;
    for (const tab of tabs.children) tab.setAttribute('aria-pressed', tab.dataset.fmt === fmt);
    code.textContent = item.previews[fmt];
    const extension = {mcp_json: '.json', mcp_toml: '.toml', cli: '.ps1'}[fmt];
    status.textContent = (exported[fmt] ? '已导出 · ' : '未导出 · ') + 'integrations/' + item.id + extension;
  }

  for (const [key, label] of Object.entries(formats)) {
    const tab = button(label, () => choose(key));
    tab.dataset.fmt = key;
    tabs.append(tab);
  }
  choose(format);
  const actions = el('div', 'row wrap actions');
  const send = button('导出到 integrations/', async () => {
    const fmt = format;
    send.disabled = true;
    try {
      const result = await api('/api/platforms/' + item.id + '/export', {format: fmt});
      exported[fmt] = true;
      if (fmt === item.format) item.exported.exists = true;
      choose(format);
      toast('已导出到 ' + result.path);
    } catch (error) {
      failure(error);
    } finally {
      send.disabled = false;
    }
  }, '', 'download');
  actions.append(button('一键复制配置', () => copyText(code.textContent), 'primary', 'copy'), send);

  const rules = el('details');
  rules.append(el('summary', '', '协作规则模板'), el('pre', 'snippet', item.rules_template),
    button('一键复制协作规则模板', () => copyText(item.rules_template), 'actions', 'copy'));

  const editing = el('details');
  const form = el('form');
  const save = el('button', 'primary', '保存设置');
  form.addEventListener('submit', async event => {
    event.preventDefault();
    save.disabled = true;
    try { await savePlatform(form); } catch (error) { failure(error); } finally { save.disabled = false; }
  });
  const controls = el('div', 'row wrap');
  controls.append(save);
  if (!item.builtin || item.customized) {
    const reset = item.builtin;
    const label = reset ? '恢复默认' : '删除平台';
    controls.append(button(label, () => {
      const message = reset ? '恢复「' + item.name + '」的内置设置？' : '从接入列表移除「' + item.name + '」？';
      showDialog(label, message + '\n已导出的文件将保留。', label, async () => {
        await api('/api/platforms/' + item.id + (reset ? '/reset' : ''), {}, reset ? 'POST' : 'DELETE');
        if (await refresh()) toast(reset ? '已恢复默认设置' : '平台已删除');
      });
    }, reset ? '' : 'danger'));
  }
  form.append(platformFields(item), controls);
  editing.append(el('summary', '', '调整平台设置'), form);
  $('preview').replaceChildren(head, el('p', 'hint', item.notes || '复制片段到对应客户端，或导出到项目目录。'),
    el('h3', 'actions', '接入配置'), tabs, code, actions, status, rules, editing);
}

renderKinds();
refresh();
