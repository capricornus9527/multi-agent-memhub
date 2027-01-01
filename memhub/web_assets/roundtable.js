'use strict';

(function () {
  const bridge = window.MemHubBridge;
  const base = '/api/roundtable';
  const root = document.getElementById('tool-roundtable');
  const ui = {};
  const rosters = new Map();
  const drafts = new Map();
  const pendingWrites = new Map();
  const versionedActions = new Set(['cancel', 'skip', 'retry', 'ready_finalize', 'add_rounds', 'archive',
    'fallback_web', 'answer_gate', 'skip_gate']);
  const workWarning = '⚠️ 请确认桌面端当前为个人账号（避免团队/共享账号泄露讨论）';
  let avatars, appearance, seats, room, observer, controller, timer;
  let gateAdapters = [];
  let meetings = [];
  let active = false, archived = false, writing = false, listDue = 0;

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  function button(text, click, cls) {
    const node = el('button', cls || 'btn sm', text);
    node.type = 'button';
    node.onclick = click;
    return node;
  }

  function group(cls, ...children) {
    const box = el('div', cls);
    box.append(...children);
    return box;
  }

  function seat(id) {
    if (id === 'host') return null;
    const byId = s => s.seat_id === id;
    return (room && room.guests.find(byId)) || seats.find(byId) || {seat_id: id};
  }

  function identity(person, prefs = appearance) {
    if (!person) return {name: prefs.host_name, color: 'host', key: prefs.host_avatar};
    const id = person.seat_id;
    const info = avatars.seats.find(s => s.seat_id === id);
    if (!info) return {name: person.display_name || id, color: 'other'};
    return {name: person.display_name || prefs.seat_names[id] || info.default_name,
      color: info.color, key: prefs.seat_skins[id] || info.avatar_key, badge: info.default_name};
  }

  function name(id) {
    return identity(seat(id)).name;
  }

  function paint(face, person, prefs, hint) {
    const info = identity(person, prefs);
    const theme = prefs.avatar_style;
    let file = '';
    if (['storybook', 'sticker'].includes(theme) && info.key && /^[a-z0-9_]+$/.test(info.key)) {
      file = 'rt_avatars/' + theme + '_' + info.key + '.webp';
    }
    face.dataset.seat = info.color;
    face.dataset.avatarId = person ? person.seat_id : 'host';
    face.title = info.name + (hint ? ' · ' + hint : '');
    if (file) {
      if (face.dataset.file === file) {
        face.children[0].alt = face.title;
        return;
      }
      const img = el('img');
      img.alt = face.title;
      img.onerror = function () {
        if (face.children[0] !== img) return;
        face.dataset.file = '';
        face.replaceChildren(el('span', 'rt-monogram', Array.from(info.badge || info.name)[0]));
      };
      img.src = '/assets/' + file;
      face.replaceChildren(img);
    } else {
      face.replaceChildren(el('span', 'rt-monogram', Array.from(info.badge || info.name)[0]));
    }
    face.dataset.file = file;
  }

  function avatar(person, status, hint) {
    const face = el('span', 'rt-avatar');
    paint(face, person, appearance, hint);
    if (status) {
      face.dataset.state = status;
      face.append(el('span', 'rt-indicator', status === 'agreed' ? '✓' : ''));
    }
    return face;
  }

  function roster(people) {
    const row = group('rt-roster');
    people.forEach(person => row.append(avatar(person)));
    return row;
  }

  function phase(m) {
    const pauses = {manual: '已暂停', consensus: '全员自报一致', max_rounds: '已达轮次上限',
      need_host: '等待群主拍板', gate_failed: '轮末统筹未完成', empty_round: '本轮无人发言',
      ready_to_finalize: '等待收尾'};
    return pauses[m.pause_reason] || {active: '讨论中', finalized: '已定案', archived: '已归档'}[m.status];
  }

  function roundLabel(m) {
    return '第 ' + m.current_round + '/' + m.max_rounds + ' 轮';
  }

  function projectName(scope) {
    const project = bridge.getScopes().find(s => s.scope === scope);
    return (project && project.display_name) || scope || '未关联项目';
  }

  async function request(url, options) {
    const response = await fetch(url, options);
    const result = await response.json();
    if (!response.ok || !result.ok) {
      const error = result.error || {};
      const messages = {
        FORBIDDEN: '连接已过期，请重新打开管理台',
        PAYLOAD_TOO_LARGE: '内容太长了，请缩短后再试',
        INVALID_STATE: '圆桌状态已变化，请核对当前待办',
        VERSION_CONFLICT: '会议有新变化，正在刷新，请核对后重试',
        INVALID_ARGUMENT: '请检查填写的内容是否完整'
      };
      const message = messages[error.code] || '操作未完成，请稍后重试';
      const failure = new Error(error.code !== 'VERSION_CONFLICT' && /^[\u4e00-\u9fff，。、“”]+$/.test(error.message)
        ? error.message : message);
      failure.code = error.code;
      failure.rejected = !error.retryable && ['INVALID_ARGUMENT', 'INVALID_STATE', 'VERSION_CONFLICT',
        'IDEMPOTENCY_CONFLICT', 'NOT_FOUND', 'PAYLOAD_TOO_LARGE'].includes(error.code);
      throw failure;
    }
    return result.data;
  }

  function postJson(path, body) {
    return request(base + path, {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-MemHub-CSRF': bridge.getCsrf()},
      body: JSON.stringify(body)
    });
  }

  function actionRevision(m, body, task) {
    return JSON.stringify([body, m.current_round, m.max_rounds, m.status, m.pause_reason,
      m.generation_epoch, m.gate_questions_json, task && [task.kind, task.status, task.generation_epoch,
        task.attempt_no, task.prompt_rev]]);
  }

  // 仅业务状态变化才作废断线重放，单纯版本增长仍使用首次提交的版本。
  function pruneWrites(current) {
    pendingWrites.forEach((entry, key) => {
      if (entry.meeting !== current.id) return;
      const task = entry.taskId && current.tasks.find(t => t.task_id === entry.taskId);
      if ((entry.taskId && !task) || actionRevision(current.m, entry.body, task) !== entry.revision) {
        pendingWrites.delete(key);
      }
    });
  }

  async function write(path, body, done, feedback, revision, task) {
    if (writing) return;
    if (body.action) revision = actionRevision(room.m, body, task);
    const key = body.action ? path + '/' + body.action : path;
    const previous = pendingWrites.get(key);
    let submission = previous && previous.submission;
    if (!submission || previous.revision !== revision ||
        submission.forced_receipt !== body.forced_receipt) {
      submission = Object.assign({request_id: crypto.randomUUID()}, body);
      if (versionedActions.has(body.action)) submission.expected_state_version = room.version;
      pendingWrites.set(key, {submission, revision, body, meeting: body.action && room.id, taskId: task && task.task_id});
    }
    writing = true;
    root.setAttribute('aria-busy', 'true');
    try {
      const data = await postJson(path, submission);
      if (data.status !== 'needs_attribution') pendingWrites.delete(key);
      if (done) await done(data);
    } catch (err) {
      if (err.rejected) pendingWrites.delete(key);
      const message = err.code === 'VERSION_CONFLICT' && body.action === 'copied' ?
        '提示词已更新，请刷新后重新复制' : err.code === 'VERSION_CONFLICT' && path === '/meetings' ?
        '席位通道或共享背景已变化，请重新核对后建会' :
        /[\u4e00-\u9fff]/.test(err.message) ? err.message : '未能连接本机服务，请稍后重试';
      if (feedback) feedback.textContent = message;
      else bridge.showToast(message);
    } finally {
      writing = false;
      root.removeAttribute('aria-busy');
      restart();
    }
  }

  function mount() {
    ui.create = button('＋ 发起新圆桌', newMeeting, 'btn primary');
    ui.appearance = button('🎨 外观与昵称', editAppearance, 'btn sm rt-appearance-entry');
    ui.appearance.setAttribute('aria-haspopup', 'dialog');
    ui.create.disabled = true;
    ui.recent = button('活跃', () => filter(false), 'rt-filter');
    ui.past = button('归档', () => filter(true), 'rt-filter');
    ui.list = group('rt-list');
    ui.list.setAttribute('aria-label', '圆桌历史');
    const side = group('rt-side', ui.create, group('seg-group', ui.recent, ui.past), ui.list);
    ui.empty = group('rt-empty', el('small', '', '正在查看圆桌…'));
    ui.header = group('rt-head');
    ui.messages = group('rt-messages');
    ui.messages.setAttribute('role', 'log');
    ui.messages.setAttribute('aria-label', '圆桌发言');
    ui.tasks = group('rt-tasks');
    ui.health = group('rt-health');
    ui.health.setAttribute('role', 'status');
    ui.contextNotice = group('rt-notice');
    ui.contextNotice.setAttribute('role', 'status');
    ui.contextNotice.hidden = true;
    ui.clipboard = group('rt-clip');
    ui.clipboard.setAttribute('aria-label', '剪贴板接力');
    ui.flow = group('rt-flow', ui.messages, ui.tasks, ui.health, ui.contextNotice);
    ui.flow.tabIndex = 0;
    ui.more = button('↓ 有新消息', () => bottom(true), 'btn sm primary rt-more');
    ui.more.hidden = true;
    ui.flow.onscroll = trackPosition;
    ui.finish = group('rt-finish');
    ui.composer = composer();
    ui.chat = group('rt-chat', ui.header, group('rt-canvas', ui.flow, ui.more), ui.clipboard, ui.finish, ui.composer);
    ui.chat.hidden = true;
    root.append(side, ui.empty, ui.chat);
    observer = new IntersectionObserver(entries => {
      entries.forEach(entry => {
        if (entry.isIntersecting) loadRoster(entry.target);
      });
    }, {root: ui.list});
  }

  function filter(past) {
    if (past === archived) return;
    archived = past;
    selectRoom(filtered()[0]);
    restart();
  }

  function filtered() {
    return meetings.filter(m => (m.status === 'archived') === archived);
  }

  function selectRoom(item) {
    room = item && {id: item.meeting_id, after: 0, version: -1, follow: true, tasks: [],
      guests: [], votes: new Map(), messagesRound: 0};
    ui.chat.hidden = !room;
    ui.empty.hidden = !!room;
    ui.messages.replaceChildren();
    ui.tasks.replaceChildren();
    ui.health.replaceChildren();
    ui.contextNotice.hidden = true;
    ui.clipboard.replaceChildren();
    ui.clipboard.hidden = true;
    ui.header.replaceChildren(el('small', '', '正在同步发言…'));
    ui.more.hidden = ui.finish.hidden = ui.composer.hidden = true;
    ui.input.value = room && drafts.get(room.id) || '';
    inputChanged();
    if (!room && seats) {
      ui.empty.replaceChildren(ui.appearance, roster(seats), el('h2', '', archived ? '还没有归档的圆桌' : '想和大家聊点什么？'),
        el('p', '', archived ? '会议暂停或定案后，就可以把讨论记录收在这里。' : '选几位嘉宾，听听不同的想法，再一起敲定结论。'),
        archived ? button('查看活跃圆桌', () => filter(false)) : button('＋ 发起新圆桌', newMeeting, 'btn primary'));
      if (!archived && !meetings.length && bridge.copyRoundtableGuide) ui.empty.append(group('row wrap gap-xs',
        el('small', '', '刚下载默认暂无圆桌，首次配置可点右侧复制向导'),
        button('🎭 复制多 AI 圆桌配对向导', bridge.copyRoundtableGuide, 'btn ghost sm')));
    }
    renderHistory();
  }

  function renderHistory() {
    ui.recent.setAttribute('aria-pressed', String(!archived));
    ui.past.setAttribute('aria-pressed', String(archived));
    observer.disconnect();
    const cards = filtered().map(m => {
      const card = button('', () => {
        if (room && m.meeting_id === room.id) return;
        selectRoom(m);
        restart();
      }, 'rt-history');
      card.setAttribute('aria-pressed', String(!!room && m.meeting_id === room.id));
      const badge = el('span', 'rt-badge', phase(m));
      badge.dataset.status = m.status;
      const people = rosters.get(m.meeting_id);
      const preview = people ? roster(people) : el('small', '', '查看嘉宾…');
      card.title = m.title;
      card.append(el('strong', '', m.title), group('rt-meta', badge, el('small', '', roundLabel(m))), preview);
      if (!people && (!room || room.id !== m.meeting_id)) {
        preview.dataset.meeting = m.meeting_id;
        observer.observe(preview);
      }
      return card;
    });
    ui.list.replaceChildren(...cards);
  }

  // 列表没有嘉宾。仅为进入视野的卡片读名单，不保留其他会议的正文或项目背景。
  async function detail(id, signal) {
    const data = await request(base + '/detail?meeting_id=' + id + '&limit=1&max_chars=1', {signal});
    const m = data.meeting;
    rosters.set(id, JSON.parse(m.participants_snapshot_json));
    return {title: m.title, topic: m.topic, scope: m.scope, workspace_path: m.workspace_path,
      initiator: m.initiator, coordinator: m.coordinator, gate_seat: m.gate_seat,
      created_at: m.created_at, final_summary: m.final_summary};
  }

  async function loadRoster(node) {
    if (!visible() || !node.isConnected) return;
    observer.unobserve(node);
    const id = node.dataset.meeting;
    try {
      if (!rosters.has(id)) await detail(id, controller.signal);
      node.replaceWith(roster(rosters.get(id)));
    } catch (err) {
      if (err.name !== 'AbortError') node.textContent = '打开查看嘉宾';
    }
  }

  function visible() {
    return active && document.visibilityState === 'visible';
  }

  function restart() {
    clearTimeout(timer);
    if (controller) controller.abort();
    if (!visible()) return;
    if (!ui.list) mount();
    controller = new AbortController();
    sync(controller.signal);
  }

  async function sync(signal) {
    if (!visible() || signal.aborted) return;
    let delay = 3000;
    try {
      if (!seats) {
        const results = await Promise.all([fetch('/assets/rt_avatars.json', {signal}).then(r => r.json()),
          request(base + '/seats', {signal}), request(base + '/appearance', {signal})]);
        if (signal.aborted) return;
        avatars = results[0];
        appearance = results[2];
        ui.interject.textContent = appearance.host_name + '插话';
        seats = results[1].items.filter(s => s.enabled);
        gateAdapters = results[1].gate_adapters || [];
        ui.create.disabled = false;
      }
      if (Date.now() >= listDue) {
        const data = await request(base + '/meetings?limit=500', {signal});
        if (signal.aborted) return;
        meetings = data.items;
        if (!room || !filtered().some(m => m.meeting_id === room.id)) selectRoom(filtered()[0]);
        else renderHistory();
        listDue = Date.now() + (room ? 15000 : 3000);
      }
      if (room) {
        await poll(room, signal);
        if (signal.aborted) return;
        const busy = room.running.length || (room.m.status === 'active' && room.tasks.some(t => t.status === 'pending'));
        if (room.more) delay = 0;
        else if (room.online && busy) delay = 1200;
      }
    } catch (err) {
      if (signal.aborted) return;
      if (room && room.m) {
        room.online = false;
        renderHeader();
      } else {
        const retry = group('rt-meta', el('span', 'rt-sync rt-off', '本机服务断开'), button('重试', restart));
        (room ? ui.header : ui.empty).replaceChildren(retry);
      }
    } finally {
      if (visible() && !signal.aborted) timer = setTimeout(() => sync(signal), delay);
    }
  }

  function isThinking(task) {
    return task.status === 'running' || (['claude_review', 'round_gate'].includes(task.kind) && task.status === 'pending');
  }

  async function clipboardAction(body) {
    if (writing) return;
    writing = true;
    try {
      await postJson('/clipboard', body);
    } catch (err) {
      bridge.showToast(err.rejected ? err.message : '剪贴板接力未响应，请检查管理台');
    } finally {
      writing = false;
      restart();
    }
  }

  function renderClipboard(current, state, meeting) {
    const key = JSON.stringify([state, meeting.status, meeting.pause_reason]);
    if (current.clipboardKey === key) return;
    current.clipboardKey = key;
    ui.clipboard.hidden = !state || !canDiscuss(meeting);
    if (ui.clipboard.hidden) return;
    const here = state.enabled && state.meeting_id === current.id;
    const toggle = button(here ? '关闭接力' : '开启接力', () => {
      if (!here && !window.confirm('开启后会把网页提示词写入剪贴板，并自动提交回执匹配的回复。确定开启本场接力？')) return;
      return clipboardAction({enabled: !here, meeting_id: current.id});
    }, 'btn xs');
    toggle.disabled = !state.is_leader;
    toggle.setAttribute('aria-pressed', String(here));
    const hint = !state.is_leader ? '请在主管理台开启剪贴板接力' :
      state.enabled && !here ? '另一场圆桌正在接力，开启将切换至本场' : state.message;
    const status = el('span', 'rt-clip-hint', hint);
    status.setAttribute('role', 'status');
    const slot = here && state.seat_id ? ' · ' + name(state.seat_id) : '';
    ui.clipboard.dataset.warning = String(here && state.warning);
    const actions = group('rt-controls', toggle);
    if (here && state.active_task_id) {
      actions.prepend(button('重填剪贴板', () => clipboardAction({meeting_id: current.id, refill: true}), 'btn xs'));
    }
    ui.clipboard.replaceChildren(el('strong', '', '剪贴板接力' + slot), status, actions);
  }

  function renderHealth(current, health) {
    const key = health && JSON.stringify([health.task_id, health.status, health.message]);
    if (key !== current.waitKey) current.waitUntil = 0;
    const waiting = Date.now() < current.waitUntil;
    if (current.healthKey === key && current.waiting === waiting) return;
    current.healthKey = key;
    current.waiting = waiting;
    ui.health.replaceChildren();
    if (!health || waiting || !['offline', 'thinking_timeout'].includes(health.status)) return;
    const wait = button('继续等待', () => {
      current.waitKey = key;
      current.waitUntil = Date.now() + 40000;
      renderHealth(current, health);
    }, 'btn xs');
    ui.health.append(group('rt-notice rt-work-alert', el('strong', '', health.message), wait,
      button('本轮改网页搬运', () => taskAction(health, 'fallback_web'), 'btn xs primary'),
      button('本轮跳过', () => taskAction(health, 'skip'), 'btn xs')));
  }

  async function poll(current, signal) {
    const id = current.id;
    if (!current.info) {
      const info = await detail(id, signal);
      if (signal.aborted) return;
      current.info = info;
      current.guests = rosters.get(id);
    }
    const data = await request(base + '/poll?meeting_id=' + id + '&after_id=' + current.after +
      '&state_version=' + current.version, {signal});
    if (signal.aborted) return;
    const changed = current.version !== data.state_version;
    const first = current.version === -1;
    const connectionChanged = data.leader_online !== current.online;
    current.more = data.messages.length === 100;
    const notice = data.delivery_blocked ? '背景材料失效或已撤权，已停止投递。' : data.context_notice;
    ui.contextNotice.hidden = !notice;
    if (notice && ui.contextNotice.textContent !== notice) ui.contextNotice.textContent = notice;
    renderHealth(current, data.mcp_health);
    renderClipboard(current, data.clipboard_relay, changed ? data : current.m);
    if (!changed && !data.messages.length && !connectionChanged) return;
    if (changed) {
      if (['finalized', 'archived'].includes(data.status) && !current.info.final_summary) {
        current.info = await detail(id, signal);
        if (signal.aborted) return;
      }
      current.version = data.state_version;
      current.tasks = data.active_tasks;
      current.running = Array.from(new Set(current.tasks.filter(isThinking).map(t => t.seat_id)));
      current.m = Object.assign({}, current.info, data);
      pruneWrites(current);
      const card = meetings.find(m => m.meeting_id === id);
      if (card) {
        card.status = data.status;
        card.pause_reason = data.pause_reason;
        card.current_round = data.current_round;
        card.max_rounds = data.max_rounds;
      }
      if (data.status === 'archived') archived = true;
      renderHistory();
    }
    current.online = data.leader_online;
    if (first) {
      ui.messages.append(bubble({seat_id: 'host', full_text: current.info.topic, created_at: current.info.created_at},
        false));
    }
    data.messages.forEach(msg => {
      if (msg.round_no !== current.messagesRound) {
        current.messagesRound = msg.round_no;
        ui.messages.append(el('div', 'rt-round', '第 ' + msg.round_no + ' 轮'));
      }
      if (msg.msg_type === 'review') current.reviewRound = msg.round_no;
      if (msg.msg_type === 'speech') current.votes.set(msg.seat_id, msg);
      ui.messages.append(bubble(msg, !first));
      current.after = msg.msg_id;
    });
    renderHeader();
    renderTasks();
    renderFinish();
    if (current.follow) bottom(!first && data.messages.length > 0);
    else if (data.messages.length) ui.more.hidden = false;
  }

  function trackPosition() {
    if (!room || !ui.flow.clientHeight) return;
    room.follow = ui.flow.scrollHeight - ui.flow.scrollTop - ui.flow.clientHeight < 36;
    if (room.follow) ui.more.hidden = true;
  }

  function bottom(animate) {
    room.follow = true;
    ui.more.hidden = true;
    if (animate && ui.flow.scrollTo && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      ui.flow.scrollTo({top: ui.flow.scrollHeight, behavior: 'smooth'});
    } else ui.flow.scrollTop = ui.flow.scrollHeight;
  }

  function resume() {
    listDue = 0;
    restart();
  }

  document.addEventListener('visibilitychange', resume);
  window.MemHubRoundtable = {
    setActive(value) {
      active = value;
      resume();
    }
  };

  function renderHeader() {
    const m = room.m;
    const paused = m.status === 'paused';
    const editable = canDiscuss(m);
    const syncLabel = !room.online ? '本机服务断开' : paused ? '已暂停' : '实时同步中';
    const light = el('span', 'rt-sync' + (!room.online ? ' rt-off' : paused ? ' rt-paused' : ''), syncLabel);
    light.setAttribute('role', 'status');
    const title = el('h2', 'rt-title', m.title);
    title.title = m.title;
    const project = el('span', 'rt-project', projectName(m.scope));
    project.title = project.textContent;
    const guests = group('rt-guests');
    room.guests.forEach(person => {
      const id = person.seat_id;
      const task = room.tasks.find(t => t.seat_id === id && t.kind !== 'finalize');
      const vote = room.votes.get(id);
      if (room.online && room.running.includes(id)) guests.append(avatar(person, 'thinking', '正在思考'));
      else if (task && task.status === 'waiting_external') {
        guests.append(avatar(person, 'waiting', task.kind === 'web_relay' ? '等你转发或贴回回复' : '等待窗口回复'));
      } else if (vote && vote.consensus && vote.round_no === m.current_round && vote.msg_id > m.last_interject_msg_id) {
        guests.append(avatar(person, 'agreed', '已表示一致'));
      } else guests.append(avatar(person));
    });
    const controls = group('rt-controls');
    if (editable) {
      const toggle = button(paused ? '继续' : '暂停', () => action(paused ? 'resume' : 'pause'));
      if (['need_host', 'gate_failed'].includes(m.pause_reason)) {
        toggle.disabled = true;
        toggle.title = '请先处理本轮统筹';
      } else if (m.pause_reason === 'max_rounds' ||
                 (['consensus', 'empty_round'].includes(m.pause_reason) && m.current_round === m.max_rounds)) {
        toggle.disabled = true;
        toggle.title = '已到轮次上限';
      }
      const cancel = button('取消本轮', () => {
        if (window.confirm('要停止本轮还没完成的发言吗？已收到的发言会保留。')) action('cancel');
      });
      const count = Math.min(2, 8 - m.max_rounds);
      const add = button(count === 1 ? '加 1 轮' : '加 2 轮', () => action('add_rounds', {count}));
      add.disabled = !count;
      if (!count) add.title = '最多讨论 8 轮';
      if (paused && room.tasks.some(t => t.kind === 'claude_review' && t.status !== 'cancelled')) {
        toggle.disabled = true;
        toggle.title = '请先完成或跳过 ' + name('claude') + ' 的独立冷审';
        if (m.pause_reason !== 'manual') {
          add.disabled = true;
          add.title = toggle.title;
        }
      }
      controls.append(toggle, cancel, add);
    }
    if (m.status !== 'archived') {
      const archive = button(m.pause_reason === 'ready_to_finalize' ? '终止收尾并归档' : '归档', () => action('archive'));
      archive.disabled = !paused && m.status !== 'finalized';
      if (archive.disabled) archive.title = '暂停或定案后就能归档';
      controls.append(archive);
    }
    const meta = group('rt-meta', project);
    if (m.coordinator) meta.append(el('span', 'rt-label', '统筹 · ' + name(m.coordinator)));
    if (m.enable_round_gate) meta.append(el('span', 'rt-label', m.gate_seat ? '提问 · ' + name(m.gate_seat) : '轮末人工判断'));
    if (m.workspace_path) {
      const badge = el('span', 'rt-label rt-readonly', '📂 只读工作区');
      badge.title = m.workspace_path;
      meta.append(badge);
    }
    meta.append(el('strong', 'rt-progress', roundLabel(m)), guests);
    ui.header.replaceChildren(group('rt-line', title, group('rt-meta rt-toolbar', light, ui.appearance)),
      group('rt-line', meta, controls));
  }

  function brief(text) {
    const parts = text.slice(0, 240).trim().match(/[^。！？!?\n]+[。！？!?]*/g);
    const chars = Array.from(parts ? parts.slice(0, 2).join(' ') : text);
    return chars.length > 104 ? chars.slice(0, 103).join('') + '…' : chars.join('');
  }

  function bubble(msg, animate) {
    if (msg.msg_type === 'system' || msg.msg_type === 'error') {
      return el('div', 'rt-notice', msg.full_text || msg.summary);
    }
    const host = msg.seat_id === 'host';
    const person = seat(msg.seat_id);
    const clock = new Date(msg.created_at).toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit', hour12: false});
    const sender = el('strong', '', msg.sender_name || identity(person).name);
    if (host && !msg.msg_type) ui.topicOwner = sender;
    const meta = group('rt-by', sender, el('time', '', clock));
    if (msg.msg_type === 'review') meta.append(el('span', 'rt-label', '独立冷审'));
    if (msg.msg_type === 'gate_question') meta.append(el('span', 'rt-label', '轮末提问'));
    if (msg.consensus) meta.append(el('span', 'rt-yes', '✓ 已一致'));
    const body = group('rt-bubble');
    if (!host) {
      const saved = (msg.target_label || '').replace(/^@+/, '');
      const target = msg.target_seat_id || (['host', '群主', appearance.host_name].includes(saved) ? 'host' : null);
      const label = target ? name(target) : saved || '全员';
      const mention = el('span', 'rt-mention', '@' + label.replace(/^@+/, ''));
      if (target) mention.dataset.seat = identity(seat(target)).color;
      body.append(mention);
    }
    const full = msg.full_text || msg.summary;
    const short = msg.msg_type === 'gate_question' || (host && full.length <= 240) ? full : brief(msg.summary || full);
    const text = el('span', 'rt-text', short);
    body.append(text);
    if (short !== full || msg.dissent_note) {
      const note = el('p', 'rt-note', msg.dissent_note ? '保留意见　' + msg.dissent_note : '');
      note.hidden = true;
      const toggle = button('展开全文', () => {
        const open = toggle.getAttribute('aria-expanded') !== 'true';
        toggle.setAttribute('aria-expanded', String(open));
        text.textContent = open ? full : short;
        note.hidden = !open || !msg.dissent_note;
        toggle.textContent = open ? '收起' : '展开全文';
        trackPosition();
      }, 'btn link xs rt-toggle');
      toggle.setAttribute('aria-expanded', 'false');
      body.append(note, toggle);
    }
    const row = group('rt-message' + (animate ? ' rt-arrive' : ''), avatar(person), group('rt-speech', meta, body));
    row.dataset.seat = identity(person).color;
    return row;
  }

  function canDiscuss(m) {
    return m.status === 'active' || (m.status === 'paused' && m.pause_reason !== 'ready_to_finalize');
  }

  function action(kind, extra) {
    const id = room.id;
    // 状态只从轮询更新，写入回执可能比当前画面更旧。
    write('/meetings/' + id + '/action', Object.assign({action: kind}, extra), () => {
      if (kind === 'claude_review' && room && room.id === id) bottom();
    });
  }

  function taskAction(task, kind) {
    const target = task.attempt_no ? task : room.tasks.find(t => t.task_id === task.task_id);
    if (!target) return;
    return write('/tasks/' + task.task_id + '/action', {action: kind}, null, null, null, target);
  }

  async function copy(text, recipient, recheck) {
    if (await bridge.copyText(text, '已复制，粘贴到 ' + recipient + ' 发送即可')) return true;
    if (recheck) text = await recheck();
    const dialog = el('dialog', 'modal');
    const preview = el('textarea', 'textarea');
    preview.readOnly = true;
    preview.rows = 7;
    preview.value = text;
    const actions = group('row end', button('关闭', () => dialog.close()));
    const outcome = new Promise(resolve => {
      if (recheck) actions.append(button('已手动复制', () => {
        resolve(true);
        dialog.close();
      }, 'btn primary'));
      dialog.onclose = () => { resolve(false); dialog.remove(); };
    });
    dialog.append(group('stack', field('请手动复制以下内容，发给 ' + recipient, preview), actions));
    root.append(dialog);
    dialog.showModal();
    preview.select();
    return outcome;
  }

  async function relay(task) {
    if (writing) return;
    const current = room;
    const recipient = name(task.seat_id);
    const path = '/tasks/' + task.task_id + '/action';
    const token = {expected_epoch: task.generation_epoch, expected_attempt: task.attempt_no,
      expected_rev: task.prompt_rev};
    async function fresh() {
      const result = await postJson(path, Object.assign({action: 'prompt'}, token));
      if (current !== room || !result.prompt_text) throw new Error('会议或提示词已变化，请重新复制');
      return result.prompt_text;
    }
    try {
      if (!await copy(await fresh(), recipient, fresh) || current !== room) return;
      await write(path, Object.assign({action: 'copied'}, token), null, null, null, task);
    } catch (err) {
      bridge.showToast(err.code === 'VERSION_CONFLICT' ? '提示词已更新，请刷新后重新复制' : err.message);
      restart();
    }
  }

  function reviewing() {
    return room.tasks.some(t => t.kind === 'claude_review' && t.status !== 'cancelled');
  }

  function gateOpen() {
    return room.tasks.some(t => t.kind === 'round_gate' && ['pending', 'running'].includes(t.status));
  }

  function renderTasks() {
    const cards = [];
    room.tasks.forEach(task => {
      if (task.kind === 'round_gate') {
        const failed = room.m.pause_reason === 'gate_failed';
        const card = group('rt-notice rt-gate', el('strong', '', failed ? '轮末统筹未完成' :
          task.status === 'cancelled' ? '群主已插话，继续后进入下一轮' : '正在汇总本轮分歧…'));
        if (failed) {
          const retry = button('重试统筹', () => taskAction(task, 'retry'), 'btn xs primary');
          retry.disabled = reviewing();
          card.append(retry);
        }
        if (failed || gateOpen()) {
          const skipGate = button('跳过进下一轮', () => action('skip_gate'), 'btn xs');
          skipGate.disabled = reviewing();
          card.append(skipGate);
        }
        cards.push(card);
        return;
      }
      const review = task.kind === 'claude_review';
      if (review) room.reviewRound = task.round_no;
      const person = seat(task.seat_id);
      const who = name(task.seat_id);
      const skip = button('跳过', () => taskAction(task, 'skip'), 'btn xs link');
      if (isThinking(task) && room.online) {
        const hint = !review ? '正在思考' : task.status === 'pending' ? '独立冷审排队中' : '正在独立冷审';
        const card = group('rt-task rt-thinking', avatar(person, 'thinking', hint),
          el('strong', '', who + ' ' + hint + '…'));
        if (review) card.append(skip);
        cards.push(card);
      } else if (['failed', 'cancelled', 'interrupted'].includes(task.status) && task.kind !== 'finalize') {
        const activity = review ? '冷审' : '发言';
        const reason = {failed: activity + '失败', cancelled: '已取消' + activity, interrupted: activity + '中断'}[task.status];
        const retry = button('重试', () => taskAction(task, 'retry'), 'btn xs');
        retry.disabled = review && gateOpen();
        cards.push(group('rt-notice rt-error', el('span', '', who + ' ' + reason), retry, skip));
      } else if (task.status === 'waiting_external' && task.kind !== 'finalize') {
        const card = group('rt-task', avatar(person));
        if (task.kind === 'web_relay') {
          if (!task.prompt_text) {
            card.append(el('small', '', who + (task.round_no === 1 ? ' · 等待其他窗口首轮发言' : ' · 正在准备转发提示词')), skip);
            cards.push(card);
            return;
          }
          const label = task.stale === 1 ? appearance.host_name + '已插话，点此复制最新版' : '📋 一键复制转发给 ' + who;
          if (task.stale === 1) {
            card.classList.add('rt-stale');
            card.append(el('strong', '', who));
          }
          card.append(button(label, () => relay(task), 'btn xs link'));
        } else {
          const work = task.kind === 'mcp_turn' && task.seat_id === 'web_chatgpt';
          const wake = work ? '请在受邀参会连接中调用 work_read(meeting_id=' + room.id +
            ') 领取本席最新任务。按 prompt 独立发言，用 work_post(meeting_id=' + room.id +
            ', permit=本次许可, raw_text=发言) 回复。下一轮继续用 work_read，许可变化先重新领取。' +
            '若没有这两个工具，请提醒我改为网页手动回复。' :
            '请只用 roundtable_read(action=detail, meeting_id=' + room.id +
            ', for_task_id=' + task.task_id + ') 读取本次任务，按 turn_prompt ' +
            (review ? '独立冷审' : '独立发言') + '并用 roundtable_act(action=post) 回传，' +
            '携带本次 task_id、generation_epoch、attempt_no、prompt_rev。' +
            '回复头保留 TASK、SUMMARY 和 CONSENSUS: YES/NO（仅完全一致选 YES）。';
          card.append(el('strong', '', review ? who + ' 冷审' : who));
          if (work && task.round_no > 1) {
            card.append(el('small', 'rt-follow', '自动跟进中'),
              button('重新复制唤醒口令', () => copy(wake, who), 'btn xs link rt-rewake'));
          } else {
            card.append(button('🔗 复制唤醒口令', () => copy(wake, who), work ? 'btn xs primary' : 'btn xs link'));
          }
          if (work) card.append(el('small', 'rt-work-warning', workWarning));
        }
        card.append(skip);
        cards.push(card);
      }
    });
    ui.tasks.replaceChildren(...cards);
    ui.tasks.hidden = !cards.length;
  }

  function renderFinish() {
    const m = room.m;
    ui.composer.hidden = !canDiscuss(m);
    ui.finish.hidden = false;
    if (m.pause_reason === 'ready_to_finalize') {
      const check = '请通读实际发言，对照原始证据说明建议、分歧、依据和待验证条件。定案不授权执行。';
      const command = '圆桌收尾 ' + room.id + '。' + check +
        '仅将获准沉淀的结论列入计划，无需写入就保存空计划。接替时先核对原计划、会议版本和回执，只补未完成项。';
      const recipient = m.initiator && !['manual', 'mcp'].includes(m.initiator)
        ? name(m.initiator) : '当前主聊';
      ui.finish.replaceChildren(group('rt-final-guide', el('strong', '', '讨论已结束，把口令发给' + recipient + '定案'),
        el('small', '', check)),
        button('复制收尾口令', () => copy(command, recipient), 'btn primary sm'));
    } else if (m.status === 'archived' && !m.final_summary) {
      ui.finish.replaceChildren(el('small', '', '讨论记录已归档，未定案。'));
    } else if (!canDiscuss(m)) {
      const details = el('details', 'rt-result');
      details.append(el('summary', '', phase(m) + ' · 查看会议结论'), el('p', 'rt-text', m.final_summary));
      ui.finish.replaceChildren(details);
    } else {
      const ask = button('🔍 请 ' + name('claude') + ' 独立冷审', () => action('claude_review'), 'btn sm ghost');
      ask.disabled = gateOpen() || room.reviewRound === m.current_round;
      if (ask.disabled) ask.title = gateOpen() ? '请先处理轮末统筹' : '本轮已邀请 ' + name('claude') + ' 冷审';
      const end = button('✅ 一键结束会议', () => action('ready_finalize'), 'btn sm');
      end.title = '停止未完成的发言，请当前主聊收尾';
      const suggest = ['consensus', 'max_rounds'].includes(m.pause_reason);
      if (suggest) end.classList.add('primary');
      const open = room.tasks.filter(t => !['completed', 'skipped', 'cancelled'].includes(t.status));
      const tip = open.length ? open.map(t => name(t.seat_id)).join('、') + ' 还有发言或提问未完成，结束后将停止等待' :
        m.status === 'paused' ? phase(m) : '随时可以收尾';
      ui.finish.replaceChildren(el('small', suggest ? 'rt-yes' : '', tip), group('rt-controls', ask, end));
      updateInput();
    }
  }

  function composer() {
    ui.input = el('textarea', 'textarea');
    ui.input.rows = 2;
    ui.input.placeholder = '说说你的想法，或把网页上的回复粘贴到这里…';
    ui.input.setAttribute('aria-label', '群主插话或粘贴网页回复');
    ui.input.oninput = inputChanged;
    ui.ingest = button('提交网页回复', () => submit(true));
    ui.interject = button('群主插话', () => submit(false));
    ui.skipGate = button('跳过提问，直接下一轮', () => action('skip_gate'));
    ui.note = button('仅记备注', () => submit(false, null, true), 'btn sm link');
    ui.pick = group('rt-pick');
    ui.pick.setAttribute('role', 'status');
    ui.hint = el('small', '');
    return group('rt-composer', ui.pick, ui.input,
      group('rt-line', ui.hint, group('rt-controls', ui.ingest, ui.note, ui.skipGate, ui.interject)));
  }

  function inputChanged() {
    ui.pick.hidden = true;
    ui.pick.replaceChildren();
    if (!room) return;
    if (ui.input.value !== (drafts.get(room.id) || '')) {
      pendingWrites.delete('/meetings/' + room.id + '/interject');
      pendingWrites.delete('/meetings/' + room.id + '/ingest');
      pendingWrites.delete('/meetings/' + room.id + '/action/answer_gate');
    }
    if (ui.input.value) drafts.set(room.id, ui.input.value);
    else drafts.delete(room.id);
    updateInput();
  }

  function updateInput() {
    const gate = room.m && ['need_host', 'gate_failed'].includes(room.m.pause_reason);
    const web = room.tasks.some(t => t.kind === 'web_relay' && t.status === 'waiting_external' && t.prompt_text);
    const reply = ui.input.value.includes('<<<RT_REPLY>>>');
    const empty = !ui.input.value.trim();
    ui.ingest.classList.toggle('primary', reply);
    ui.interject.classList.toggle('primary', !!gate || !reply);
    ui.note.hidden = !gate;
    ui.skipGate.hidden = !gate || room.m.pause_reason === 'gate_failed';
    ui.note.disabled = empty;
    ui.skipGate.disabled = reviewing();
    ui.ingest.hidden = !!gate;
    ui.interject.textContent = gate ? '提交拍板并进下一轮' : appearance.host_name + '插话';
    ui.input.placeholder = gate ? '针对本轮提问，写下你的决定…' : '说说你的想法，或把网页上的回复粘贴到这里…';
    ui.ingest.disabled = !web || empty;
    ui.interject.disabled = empty || !!gate && reviewing();
    ui.hint.textContent = gate ? reviewing() ? '请先完成或跳过冷审' : '仅记备注不会开启下一轮' :
      room.m && room.m.pause_reason === 'empty_round' ? (room.m.current_round < room.m.max_rounds ?
        '点击「继续」进入下一轮' : '已达上限，请增加轮次或结束会议') :
      reply ? '检测到网页回复，请点「提交网页回复」' : web ? '粘贴后可直接提交网页回复' : '';
    if (!ui.pick.hidden && !room.tasks.some(t => t.task_id === ui.pick.dataset.task)) ui.pick.hidden = true;
  }

  function submit(web, candidate, note) {
    const current = room;
    const raw = ui.input.value;
    if (raw.includes('<<<RT_PROMPT>>>')) {
      bridge.showToast('这是发给嘉宾的问题，请粘贴 AI 的回复，再点「提交网页回复」');
      return;
    }
    const body = web ? {raw_text: raw} : {text: raw};
    const answer = !web && !note && ['need_host', 'gate_failed'].includes(current.m.pause_reason);
    if (answer) body.action = 'answer_gate';
    if (candidate) {
      if (!current.tasks.some(t => t.task_id === candidate.task_id && !t.stale && t.status === 'waiting_external'
          && t.task_id + '#' + t.generation_epoch + '.' + t.attempt_no + '.' + t.prompt_rev === candidate.receipt)) {
        bridge.showToast('待办已变化，请重新预览回复并确认归属');
        return;
      }
      body.forced_seat_id = candidate.seat_id;
      body.forced_task_id = candidate.task_id;
      body.forced_receipt = candidate.receipt;
    }
    write('/meetings/' + current.id + (web ? '/ingest' : answer ? '/action' : '/interject'), body, data => {
      if (drafts.get(current.id) !== raw) return;
      if (data.status === 'needs_attribution') {
        if (room !== current) return;
        ui.pick.replaceChildren(el('strong', '', '请核对回复开头，再选择发言席位'),
          el('small', '', data.preview));
        data.candidates.forEach(item => {
          const choice = button(name(item.seat_id), () => submit(true, item));
          choice.prepend(avatar(seat(item.seat_id)));
          ui.pick.append(choice);
        });
        ui.pick.dataset.task = data.candidates[0].task_id;
        ui.pick.hidden = false;
        return;
      }
      drafts.delete(current.id);
      if (room && current.id === room.id) {
        ui.input.value = '';
        inputChanged();
        ui.input.focus();
      }
    });
  }

  function field(label, input) {
    const wrap = el('label', '', label);
    wrap.append(input);
    return wrap;
  }

  function option(text, value) {
    const item = el('option', '', text);
    item.value = value;
    return item;
  }

  function applyAppearance(data) {
    appearance = data.appearance;
    seats = data.seats.filter(s => s.enabled);
    ui.interject.textContent = appearance.host_name + '插话';
    if (!room) return selectRoom();
    renderHistory();
    if (!room.m) return;
    // 只更新头像，保留已展开的正文、滚动位置、待归属的回复和草稿。
    [ui.messages, ui.pick].forEach(box => {
      box.querySelectorAll('[data-avatar-id]').forEach(face => {
        paint(face, seat(face.dataset.avatarId), appearance);
      });
    });
    if (ui.topicOwner) ui.topicOwner.textContent = appearance.host_name;
    renderHeader();
    renderTasks();
    renderFinish();
  }

  function editAppearance() {
    const draft = Object.assign({}, appearance, {
      seat_names: Object.assign({}, appearance.seat_names),
      seat_skins: Object.assign({}, appearance.seat_skins)
    });
    const dialog = el('dialog', 'modal wide rt-dialog rt-appearance');
    dialog.setAttribute('aria-label', '外观与昵称');
    const form = el('form', 'rt-prefs-form');
    const content = group('rt-prefs-body');
    const error = el('small', 'rt-error');
    error.setAttribute('role', 'alert');
    const previews = [];
    const editors = [];
    const activeSeats = avatars.seats.filter(s => s.stage === 1);
    const reserve = el('details', 'rt-reserve');

    function refresh() {
      previews.forEach(update => update());
    }

    function preview(info, overrides) {
      const face = el('span', 'rt-avatar');
      previews.push(() => paint(face, info, Object.assign({}, draft, overrides)));
      return face;
    }

    function choice(label, cls, selected, select) {
      const node = button(label, () => {
        select();
        refresh();
      }, cls);
      previews.push(() => node.setAttribute('aria-pressed', String(selected())));
      return node;
    }

    const themes = group('rt-themes');
    avatars.styles.forEach(theme => {
      const card = choice('', 'rt-theme', () => draft.avatar_style === theme.id,
        () => { draft.avatar_style = theme.id; });
      card.setAttribute('aria-label', theme.title);
      const faces = el('span', 'rt-samples');
      activeSeats.slice(0, 3).forEach(s => faces.append(preview(s, {avatar_style: theme.id})));
      card.append(faces, el('strong', '', theme.title), el('small', '', theme.description));
      themes.append(card);
    });
    content.append(group('rt-section', el('h3', '', '头像画风'), themes));

    function editor(info) {
      const id = info.seat_id;
      const title = id ? info.default_name : '群主称呼';
      const face = preview(id ? info : null);
      const input = el('input', 'input');
      input.type = 'text';
      input.autocomplete = 'off';
      input.placeholder = '输入昵称，最多 24 个字';
      input.setAttribute('aria-label', id ? title + ' 的昵称' : title);
      const chips = group('rt-chips');
      const aliases = info.alias_presets.map(alias => button(alias, () => fill(alias), 'rt-chip'));
      chips.append(...aliases);
      function fill(value) {
        if (input.value !== value) input.value = value;
        const nick = value.trim();
        if (id) draft.seat_names[id] = nick;
        else draft.host_name = nick;
        if (face.children.length) paint(face, id ? info : null, draft);
        aliases.forEach(b => b.setAttribute('aria-pressed', String(b.textContent === nick)));
        error.textContent = '';
      }
      fill(id ? draft.seat_names[id] : draft.host_name);
      input.oninput = () => fill(input.value);
      editors.push({info, input, title, fill});
      const head = group('rt-nick-head', el('strong', '', title), input);
      if (info.skins && info.skins.length) {
        const skins = group('rt-skins');
        skins.setAttribute('aria-label', '选择皮肤');
        info.skins.forEach(k => skins.append(choice(k.label, 'rt-chip',
          () => draft.seat_skins[id] === k.id, () => { draft.seat_skins[id] = k.id; })));
        head.append(skins);
      }
      return group('rt-nick', face, group('rt-nick-body', head, chips));
    }

    const hosts = group('rt-hosts');
    avatars.host.avatars.forEach(item => {
      const card = choice('', 'rt-host', () => draft.host_avatar === item.id,
        () => { draft.host_avatar = item.id; });
      card.setAttribute('aria-label', item.label);
      card.append(preview(null, {host_avatar: item.id}), el('span', '', item.label));
      hosts.append(card);
    });
    content.append(group('rt-section', el('h3', '', '群主形象与称呼'), hosts, editor(avatars.host)));

    function fillActive(key) {
      editors.filter(e => e.info.stage === 1).forEach(e => e.fill(e.info[key]));
    }
    const shortcuts = group('rt-controls',
      button('一键填入社区热梗名', () => fillActive('fun_name'), 'btn sm rt-fun'),
      button('恢复默认名', () => fillActive('default_name')));
    content.append(group('rt-section', group('rt-line', el('h3', '', '当前参会 AI 昵称（5 席）'), shortcuts),
      el('small', '', '这里改的是新会议的昵称。已开场的会议保留原来的参会名单。'),
      group('rt-editors', ...activeSeats.map(editor))));
    const upcoming = avatars.seats.filter(s => s.stage === 2);
    reserve.append(el('summary', '', '预备模型昵称（' + upcoming.length + ' 位）'),
      el('small', '', '可以先给它们取名，暂时不能邀请它们参会。'),
      group('rt-editors', ...upcoming.map(editor)));
    content.append(reserve);
    refresh();

    const save = el('button', 'btn primary', '保存外观与昵称');
    save.type = 'submit';
    const cancel = button('取消', () => dialog.close(), 'btn ghost');
    const close = button('×', () => dialog.close(), 'icon-btn');
    close.setAttribute('aria-label', '关闭外观与昵称');
    form.append(group('rt-line rt-prefs-title', el('h2', '', '🎨 外观与昵称'), close), content,
      group('rt-line rt-prefs-footer', error, group('rt-controls', cancel, save)));
    form.onsubmit = async event => {
      event.preventDefault();
      if (save.disabled) return;
      for (const e of editors) {
        const size = Array.from(e.input.value.trim()).length;
        if (size < 1 || size > 24) {
          if (e.info.stage === 2) reserve.open = true;
          error.textContent = '请为「' + e.title + '」填写 1 到 24 个字。';
          e.input.focus();
          return;
        }
      }
      save.disabled = cancel.disabled = close.disabled = content.inert = true;
      error.textContent = '';
      try {
        const data = await postJson('/appearance', draft);
        applyAppearance(data);
        dialog.close();
        bridge.showToast('外观与昵称已保存');
      } catch (err) {
        error.textContent = /[\u4e00-\u9fff]/.test(err.message) ? err.message : '保存失败，请稍后重试。';
      } finally {
        save.disabled = cancel.disabled = close.disabled = content.inert = false;
      }
    };
    dialog.oncancel = event => { if (save.disabled) event.preventDefault(); };
    dialog.onclose = () => dialog.remove();
    dialog.append(form);
    root.append(dialog);
    dialog.showModal();
  }

  function newMeeting() {
    const dialog = el('dialog', 'modal rt-dialog');
    dialog.setAttribute('aria-label', '发起新圆桌');
    const form = el('form', 'stack');
    form.oninput = () => pendingWrites.delete('/meetings');
    const title = el('input', 'input');
    title.required = title.autofocus = true;
    title.maxLength = 256;
    title.placeholder = '给这次讨论起个名字';
    const topic = el('textarea', 'textarea');
    topic.required = true;
    topic.rows = 3;
    topic.placeholder = '介绍背景、想解决的问题，以及希望大家给出的建议';
    const people = el('fieldset', 'rt-field');
    people.append(el('legend', '', '参会嘉宾'));
    const choices = group('rt-choices');
    const channels = {mcp_agent: '🔗 窗口协同', web_relay: '📋 网页中转'};
    let chatChannel;
    seats.forEach(person => {
      const check = el('input');
      check.type = 'checkbox';
      check.value = person.seat_id;
      check.checked = !!person.is_default_selected && person.seat_id !== 'claude';
      const choice = el('label', 'rt-choice');
      const channel = el('small', '', channels[person.adapter_type] || '⚡ 自动');
      if (person.seat_id === 'web_chatgpt') chatChannel = channel;
      choice.append(check, avatar(person), el('strong', '', identity(person).name), channel);
      choices.append(choice);
    });
    people.append(choices, el('small', '', appearance.seat_names.claude + ' 按需勾选省每周额度。网页中转默认开启剪贴板接力，会写入提示词并自动提交回执匹配的回复，可在会中关闭。'),
      el('small', 'rt-confidential', '勾选 ' + appearance.seat_names.codex + ' 讨论高度机密议题时，建议不要混入外部网页文本。'));
    const levels = el('fieldset', 'rt-field');
    const efforts = group('rt-levels');
    levels.append(el('legend', '', '思考力度'), efforts);
    [['fast', '🟢 快速脑暴'], ['balanced', '🔵 日常深入'], ['deep', '🟣 硬核深研']].forEach(pair => {
      const radio = el('input');
      radio.type = 'radio';
      radio.name = 'effort';
      radio.value = pair[0];
      radio.checked = pair[0] === 'balanced';
      const label = el('label', 'rt-choice');
      label.append(radio, el('span', '', pair[1]));
      efforts.append(label);
    });
    const project = el('select', 'select-sm');
    project.append(option('不关联项目', ''));
    const projects = bridge.getScopes();
    projects.forEach(s => project.append(option(s.display_name || s.scope, s.scope)));
    const allow = el('input');
    allow.type = 'checkbox';
    allow.name = 'allow_workspace';
    allow.checked = false;
    const toggle = el('label', 'rt-choice rt-workspace-toggle');
    toggle.append(allow, el('span', '', '允许本机席位只读查阅工作区'));
    const path = el('input', 'input');
    path.name = 'workspace_path';
    path.maxLength = 1024;
    path.autocomplete = 'off';
    path.placeholder = '请输入本机工作区的绝对路径';
    const panel = group('rt-workspace', field('工作区目录', path),
      el('small', 'rt-confidential', '仅本机自动席位可只读查阅源码；涉密目录勿与外部网页席位混跑'));
    let suggested = '';
    function updateWorkspace() {
      panel.hidden = path.disabled = !allow.checked;
      path.required = allow.checked;
      if (!allow.checked || (path.value && path.value !== suggested)) return;
      const selected = projects.find(s => s.scope === project.value);
      suggested = (selected && selected.workspace_path) || '';
      path.value = suggested;
    }
    allow.onchange = updateWorkspace;
    updateWorkspace();
    const include = el('input');
    include.type = 'checkbox';
    include.name = 'include_context';
    include.checked = true;
    const contextToggle = el('label', 'rt-choice');
    contextToggle.append(include, el('span', '', '附上可共享的个人说明与所选项目背景（独立评审可关闭）'));
    const independent = el('input');
    independent.type = 'checkbox';
    independent.name = 'independent';
    const independentToggle = el('label', 'rt-choice');
    independentToggle.append(independent, el('span', '', '白纸冷审 / 独立探索 · 仅附所选项目硬红线与基础事实'));
    const preview = el('pre', 'code-box sm');
    let previewId = 0, contextRevision = '', checking;
    async function previewContext() {
      const id = ++previewId;
      contextRevision = '';
      independent.disabled = !include.checked;
      if (!include.checked) {
        preview.textContent = '不附加记忆背景，仅使用本次议题和讨论内容。';
        return;
      }
      preview.textContent = '正在核对将发给嘉宾的背景…';
      let qs = project.value ? '?scope=' + encodeURIComponent(project.value) : '';
      if (independent.checked) qs += (qs ? '&' : '?') + 'independent=1';
      try {
        const data = await request(base + '/context' + qs, {cache:'no-store'});
        if (id !== previewId) return;
        contextRevision = data.revision;
        preview.textContent = data.markdown || '当前没有可附加的共享背景。';
      } catch (err) {
        if (id === previewId) preview.textContent = '背景读取失败，可重新核对或关闭附加背景。';
      }
    }
    const refreshContext = () => { checking = previewContext(); };
    include.onchange = independent.onchange = refreshContext;
    project.onchange = () => { updateWorkspace(); refreshContext(); };
    refreshContext();
    const rounds = el('select', 'select-sm');
    for (let n = 2; n <= 8; n++) rounds.append(option(n + ' 轮', n));
    rounds.value = '5';
    const error = el('small', 'rt-error');
    error.setAttribute('role', 'alert');
    const start = el('button', 'btn primary', '发起圆桌');
    start.type = 'submit';
    const close = button('取消', () => dialog.close(), 'btn ghost');
    const gate = el('input');
    gate.type = 'checkbox';
    gate.name = 'enable_round_gate';
    gate.checked = true;
    const gateToggle = el('label', 'rt-choice rt-workspace-toggle');
    gateToggle.append(gate, el('span', '', '在轮末检查分歧，需要决定时向我提问'));
    const chair = el('select', 'select-sm');
    chair.name = 'coordinator';
    chair.append(option('由当前主聊统筹', ''));
    const gateSeat = el('select', 'select-sm');
    gateSeat.name = 'gate_seat';
    const capable = seats.filter(s => gateAdapters.includes(s.adapter_type));
    seats.forEach(s => chair.append(option(identity(s).name, s.seat_id)));
    capable.forEach(s => gateSeat.append(option(identity(s).name, s.seat_id)));
    gateSeat.append(option('每轮由我判断', 'manual'));
    const preferred = capable.find(s => s.is_default_selected) || capable[0];
    gateSeat.value = preferred ? preferred.seat_id : 'manual';
    gate.onchange = () => { gateSeat.disabled = !gate.checked; };
    const chat = seats.find(s => s.seat_id === 'web_chatgpt');
    const mode = el('select', 'select-sm');
    if (chat && channels[chat.adapter_type]) {
      mode.name = 'seat_mode';
      mode.append(option('桌面 Work MCP', 'mcp_agent'), option('网页中转', 'web_relay'));
      const warning = el('small', 'rt-confidential', workWarning);
      const syncMode = () => {
        mode.value = chat.adapter_type;
        warning.hidden = mode.value !== 'mcp_agent';
        chatChannel.textContent = warning.hidden ? channels.web_relay : '🔗 桌面 Work';
      };
      syncMode();
      mode.onchange = async () => {
        mode.disabled = start.disabled = true;
        error.textContent = '';
        pendingWrites.delete('/meetings');
        try {
          const saved = await postJson('/seat-mode', {seat_id: 'web_chatgpt', adapter_type: mode.value});
          chat.adapter_type = saved.adapter_type;
        } catch (err) {
          try {
            const data = await request(base + '/seats', {cache: 'no-store'});
            const actual = data.items.find(s => s.seat_id === 'web_chatgpt' && s.enabled);
            if (!actual || !channels[actual.adapter_type]) throw new Error();
            chat.adapter_type = actual.adapter_type;
            error.textContent = '已重新读取通道，请核对后建会';
          } catch (refreshError) {
            error.textContent = '无法确认当前通道，请重新选择通道';
          }
        } finally {
          mode.disabled = start.disabled = false;
        }
        syncMode();
      };
      people.append(group('rt-mode', field('ChatGPT 通道', mode), el('small', '', '切换后仅影响新会议')), warning);
    }
    form.append(el('h2', '', '发起新圆桌'), field('议题名称', title), field('讨论内容', topic), people, levels,
      group('rt-settings', field('关联项目', project), field('最多讨论几轮', rounds)),
      group('rt-settings', field('统筹席', chair), field('轮末提问', gateSeat)),
      group('rt-field', gateToggle, toggle, panel, contextToggle, independentToggle, preview,
        button('重新核对背景', refreshContext, 'btn link xs')), error,
      group('row end', close, start));
    form.onsubmit = async event => {
      event.preventDefault();
      if (start.disabled) return;
      await checking;
      if (start.disabled) return;
      if (include.checked && !contextRevision) {
        error.textContent = '请先重新核对共享背景，或关闭附加背景。';
        return;
      }
      const ids = Array.from(choices.querySelectorAll('input:checked'), box => box.value);
      if (!title.value.trim() || !topic.value.trim() || !ids.length) {
        error.textContent = '请写好议题和讨论内容，并至少选一位嘉宾。';
        return;
      }
      if (allow.checked && !path.value.trim()) {
        error.textContent = '请填写工作区的绝对路径，或关闭只读查阅。';
        path.focus();
        return;
      }
      error.textContent = '';
      mode.disabled = start.disabled = close.disabled = true;
      const body = {title: title.value.trim(), topic: topic.value.trim(), seat_ids: ids,
        enable_round_gate: gate.checked, include_context: include.checked,
        scope: project.value || null, effort: form.elements.effort.value, max_rounds: Number(rounds.value)};
      if (chair.value) body.coordinator = chair.value;
      if (gate.checked) body.gate_seat = gateSeat.value;
      if (include.checked) body.expected_context = contextRevision;
      if (include.checked && independent.checked) body.independent = true;
      if (allow.checked) body.workspace_path = path.value.trim();
      if (mode.name && ids.includes('web_chatgpt')) body.expected_seat_modes = {web_chatgpt: mode.value};
      await write('/meetings', body, result => {
        dialog.close();
        archived = false;
        meetings.unshift(Object.assign({title: body.title}, result));
        selectRoom(result);
        ui.list.scrollTop = 0;
        listDue = 0;
      }, error, JSON.stringify(body));
      mode.disabled = start.disabled = close.disabled = false;
    };
    dialog.onclose = () => dialog.remove();
    dialog.append(form);
    root.append(dialog);
    dialog.showModal();
  }
})();
