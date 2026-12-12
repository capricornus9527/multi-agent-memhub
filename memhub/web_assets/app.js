'use strict';

const lifecycle = document.documentElement.dataset.appMode === 'true'
  ? new EventSource('/api/lifecycle') : null;

const $ = id => document.getElementById(id);
const kinds = {fact: '事实', decision: '决策', preference: '偏好', pitfall: '避坑', handoff: '交接'};
const formats = {mcp_json: 'MCP JSON', mcp_toml: 'MCP TOML', cli: '通用 CLI'};
const pages = {browse: '记忆浏览', sync: '同步与冲突', platforms: '平台接入'};
let page = 'browse', overview, kind = '', selected, platformId;
let refreshId = 0, searchId = 0, readerId = 0, timer, toastTimer;

function el(tag, cls = '', text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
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
    const message = response.status === 403 ? '会话无效，请从启动地址重新打开管理台。' : result.error.message;
    throw Object.assign(new Error(message), {status: response.status, code: result.error.code});
  }
  return result.data;
}

function failure(error, inDialog = false) {
  const message = error instanceof TypeError ? '无法连接本地服务，请确认管理台已启动。' : error.message;
  if (inDialog && $('modal').open) $('modalError').textContent = message;
  else toast(message, true);
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('已复制到剪贴板');
  } catch {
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
  $('submit').textContent = label;
  $('modalForm').onsubmit = async event => {
    event.preventDefault();
    if ($('submit').disabled) return;
    $('cancel').disabled = $('submit').disabled = true;
    try {
      await action();
      modal.close();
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
  if ($('submit').disabled) event.preventDefault();
});

function navigate(next) {
  page = next;
  $('heading').textContent = pages[next];
  document.title = pages[next] + ' · MemHub';
  for (const link of document.querySelectorAll('nav button')) {
    const active = link.dataset.page === page;
    if (active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
    $(link.dataset.page).hidden = !active;
  }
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
    const state = await api('/api/overview');
    if (id !== refreshId) return;
    overview = state;
    $('stats').textContent = state.memories + ' 条记忆 · ' + state.versions + ' 个版本';
    $('online').classList.add('connected');
    $('badge').hidden = !state.conflicts;
    $('badge').textContent = state.conflicts;
    const scope = $('scope').value;
    $('scope').replaceChildren(new Option('全部作用域', ''));
    for (const s of state.scopes) $('scope').add(new Option(s.scope + ' · ' + s.count, s.scope));
    if (state.scopes.some(s => s.scope === scope)) $('scope').value = scope;
    if (page === 'browse') return await search();
    if (page === 'sync') {
      const data = await api('/api/conflicts');
      if (id === refreshId) renderSync(data);
    } else {
      const data = await api('/api/platforms');
      if (id === refreshId) renderPlatforms(data.items);
    }
    return id === refreshId;
  } catch (error) {
    if (id !== refreshId) return;
    $('online').classList.remove('connected');
    $('stats').textContent = '加载失败，请刷新';
    if (page === 'sync') $('conflicts').replaceChildren();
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
for (const key of ['scope', 'expired']) $(key).addEventListener('change', search);

async function search() {
  clearTimeout(timer);
  if (!overview || page !== 'browse') return;
  const id = ++searchId;
  const params = new URLSearchParams({query: $('query').value, limit: 100,
    include_expired: $('expired').checked ? 1 : 0});
  if ($('scope').value) params.set('scope', $('scope').value);
  if (kind) params.set('kind', kind);
  try {
    const {items, total_matched: count} = await api('/api/memories?' + params);
    if (id !== searchId || page !== 'browse') return;
    $('count').textContent = count > items.length ? '显示前 100 条，共 ' + count + ' 条' : '共 ' + count + ' 条';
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
        $('expired').checked = false;
        renderKinds();
        search();
      };
      return;
    }
    for (const item of items) {
      const tile = button('', () => read(item, true), 'tile');
      tile.dataset.mid = item.mid;
      const meta = el('span', 'row');
      meta.append(pill(item.kind), el('small', 'ellipsis', item.scope),
                  el('time', 'push', date(item.created_at)));
      tile.append(meta, el('strong', 'ellipsis', item.title), el('span', 'excerpt', item.body));
      $('list').append(tile);
    }
    read(items.find(item => item.mid === selected) || items[0]);
  } catch (error) {
    if (id === searchId) failure(error);
  }
}

async function read(item, jump = false) {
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
  panel.replaceChildren(head, el('h2', '', item.title), meta, el('div', 'body', item.body), tags(item), history);
  panel.scrollTop = 0;
  if (jump && matchMedia('(max-width: 760px)').matches) panel.scrollIntoView();
  try {
    const {items} = await api('/api/memories/' + selected + '/timeline');
    if (id !== readerId) return;
    if (items[0].vid !== item.vid) {
      history.append(el('p', 'warning', '这条记忆已更新，刷新后可查看最新内容。'));
    }
    for (const [index, version] of items.entries()) {
      const row = el('details');
      const summary = el('summary', 'row wrap');
      summary.append('第 ' + version.rev + ' 版', el('small', '', version.actor),
                     el('small', '', date(version.created_at, true)));
      row.append(summary);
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
      for (const [value, text] of Object.entries(formats)) input.add(new Option(text, value));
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
    tabs, code, actions, status, editing);
}

renderKinds();
refresh();
