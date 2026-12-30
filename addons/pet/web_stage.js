/* 办公区随工具页挂载；离开时释放请求回调、演出、逐帧动画和音频。 */
(function () {
  'use strict';
  const legacyWorkload = {
    relief_duration_ms: 5500, overload_interval_ms: 3500, line_cooldown_ms: 45000,
    relief_min_peak_tasks: 2, max_level: 4, level_poses: {2: 'sprint_sweat', 3: 'hectic'},
    overload_poses: ['dizzy', 'tired'], relief_pose: 'relief'
  };
  const names = {offline: '离线', idle: '空闲', working: '工作中', waiting_input: '等你回应', done: '已完成', error: '遇到问题'};
  const scripts = {
    delegate_supervise: ['进度怎么样啦？', '马上给你看！', 'supervise', 'working'],
    handoff: ['这份任务交给你。', '交接收到！', 'supervise', 'waiting_input'],
    cheer: ['一起加油呀！', '好，我也来！', 'done', 'done']
  };
  const seen = new Map();
  let active = null, mounted = null;
  const adapters = new Map();
  function preload(url, globalName) {
    if (window[globalName]) return Promise.resolve();
    if (!adapters.has(url)) adapters.set(url, new Promise(function (resolve, reject) {
      const tag = document.createElement('script');
      tag.src = url;
      tag.onload = resolve;
      tag.onerror = function () { tag.remove(); reject(Error('无法加载舞台组件 ' + url)); };
      document.head.appendChild(tag);
    }).catch(function (err) { adapters.delete(url); throw err; }));
    return adapters.get(url);
  }

  function add(parent, tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    parent.appendChild(node);
    return node;
  }
  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }
  function button(parent, text, fn, cls) {
    const node = add(parent, 'button', 'ps-button ' + (cls || ''), text);
    node.type = 'button';
    node.addEventListener('click', fn);
    return node;
  }
  function clamp(n) { return Math.max(0, Math.min(1, n)); }
  function own(obj, key) { return obj && Object.prototype.hasOwnProperty.call(obj, key) ? obj[key] : null; }
  function quotaItems(quota, platform, family) {
    if (!quota) return [];
    let items = quota.items;
    if (!Array.isArray(items)) {
      items = [];
      ['primary', 'secondary'].forEach(function (key) {
        const q = quota[key];
        if (!q || !Number.isFinite(q.used_percent) || q.used_percent < 0 || q.used_percent > 100) return;
        const minutes = q.window_minutes;
        const period = minutes === 300 ? '5小时' : minutes === 10080 ? '本周' :
          minutes ? minutes + ' 分钟' : (key === 'primary' ? '主窗口' : '次窗口');
        const pool = platform === 'antigravity' ? (family === 'claude' ? 'Claude ' : 'Gemini ') : '';
        items.push({label: pool + period, remaining_percent: Math.round((100 - q.used_percent) * 100) / 100,
          resets_at: q.resets_at});
      });
    }
    return items.filter(function (q) { return q && !(q.resets_at != null && q.resets_at * 1000 <= Date.now()); });
  }
  function quotaRows(parent, items) {
    items.forEach(function (q) {
      const remaining = q.remaining_percent, label = q.label || '';
      const numeric = Number.isFinite(remaining) && remaining >= 0 && remaining <= 100;
      const text = typeof q.text === 'string' ? q.text.trim() : '';
      if (!numeric && !text) return;
      const row = add(parent, numeric ? 'label' : 'div', 'ps-quota');
      if (numeric) {
        add(row, 'span', '', label + (/剩余$/.test(label) ? ' ' : '剩余 ') + remaining + '%');
        const bar = add(row, 'progress');
        bar.max = 100;
        bar.value = remaining;
        bar.dataset.level = remaining <= 10 ? 'critical' : remaining <= 25 ? 'low' : 'normal';
      }
      if (text) add(row, 'span', '', !numeric && label && text.indexOf(label) !== 0 ? label + ' ' + text : text);
      if (q.resets_at) row.title = '重置时间 ' + new Date(q.resets_at * 1000).toLocaleString();
    });
  }
  function assetUrl(pack, path) {
    if (!pack || ['builtin', 'custom'].indexOf(pack.source) < 0 || typeof path !== 'string') return '';
    const parts = [pack.id].concat(path.replace(/\\/g, '/').split('/'));
    if (parts.some(function (p) { return !p || p === '.' || p === '..' || /[\\/:]/.test(p); })) return '';
    return '/api/pet/asset/' + pack.source + '/' + parts.map(encodeURIComponent).join('/');
  }
  function studioImage(parent, cls) {
    const image = add(parent, 'img', cls);
    image.alt = '';
    image.draggable = false;
    return image;
  }
  function roomScenery(room) {
    const scenery = add(room, 'div', 'ps-scenery');
    scenery.setAttribute('aria-hidden', 'true');
    return {day: studioImage(scenery, 'ps-day'), night: studioImage(scenery, 'ps-night')};
  }

  function createStage(container, api) {
    clear(container);
    const shell = add(container, 'section', 'pet-studio');
    const room = add(shell, 'div', 'ps-room');
    room.setAttribute('aria-label', 'AI 娘办公区');
    const backgrounds = roomScenery(room);
    const viewport = add(room, 'div', 'ps-viewport');
    const field = add(viewport, 'div', 'ps-field');
    const toolbar = add(room, 'div', 'ps-toolbar');
    const switcher = button(toolbar, '加载中', function () {
      if (!data || switcher.disabled) return;
      switcher.disabled = true;
      write({action: data.enabled ? 'disable' : 'enable'}).then(function () { switcher.disabled = false; });
    }, 'ps-switch');
    const demo = button(toolbar, '▶ 试演联动', rehearse, 'ps-demo');
    const desktopToggle = button(toolbar, '放出桌面', function () {
      if (desktopToggle.disabled || !data || !data.desktop) return;
      desktopToggle.disabled = true;
      const running = data.desktop.running;
      desktopToggle.textContent = running ? '正在收回…' : '正在放出…';
      write({action: running ? 'desktop_stop' : 'desktop_start'}, '', function (reply) {
        data.desktop = reply.desktop;
      }).then(function () { if (alive) showDesktop(); });
    }, 'ps-desktop-toggle');
    desktopToggle.disabled = true;
    const settings = button(toolbar, '⚙', function () { toggleDrawer(true); }, 'ps-settings');
    settings.setAttribute('aria-label', '设置');
    settings.title = '设置';
    const scrim = add(room, 'div', 'ps-scrim');
    const drawer = add(room, 'aside', 'ps-drawer');
    drawer.id = 'ps-room-settings';
    drawer.setAttribute('aria-label', '办公区设置');
    settings.setAttribute('aria-controls', drawer.id);
    const drawerHead = add(drawer, 'div', 'ps-drawer-head');
    add(drawerHead, 'h2', '', '办公区设置');
    const close = button(drawerHead, '×', function () { toggleDrawer(false); }, 'ps-close');
    close.setAttribute('aria-label', '关闭设置');
    scrim.addEventListener('click', function () { toggleDrawer(false); });
    function toggleDrawer(open, initial) {
      room.classList.toggle('ps-drawer-open', open);
      scrim.hidden = !open;
      drawer.inert = !open;
      drawer.setAttribute('aria-hidden', String(!open));
      toolbar.inert = viewport.inert = open;
      settings.setAttribute('aria-expanded', String(open));
      if (!initial) (open ? close : settings).focus();
      if (open) { hideDetails(); loadProviders(); }
    }
    toggleDrawer(false, true);
    const permissions = add(drawer, 'section', 'ps-section');
    add(permissions, 'h3', '', '本机权限');
    const access = {};
    [['sample', '采样本机活动与额度'], ['sessions', '读取下列来源的会话活动'],
      ['network', '允许 Qoder CN 联网查询额度'],
      ['background', '随管理台启动桌面浮窗']].forEach(function (pair) {
      const row = add(permissions, 'label', 'ps-binding');
      add(row, 'span', '', pair[1]);
      const check = access[pair[0]] = add(row, 'input');
      check.type = 'checkbox';
      check.addEventListener('change', function () {
        const edit = {};
        edit[pair[0]] = check.checked;
        if (pair[0] === 'sample' && !check.checked) {
          edit.sessions = false;
          edit.network = false;
        }
        if (edit.sessions === false) edit.session_sources = [];
        changeConfig({permissions: edit});
      });
    });
    const sourceAccess = new Map();
    function addSource(id, name) {
      if (sourceAccess.has(id)) return;
      const row = add(permissions, 'label', 'ps-binding');
      add(row, 'span', '', name);
      const check = add(row, 'input');
      check.type = 'checkbox';
      check.addEventListener('change', function () {
        const selected = [];
        sourceAccess.forEach(function (input, key) { if (input.checked) selected.push(key); });
        changeConfig({permissions: {session_sources: selected}});
      });
      sourceAccess.set(id, check);
    }
    addSource('codex', 'Codex');
    addSource('antigravity', 'Antigravity');
    addSource('claude', 'Claude');
    function showAccess(grants) {
      Object.keys(access).forEach(function (name) { access[name].checked = grants[name] === true; });
      access.sessions.disabled = access.network.disabled = !grants.sample;
      sourceAccess.forEach(function (input, name) {
        input.disabled = !grants.sample || !grants.sessions;
        input.checked = !input.disabled && (grants.session_sources || []).indexOf(name) !== -1;
      });
    }
    const desktopPanel = add(drawer, 'section', 'ps-section');
    add(desktopPanel, 'h3', '', '桌面浮窗');
    const desktopStatus = add(desktopPanel, 'p');
    function preference(label, cls, choices, save) {
      const row = add(desktopPanel, 'label', 'ps-binding');
      add(row, 'span', '', label);
      const select = add(row, 'select', cls);
      choices.forEach(function (choice) { add(select, 'option', '', choice[1]).value = choice[0]; });
      select.addEventListener('change', function () { save(select.value); });
      return select;
    }
    const summonMode = preference('召唤模式', 'ps-summon-mode', [['on_demand', '按需召唤'], ['always', '常驻桌面']],
      function (mode) { changeConfig({summon_mode: mode}); });
    const idleHide = preference('空闲退场', 'ps-idle-hide', [['300', '5 分钟自动退场'], ['0', '召出后常驻']],
      function (seconds) { changeConfig({idle_hide_sec: Number(seconds)}); });
    let customIdle = null;
    const scaleGroup = add(desktopPanel, 'div', 'ps-actions ps-desktop-scale');
    scaleGroup.setAttribute('role', 'group');
    scaleGroup.setAttribute('aria-label', '桌面浮窗缩放');
    const scales = [0.75, 1, 1.25, 1.5];
    const scaleButtons = scales.map(function (scale) {
      const label = Math.round(scale * 100) + '%';
      const node = button(scaleGroup, label, function () { changeConfig({desktop_scale: scale}); });
      node.setAttribute('aria-label', '缩放 ' + label);
      node.disabled = true;
      return node;
    });
    const resetDesktop = button(desktopPanel, '全部归位右下角', function () {
      write({action: 'desktop_reset_positions'}, '桌面位置已归位');
    }, 'ps-desktop-reset');
    resetDesktop.disabled = true;
    const studio = add(drawer, 'section', 'ps-section');
    add(studio, 'h3', '', '工作室背景图');
    const bgPath = add(studio, 'code', 'ps-bg-path');
    const bgStatus = add(studio, 'p');
    button(studio, '准备背景目录', function () {
      write({action: 'prepare_bg_dir'}, '背景目录已就绪');
    }, 'ps-prepare-bg');
    const dialoguePanel = add(drawer, 'div', 'ps-dialogue-panel');
    const service = add(drawer, 'section', 'ps-section');
    add(service, 'h3', '', '后台采集器');
    const daemonLine = add(service, 'p');
    const options = add(service, 'div', 'ps-actions');
    const sound = button(options, '提示音关', function () {
      if (!data.config.sound_enabled) unlockAudio();
      changeConfig({sound_enabled: !data.config.sound_enabled});
    });
    const fold = button(options, '折叠小窝', function () { changeConfig({collapsed: !data.config.collapsed}); });
    const hooks = add(drawer, 'section', 'ps-section');
    add(hooks, 'h3', '', 'Hook 上报片段');
    const hookButtons = add(hooks, 'div', 'ps-actions');
    [['antigravity', 'Antigravity Hook'], ['claude', 'Claude Code'], ['codex', 'Codex 即时提醒'],
     ['qoder_cn', 'Qoder CN Hook'], ['cli', 'CLI']].forEach(function (item) {
      const b = button(hookButtons, '复制 ' + item[1], function () {
        if (!data || !data.hooks || !data.hooks[item[0]]) { notice('当前没有可复制的片段'); return; }
        const value = data.hooks[item[0]];
        copy(typeof value === 'string' ? value : JSON.stringify(value, null, 2), b);
      });
    });
    const probes = add(drawer, 'section', 'ps-section');
    add(probes, 'h3', '', 'CLI 探针');
    const providerList = add(probes, 'div', 'ps-providers');
    let registrySignature = null, registryRead = 0;
    function loadProviders() {
      const read = ++registryRead;
      api('/api/pet/providers').then(function (reply) {
        if (!alive || read !== registryRead) return;
        const providers = reply.providers || [], signature = JSON.stringify(providers);
        providers.forEach(function (p) { addSource(p.id, p.label || p.id); });
        if (data) showAccess(data.config.permissions || {});
        if (signature === registrySignature) return;
        registrySignature = signature;
        clear(providerList);
        if (!providers.length) add(providerList, 'p', '', '暂无已注册的探针');
        providers.forEach(function (p) {
          const row = add(providerList, 'div', 'ps-provider');
          add(row, 'strong', '', p.label || p.id);
          const modes = add(row, 'select', 'ps-probe-mode');
          modes.setAttribute('aria-label', (p.label || p.id) + ' 测试项目');
          const choices = [];
          (p.modes || []).forEach(function (mode) {
            const pools = mode === 'quota' && p.quota_pools && p.quota_pools.length ? p.quota_pools : [''];
            pools.forEach(function (pool) {
              const label = mode === 'status' ? '状态' : pool ? pool + ' 额度' : '额度';
              add(modes, 'option', '', label).value = String(choices.length);
              choices.push({mode: mode, pool: pool});
            });
          });
          modes.value = '0';
          const test = button(row, '测试', function () {
            if (test.disabled) return;
            const choice = choices[Number(modes.value)];
            const body = {action: 'provider_test', platform: p.id, mode: choice.mode};
            if (choice.pool) body.pool = choice.pool;
            test.disabled = modes.disabled = true;
            result.textContent = '测试中…';
            api('/api/pet', body).then(function (reply) {
              if (!alive) return;
              const report = reply.result;
              if (!report.ok) { result.textContent = report.reason || '探针未返回有效数据'; return; }
              if (choice.mode === 'quota') {
                result.textContent = '';
                const items = quotaItems(report, p.id);
                if (items.length) quotaRows(result, items);
                else result.textContent = '已连接，暂无有效额度';
              } else {
                result.textContent = '已连接 · ' + report.runs.length + ' 个回合';
              }
            }).catch(function (err) { if (alive) result.textContent = err.message; })
              .then(function () { test.disabled = modes.disabled = false; });
          }, 'ps-probe-test');
          test.setAttribute('aria-label', '测试 ' + (p.label || p.id));
          const result = add(row, 'div', 'ps-probe-result');
          result.setAttribute('role', 'status');
          modes.disabled = test.disabled = !p.enabled || !choices.length;
          if (!p.enabled) result.textContent = '已停用';
        });
      }).catch(function (error) { if (alive && read === registryRead) notice(error.message); });
    }
    const library = add(drawer, 'section', 'ps-section');
    add(library, 'h3', '', '自定义角色图库');
    const pathLabel = add(library, 'code');
    const packModes = add(library, 'p');
    const libButtons = add(library, 'div', 'ps-actions');
    button(libButtons, '准备目录', function () { write({action: 'prepare_packs_dir'}, '图库目录已就绪'); });
    button(libButtons, '刷新图库', function () {
      write({action: 'refresh_packs'}, '图库已刷新', function () { assetVersion++; });
    });
    const feedback = add(room, 'div', 'ps-feedback');
    feedback.setAttribute('role', 'status');
    const details = document.createElement('div');
    details.className = 'ps-details';
    let data = null, alive = true, selected = null, assetVersion = 0;
    let timer = null, reading = 0, pendingWrites = 0, writes = Promise.resolve();
    let acting = null, queue = [], audio = null, drag = null;
    let frameId = 0, previousTime = null, noticeTimer = null;
    let seats = [];
    let chatPanel, conversation, chatTicket = 0, chatBusy = false, castKey = '', nextChat = 45;
    const pendingChats = [];
    const actors = new Map(), tapped = new Map();
    function notice(text) {
      if (!alive) return;
      feedback.textContent = text;
      clearTimeout(noticeTimer);
      noticeTimer = setTimeout(function () { feedback.textContent = ''; }, 3500);
    }
    function refresh() {
      const seq = ++reading;
      clearTimeout(timer);
      return api('/api/pet').then(function (next) {
        if (!alive || reading !== seq) return;
        data = next;
        render();
      }).catch(function (err) { if (seq === reading) notice(err.message); }).then(function () {
        if (!alive || reading !== seq || pendingWrites || !data || !data.enabled) return;
        const delay = Math.max(0.5, Number(data.config.poll_interval_sec) || 2);
        timer = setTimeout(refresh, Math.min(300000, delay * 1000));
      });
    }
    function write(body, message, accepted) {
      clearTimeout(timer);
      reading++;
      pendingWrites++;
      writes = writes.then(function () {
        return api('/api/pet', body).then(function (res) {
          if (alive && body.action === 'disable' && data) {
            clearTimeout(timer);
            data.enabled = data.config.enabled = false;
            if (res.daemon) data.daemon = res.daemon;
            render();
          }
          if (alive && accepted) accepted(res);
          if (message) notice(message);
        }).catch(function (err) { notice(err.message); });
      }).then(function () {
        pendingWrites--;
        if (alive && !pendingWrites) return refresh();
      });
      return writes;
    }
    function changeConfig(config) { return write({action: 'config', config: config}); }
    function copy(text, trigger) {
      function fallback() {
        const ta = add(shell, 'textarea', 'ps-clipboard');
        ta.value = text;
        ta.select();
        const ok = document.execCommand('copy');
        ta.remove();
        trigger.focus();
        if (!ok) throw new Error('剪贴板不可用');
      }
      const attempt = navigator.clipboard && navigator.clipboard.writeText ?
        navigator.clipboard.writeText(text).catch(fallback) : Promise.resolve().then(fallback);
      attempt.then(function () { notice('片段已复制'); }).catch(function (err) { notice(err.message); });
    }
    function unlockAudio() {
      try {
        const Context = window.AudioContext || window.webkitAudioContext;
        if (Context && !audio) audio = new Context();
        if (audio && audio.state === 'suspended') audio.resume().catch(function () {});
      } catch (err) { /* 当前浏览器不支持轻铃。 */ }
    }
    function chime() {
      if (!data || !data.config.sound_enabled || !audio || audio.state !== 'running') return;
      const oscillator = audio.createOscillator(), gain = audio.createGain(), t = audio.currentTime;
      oscillator.frequency.setValueAtTime(784, t);
      oscillator.frequency.setValueAtTime(1046, t + 0.12);
      gain.gain.setValueAtTime(0.0001, t);
      gain.gain.exponentialRampToValueAtTime(0.065, t + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.42);
      oscillator.connect(gain);
      gain.connect(audio.destination);
      oscillator.start(t);
      oscillator.stop(t + 0.43);
    }

    const familyNames = {gemini: 'Gemini 娘', gpt: 'GPT 龙娘', deepseek: 'DeepSeek 娘',
      claude: 'Claude 娘', qwen: 'Qwen 娘', glm: 'GLM 娘', kimi: 'Kimi 娘',
      minimax: 'MiniMax 娘', grok: 'Grok 娘', doubao: '豆包娘'};
    function backdropCard(id, card) {
      if (card) return {id: id, name: card.name, state: 'offline', pack_id: card.pack_id, quota: null};
      const pack = own(data.packs, id);
      const family = own(familyNames, id);
      if (pack || family) return {id: id, name: pack && pack.name || family || id,
        state: 'offline', pack_id: pack ? id : 'generic', quota: null, sources: []};
      const bound = own(data.config.pack_bindings, id);
      return {id: id, name: (id === 'antigravity' ? 'Antigravity' : id === 'codex' ? 'Codex' : id),
        state: 'offline', pack_id: bound && own(data.packs, bound) ? bound : 'generic', quota: null};
    }
    function position(actor) {
      const x = actor.x * 100;
      actor.anchor.style.left = actor.overlay.style.left = x + '%';
      actor.anchor.style.top = actor.overlay.style.top = (actor.y * 100) + '%';
      actor.overlay.style.setProperty('--ps-actor-x', x + 'cqw');
      actor.overlay.style.setProperty('--ps-actor-y', (actor.y * 56.25) + 'cqw');
      actor.overlay.classList.toggle('ps-high', actor.y < 0.48);
      actor.anchor.style.zIndex = String(drag && drag.actor === actor && drag.moved ? 1100 : Math.round(actor.y * 1000));
    }
    function loadVersionedImage(image, url) {
      const src = url + (assetVersion ? '/v/' + assetVersion : '');
      if (image.dataset.source === src) return;
      image.dataset.source = src;
      image.src = src;
    }
    function loadStudioImage(image, name) {
      loadVersionedImage(image, '/api/pet/studio/' + name);
    }
    function syncStudioActor(actor) {
      const desk = actor.desk, station = actor.station;
      if (actor.deskLayout !== desk) {
        actor.deskLayout = desk;
        viewport.style.setProperty('--ps-cols', String(desk.columns));
        station.style.left = desk.x * 100 + '%';
        station.style.top = desk.y * 100 + '%';
        station.style.zIndex = String(Math.round(desk.y * 1000) + 1);
      }
      const pack = actor.pack;
      const packDesk = pack && pack.desk && assetUrl(pack, pack.desk);
      const roleDesk = (data.studio_desks || []).indexOf(actor.id) >= 0;
      if (packDesk) loadVersionedImage(actor.deskArt, packDesk);
      else if (roleDesk) loadStudioImage(actor.deskArt, 'desk/' + encodeURIComponent(actor.id));
      else loadStudioImage(actor.deskArt, 'desk');
      station.classList.toggle('ps-custom-desk', !!(packDesk || roleDesk ||
        (data.custom_bg_active && data.custom_bg_active.desk)));
      const seated = !!actor.seated && !(drag && drag.actor === actor && drag.moved);
      if (actor.wasSeated !== seated) {
        actor.wasSeated = seated;
        actor.anchor.classList.toggle('ps-seated', seated);
        actor.overlay.classList.toggle('ps-seated', seated);
      }
      const state = realWork(actor) ? actor.card.state :
        actor.shift && actor.shift.phase === 'working' ? 'overtime' :
        actor.demoWorking && seated ? 'working' : '';
      const label = actor.card.name + (state ? ' · ' + (state === 'overtime' ? '加班中' : names[state]) : '');
      if (station.dataset.state !== state) station.dataset.state = state;
      if (actor.deskLabel.textContent !== label) actor.deskLabel.textContent = label;
    }
    function face(actor, dx) {
      // 素材默认向右，只有承载角色图的 mover 负责镜像；气泡有独立的 overlay。
      if (Math.abs(dx) > 0.001) actor.mover.dataset.facing = dx > 0 ? 'right' : 'left';
    }
    function say(actor, words) {
      actor.bubble.textContent = words;
      actor.overlay.classList.toggle('ps-speaking', !!words);
    }
    function pressureLine(load) {
      const labels = load.labels;
      if (load.level === 2) return labels.length > 1 ?
        labels[0] + ' 和 ' + labels[1] + ' 两边都在催我，要分身啦！' : '两个任务一起跑，笔尖都要冒烟啦！';
      if (load.level === 3) return load.count + ' 个任务挤在一起，先接住哪一个呀？';
      if (load.level === 4) return '同时忙 ' + load.count + ' 个任务，眼前都在转圈圈……';
      return '呼……刚才的 ' + load.peak + ' 个任务总算全部搞定，先坐下喘口气～';
    }
    function clearPressureLine(actor) {
      const load = actor.load;
      if (load.words && actor.bubble.textContent === load.words) say(actor, '');
      load.words = '';
    }
    function qualifiesForRelief(actor) {
      return actor && actor.load.peak >= actor.rules.relief_min_peak_tasks;
    }
    function updatePressure(actor, card, now) {
      const load = actor.load;
      const labels = [];
      let tasks = 0;
      (card.sources || []).forEach(function (s) {
        const name = s.label || s.platform;
        tasks += s.active_tasks || 0;
        if (s.active_tasks > 0 && (!s.state || s.state === 'working') && name && labels.indexOf(name) < 0)
          labels.push(name);
      });
      const count = Number.isInteger(card.active_task_count) && card.active_task_count >= 0 ?
        card.active_task_count : tasks || Number(card.state === 'working');
      if (!count && load.level === 5) return;
      if (load.level === 5) load.peak = 0;
      load.peak = Math.max(load.peak, count);
      const level = count ? Math.min(actor.rules.max_level, count) : qualifiesForRelief(actor) ? 5 : 0;
      const joined = labels.length > 1 && labels.some(name => load.labels.indexOf(name) < 0);
      if (level !== load.level) {
        clearPressureLine(actor);
        load.start = now;
        load.next = level > load.level || load.level === 5 ? now : now + actor.rules.line_cooldown_ms;
      }
      if (joined) {
        clearPressureLine(actor);
        load.next = now;
      }
      if (count) load.idleUntil = 0;
      if (!level) load.peak = 0;
      load.labels = labels;
      load.count = count;
      load.level = level;
    }
    function pressureTick(actor, now) {
      const load = actor.load;
      if (load.words && now >= load.until) clearPressureLine(actor);
      if (load.level === 5 && now >= load.start + actor.rules.relief_duration_ms) {
        load.level = load.peak = 0;
        load.idleUntil = now + 1500;
      }
      const available = !locked(actor) && !actor.chatting && !inScene(actor) && !actor.shift;
      if (available && load.level >= 2 && now >= load.next && !actor.bubble.textContent) {
        load.words = pressureLine(load);
        load.until = load.level === 5 ? load.start + actor.rules.relief_duration_ms : now + 4400;
        load.next = now + actor.rules.line_cooldown_ms;
        say(actor, load.words);
      }
      const level = available && actor.seated && !actor.player.upset && load.level ? String(load.level) : '';
      if (actor.picture.dataset.pressure !== level) actor.picture.dataset.pressure = level;
    }
    function emotion(actor, symbol) {
      if (typeof symbol !== 'string' || !symbol || symbol.length > 12) return;
      const particle = add(actor.node, 'span', 'ps-emotion', symbol);
      particle.setAttribute('aria-hidden', 'true');
      particle.addEventListener('animationend', function () { particle.remove(); });
    }
    function cancelChat() {
      chatTicket++; chatBusy = false;
      pendingChats.length = 0;
      if (conversation) conversation.stop();
    }
    function busyCast(cast) {
      return acting || cast.some(function (id) {
        const a = actors.get(id);
        return a && (locked(a) || a.shift || a.cheering || a.release || a.load.level === 5);
      });
    }
    function chat(trigger, first, explicit, second) {
      if (!alive || !data || !conversation || seats.length < 2 ||
          (!explicit && (!data.enabled || document.hidden))) return;
      const cast = seats.filter(function (id) {
        const a = actors.get(id);
        return explicit || trigger !== 'idle' || (!realWork(a) && !a.shift && !a.release && !a.cheering && a.x >= .57);
      });
      if (cast.length < 2) return;
      if (busyCast(cast) || (!explicit && (chatBusy || conversation.active))) {
        if (explicit) { notice('这一幕结束后再试演'); return; }
        if (trigger !== 'idle' && pendingChats.length < 8 &&
            !pendingChats.some(function (q) { return q[0] === trigger && q[1] === first && q[3] === second; }))
          pendingChats.push([trigger, first, false, second]);
        return;
      }
      if (second && cast.indexOf(second) >= 0) { cast.splice(cast.indexOf(second), 1); cast.unshift(second); }
      if (first && cast.indexOf(first) >= 0) { cast.splice(cast.indexOf(first), 1); cast.unshift(first); }
      if (explicit) cancelChat();
      const ticket = ++chatTicket;
      chatBusy = true;
      nextChat = 70 + Math.random() * 40;
      return api('/api/pet', {action: 'dialogue', cast_ids: cast, trigger: trigger,
        mode: data.enabled ? 'auto' : 'local'}).then(function (reply) {
        if (alive && ticket === chatTicket && (explicit || data.enabled)) conversation.play(reply.timeline);
      }).catch(function (err) { if (alive && explicit && ticket === chatTicket) notice(err.message); })
        .then(function () { if (ticket === chatTicket) chatBusy = false; });
    }
    function attachDialogue() {
      if (!alive || conversation || !window.MemHubPetDialogue) return;
      const module = window.MemHubPetDialogue;
      conversation = module.timeline(function (line, symbol) {
        const actor = actors.get(line.platform);
        if (!actor || locked(actor)) return;
        actor.chatting = true;
        say(actor, line.text);
        emotion(actor, symbol);
        actor.player.request(actor.mode === 'crosspet' ? line.pose : fallbackPose(line.pose));
      }, function (id) {
        const actor = actors.get(id);
        if (actor && actor.chatting) { actor.chatting = false; if (!locked(actor)) say(actor, ''); }
      });
      chatPanel = module.controls(dialoguePanel, add, button, function (cast) {
        changeConfig({stage_cast: cast});
      }, function () {
        if (seats.length >= 2) { toggleDrawer(false); chat('idle', null, true); }
      }, function (body, accepted) { return write(body, '动态台词设置已保存', accepted); });
      if (data) chatPanel.update(data, seats);
    }
    function fallbackPose(pose) {
      if (['happy', 'proud', 'forgiven'].indexOf(pose) >= 0) return 'done';
      if (pose === 'asking' || pose === 'surprised') return 'waiting_input';
      if (pose === 'delegating') return 'supervise';
      if (['thinking', 'reading', 'writing', 'running', 'drawing', 'searching'].indexOf(pose) >= 0) return 'working';
      return 'idle';
    }
    function look(actor, other) {
      const direction = other ? Math.sign(other.x - actor.x) : 0;
      if (actor.look === direction) return;
      actor.look = direction;
      actor.mover.style.setProperty('--ps-look', (3 * direction) + 'deg');
    }
    function hideDetails() {
      if (selected && actors.has(selected)) actors.get(selected).anchor.classList.remove('ps-selected');
      selected = null;
      details.remove();
    }
    function select(actor) {
      if (drag && drag.moved) return;
      hideDetails();
      selected = actor.id;
      actor.anchor.classList.add('ps-selected');
      actor.overlay.appendChild(details);
      showDetails();
    }
    function makeActor(id) {
      const anchor = add(field, 'div', 'ps-anchor');
      const station = add(field, 'div', 'ps-workstation');
      const deskArt = studioImage(station, 'ps-desk-art');
      const deskLabel = add(station, 'span', 'ps-desk-label');
      const overlay = add(viewport, 'div', 'ps-overlay');
      anchor.dataset.platform = station.dataset.platform = overlay.dataset.platform = id;
      const node = button(anchor, '', function (e) {
        if (e.detail && actor.blockClick) { actor.blockClick = false; return; }
        select(actor);
        if (data.config.sound_enabled) unlockAudio();
        if (!petActor(actor)) return;
        if (data.enabled) {
          const time = Date.now();
          write({action: 'interact', script: 'petted', platform: actor.card.primary_platform || id}, '', function (res) {
            tapped.set(id, time);
            if (res && res.id) seen.set(res.id, Date.now() / 1000 + 180);
            drawCast();
            chat('pat', id, false);
          });
        }
      }, 'ps-actor');
      const bubble = add(overlay, 'span', 'ps-bubble');
      const mover = add(node, 'span', 'ps-mover');
      const picture = add(mover, 'span', 'ps-picture');
      const tag = add(node, 'span', 'ps-tag');
      const actor = {id: id, node: node, anchor: anchor, mover: mover, tag: tag, bubble: bubble,
        load: {level: 0, peak: 0, labels: []},
        overlay: overlay, station: station, deskArt: deskArt, deskLabel: deskLabel,
        picture: picture, player: null, mode: null, x: null, y: null,
        roam: null, rest: 1 + Math.random() * 3, touching: false, fall: null, blockClick: false,
        look: null, glance: null, glanceTime: 0, lastState: null};
      anchor.addEventListener('mouseenter', function () { select(actor); });
      function leave(e) {
        if (selected === id && !anchor.contains(document.activeElement) && !overlay.contains(document.activeElement) &&
            !anchor.contains(e.relatedTarget) && !overlay.contains(e.relatedTarget)) hideDetails();
      }
      anchor.addEventListener('mouseleave', leave);
      overlay.addEventListener('mouseleave', leave);
      node.addEventListener('focus', function () { select(actor); });
      anchor.addEventListener('focusout', function (e) {
        if (selected === id && !anchor.contains(e.relatedTarget) && !overlay.contains(e.relatedTarget)) hideDetails();
      });
      node.addEventListener('pointerdown', function (e) {
        if (e.button !== 0 || drag) return;
        actor.blockClick = false;
        const bounds = field.getBoundingClientRect();
        drag = {actor: actor, pointer: e.pointerId, startX: e.clientX, startY: e.clientY,
          x: actor.x, y: actor.y, left: bounds.left || 0, width: Math.max(1, bounds.width), height: Math.max(1, bounds.height),
          moved: false, lastX: e.clientX, lastY: e.clientY, time: e.timeStamp};
        node.setPointerCapture(e.pointerId);
      });
      node.addEventListener('pointermove', function (e) {
        if (!drag || drag.actor !== actor || drag.pointer !== e.pointerId) return;
        const dx = e.clientX - drag.startX, dy = e.clientY - drag.startY;
        if (!drag.moved && Math.abs(dx) + Math.abs(dy) < 5) return;
        if (!drag.moved) {
          drag.moved = true;
          cancelChat();
          if (inScene(actor)) finishScene();
          hideDetails();
          actor.touching = false;
          actor.seated = false;
          actor.roam = actor.fall = null;
          say(actor, '');
          actor.player.request('raised');
          anchor.classList.add('ps-dragging');
        }
        actor.x = clamp(drag.x + dx / drag.width);
        actor.y = clamp(drag.y + dy / drag.height);
        station.classList.toggle('ps-drop-target', (e.clientX - drag.left) / drag.width < 0.54 && !realWork(actor));
        const tilt = Math.max(-12, Math.min(12, (e.clientX - drag.lastX) * 0.6));
        anchor.style.setProperty('--ps-tilt', tilt + 'deg');
        if (actor.player.drag) {
          const seconds = Math.max(1 / 240, (e.timeStamp - drag.time) / 1000 || 1 / 60);
          const sign = mover.dataset.facing === 'left' ? -1 : 1;
          const shook = actor.player.drag(sign * (e.clientX - drag.lastX) / seconds, (e.clientY - drag.lastY) / seconds);
          if (shook === true && !drag.counted && data.enabled) {
            drag.counted = true;
              write({action: 'interact', script: 'shaken', platform: actor.card.primary_platform || id});
          }
        }
        drag.lastX = e.clientX;
        drag.lastY = e.clientY;
        drag.time = e.timeStamp;
        position(actor);
      });
      function drop(e) {
        if (!drag || drag.actor !== actor || drag.pointer !== e.pointerId) return;
        const moved = drag.moved;
        const x = ((typeof e.clientX === 'number' ? e.clientX : drag.lastX) - drag.left) / drag.width;
        drag = null;
        if (!moved) return;
        if (actor.player.drag) actor.player.drag(0, 0);
        actor.blockClick = true;
        anchor.classList.remove('ps-dragging');
        anchor.style.removeProperty('--ps-tilt');
        station.classList.remove('ps-drop-target');
        releaseActor(actor, e.type === 'pointerup', x);
        position(actor);
      }
      ['pointerup', 'pointercancel', 'lostpointercapture'].forEach(function (event) { node.addEventListener(event, drop); });
      return actor;
    }
    function petActor(actor, finished) {
      if (actor.touching || actor.fall || (drag && drag.moved && drag.actor === actor)) return false;
      actor.touching = true;
      actor.roam = null;
      say(actor, '收到你的摸摸啦！');
      chime();
      actor.player.once('touch_head', function () {
        actor.touching = false;
        actor.rest = 2;
        say(actor, '');
        if (finished) finished();
      });
      return true;
    }
    function effectiveState(card) {
      const tap = tapped.get(card.id);
      const stamp = card.last_active_at || (card.last_activity && card.last_activity.created_at);
      if (tap && card.state === 'done' && stamp != null && stamp <= tap / 1000) return 'idle';
      return card.state;
    }
    function removeActor(actor) {
      if (drag && drag.actor === actor) drag = null;
      if (selected === actor.id) hideDetails();
      actor.player.destroy();
      actor.anchor.remove();
      actor.overlay.remove();
      actor.station.remove();
    }
    function drawCast() {
      if (!data) return;
      const cards = new Map(), hidden = data.config.hidden_platforms || [];
      const snapshot = data.snapshot || {};
      const characters = data.enabled ? snapshot.characters || [] : [];
      const models = characters.filter(function (c) {
        const actor = actors.get(c.id);
        return c.visible === true || (qualifiesForRelief(actor) && c.active_task_count === 0);
      });
      const platforms = snapshot.platforms || [];
      const chosen = data.config.stage_cast || [];
      if (!chosen.length) (models.length ? models : platforms).forEach(function (card) {
        if (data.enabled && hidden.indexOf(card.id) < 0 && (card.state !== 'offline' ||
            qualifiesForRelief(actors.get(card.id)))) cards.set(card.id, card);
      });
      function include(id, preview) {
        if (!id || cards.has(id) || hidden.indexOf(id) >= 0) return;
        const manualRole = chosen.indexOf(id) >= 0 && (own(data.packs, id) || own(familyNames, id));
        const card = characters.find(function (c) { return c.id === id; }) ||
          (!manualRole && platforms.find(function (c) { return c.id === id; }));
        cards.set(id, card && !preview ? card : backdropCard(id, card));
      }
      chosen.forEach(function (id) { include(id, !data.enabled); });
      if (!cards.size && !chosen.length) {
        include('antigravity', true);
        include('codex', true);
      }
      // 临时加入督工试演的角色也可被拖走，留到她手里的互动结束。
      if (!chosen.length) actors.forEach(function (actor, id) {
        if ((drag && drag.moved && drag.actor === actor) || actor.shift || actor.release)
          include(id, !data.enabled);
      });
      if (acting) [acting.from_platform, acting.to_platform, acting.platform].forEach(function (id) { include(id, !data.enabled); });
      actors.forEach(function (actor, id) {
        if (!cards.has(id)) { removeActor(actor); actors.delete(id); }
      });
      seats = seats.filter(function (id) { return cards.has(id); });
      cards.forEach(function (card, id) { if (seats.indexOf(id) < 0) seats.push(id); });
      const nextCast = JSON.stringify([data.enabled, seats]);
      if (nextCast !== castKey) { castKey = nextCast; cancelChat(); }
      const columns = Math.max(2, Math.ceil(seats.length / 2));
      seats.forEach(function (id, index) {
        let card = cards.get(id);
        if (data.enabled && !card.sources && chosen.length) {
          // 手选平台工位按该平台聚合各模型；默认模型工位直接使用角色快照。
          let tasks = 0;
          characters.forEach(function (model) {
            (model.sources || []).forEach(function (source) {
              if (source.platform === id) tasks += source.active_tasks || 0;
            });
          });
          if (tasks) card = Object.assign({}, card, {active_task_count: tasks});
        }
        let actor = actors.get(id);
        if (!actor) { actor = makeActor(id); actors.set(id, actor); }
        const row = Math.floor(index / columns), col = index % columns;
        const x = columns === 2 ? [.16, .38][col] : columns === 3 ? [.12, .29, .45][col] :
          .04 + .48 * (col + .5) / columns;
        actor.desk = {x: x, y: row ? .95 : .78, row: row, col: col, columns: columns};
        actor.home = {x: .59 + .32 * (col + .5) / columns, y: .80 + row * .11 + (col % 2) * .025};
        actor.card = card;
        const pack = own(data.packs, card.pack_id) || data.packs.generic;
        actor.pack = pack;
        const rules = pack && pack.crosspet && pack.crosspet.workload;
        actor.rules = Object.assign({}, legacyWorkload, rules, data.workload);
        actor.rules.level_poses = Object.assign({}, legacyWorkload.level_poses,
          rules && rules.level_poses, data.workload && data.workload.level_poses);
        if (!data.enabled) {
          clearPressureLine(actor);
          actor.load = {level: 0, peak: 0, labels: []};
        } else updatePressure(actor, card, stageTime());
        actor.tag.textContent = card.name;
        actor.node.dataset.state = effectiveState(card);
        actor.node.setAttribute('aria-label', card.name + '，' + names[effectiveState(card)] + '，点击摸头');
        const mode = pack && pack.mode === 'crosspet' && window.MemHubCrossPetPlayer ? 'crosspet' : 'vpet';
        if (actor.mode !== mode) {
          if (actor.player) actor.player.destroy();
          if (actor.touching) { actor.touching = false; say(actor, ''); }
          const factory = mode === 'crosspet' ? window.MemHubCrossPetPlayer : window.MemHubPetPlayer;
          actor.player = factory.create(actor.picture, assetUrl, function (symbol) { emotion(actor, symbol); });
          actor.mode = mode;
        }
        actor.player.setPack(pack, assetVersion, actor.rules);
        if (actor.player.setActivity) actor.player.setActivity(card);
        if (actor.fall || (drag && drag.actor === actor && drag.moved)) actor.player.request('raised');
        if (actor.x === null) {
          actor.mover.dataset.facing = 'right';
          look(actor, null);
          actor.x = actor.home.x; actor.y = actor.ground = actor.home.y;
          if (actor.load.level >= 2) seat(actor);
          position(actor);
        }
        const nextState = restingState(actor);
        const lowQuota = (card.sources || [card]).some(function (source) {
          return quotaItems(source.quota, source.platform || card.id, card.id).some(function (q) {
            return Number.isFinite(q.remaining_percent) && q.remaining_percent >= 0 && q.remaining_percent <= 10;
          });
        });
        if (actor.lastState !== nextState) {
          if (actor.lastState !== null && inScene(actor) && (realWork(actor) || nextState === 'done')) acting.interrupted = true;
          if (realWork(actor)) {
            if (actor.chatting || chatBusy || conversation && conversation.active) cancelChat();
            if (actor.shift || actor.release || actor.cheering) say(actor, '');
            actor.shift = actor.release = actor.roam = actor.cheering = null;
          } else if (nextState === 'done' && actor.load.level !== 5) {
            if (actor.shift || actor.release || actor.complaintUntil) say(actor, '');
            actor.complaintUntil = 0;
            actor.shift = actor.release = null;
            actor.cheering = 'arriving';
          }
        }
        if (data.enabled && actor.lastState !== null && actor.load.level !== 5) {
          if (nextState === 'done' && actor.lastState !== 'done') chat('done', id, false);
          else if (lowQuota && !actor.lowQuota) chat('quota_low', id, false);
        }
        actor.lowQuota = lowQuota;
        actor.lastState = nextState;
        syncStudioActor(actor);
      });
      if (chatPanel) chatPanel.update(data, seats);
      if (selected) showDetails();
    }
    function restingState(actor) {
      const state = effectiveState(actor.card);
      return state === 'offline' ? 'idle' : state;
    }
    function walk(actor, goal, dt, width, height) {
      const dx = goal.x - actor.x, dy = goal.y - actor.y;
      const distance = Math.hypot(dx * width, dy * height);
      if (distance < 0.8) return true;
      actor.player.request('move');
      if (actor.player.action !== 'move' || actor.player.phase === 'end') return false;
      face(actor, dx);
      const speed = Math.max(60, Math.min(118, width * 0.115));
      const step = Math.min(1, speed * dt / distance);
      actor.x += dx * step;
      actor.y += dy * step;
      position(actor);
      return step === 1;
    }
    function inScene(actor) {
      return acting && (acting.from_platform === actor.id || acting.to_platform === actor.id);
    }
    function realWork(actor) {
      return actor.card.state === 'working' || actor.card.state === 'waiting_input';
    }
    function stageTime() {
      return typeof performance !== 'undefined' ? performance.now() : previousTime || 0;
    }
    const protests = {
      codex: ['……加钱。', 'annoyed'], gpt: ['……加钱。', 'annoyed'],
      dsh: ['我这碗白饭还没吃完呢！', 'puffed'], deepseek: ['我这碗白饭还没吃完呢！', 'puffed'],
      claude: ['请问这符合劳工法吗……', 'asking'],
      antigravity: ['喵呜！才不要加班！', 'sulk'], gemini: ['喵呜！才不要加班！', 'sulk'],
      glm: ['加班费按 token 双倍算哦～', 'thinking'], grok: ['行吧，老板你说了算', 'tired'],
      kimi: ['乐谱还没练完呢…', 'surprised'], qwen: ['加班要配双倍奶茶才行～', 'puffed'],
      doubao: ['呜呜被抓来干活啦', 'sulk'], minimax: ['加场戏要加片酬！', 'proud']
    };
    function seat(actor) {
      if (actor.seated && actor.x === actor.desk.x && actor.y === actor.desk.y) return;
      actor.x = actor.desk.x; actor.y = actor.ground = actor.desk.y;
      actor.seated = true;
      face(actor, .1);
      position(actor);
    }
    function finishShift(actor, early, now) {
      actor.shift = null;
      actor.seated = false;
      if (actor.touching) {
        actor.touching = false;
        actor.player.request('raised');
      }
      actor.release = {until: now + 1600, pose: early ? 'happy' : 'tired'};
      actor.player.request(actor.mode === 'crosspet' ? actor.release.pose : early ? 'done' : 'idle');
      say(actor, early ? '终于下班啦！' : '总算熬到下班了…');
      emotion(actor, early ? '✨' : '💤');
      actor.roam = actor.home;
    }
    function protest(actor) {
      const baseId = String(actor.id || '').split('_')[0];
      const line = own(protests, actor.id) || own(protests, baseId) || ['被抓来强制加班了…', 'annoyed'];
      say(actor, line[0]);
      actor.player.request(actor.mode === 'crosspet' ? line[1] :
        ['annoyed', 'puffed', 'proud'].indexOf(line[1]) >= 0 ? 'supervise' : 'waiting_input');
    }
    function releaseActor(actor, dropped, dropX) {
      const now = stageTime();
      actor.seated = false;
      actor.roam = actor.fall = null;
      if (!dropped) {
        // 失去指针捕获时只恢复原活动，不触发上下班。
        if (actor.shift) {
          seat(actor);
          if (actor.shift.phase === 'protest') protest(actor);
        }
      } else if (realWork(actor)) {
        if (dropX >= .54) {
          say(actor, '活还没干完，溜不掉呀！');
          actor.complaintUntil = now + 2400;
          emotion(actor, '💦');
        }
        actor.y = actor.ground = Math.max(.77, Math.min(.94, actor.y));
      } else if (dropX < .54 && !actor.cheering) {
        if (!actor.shift) {
          actor.release = null;
          actor.shift = {phase: 'protest', start: now + 2200, end: now + 32200};
          emotion(actor, actor.id === 'claude' || actor.id === 'doubao' ? '💦' : '💢');
        }
        seat(actor);
        if (actor.shift.phase === 'protest') protest(actor);
      } else if (actor.shift) {
        actor.x = Math.min(.91, Math.max(.59, dropX));
        actor.y = actor.ground = actor.home.y;
        finishShift(actor, true, now);
      } else {
        actor.x = Math.min(.91, Math.max(.59, dropX));
        actor.ground = Math.max(.77, Math.min(.94, actor.ground));
        actor.fall = {velocity: 0};
      }
      position(actor);
      syncStudioActor(actor);
    }
    const breaks = {drink: '☕', stretch: '🌿', yawn: '💤', hum: '♪'};
    const breakPoses = Object.keys(breaks);
    function restInLounge(actor) {
      actor.rest = 3 + Math.random() * 5;
      if (actor.card.state === 'error') return;
      actor.player.request('idle');
      const pose = actor.player.idleActivity ? actor.player.idleActivity(breakPoses) :
        breakPoses[Math.floor(Math.random() * breakPoses.length)];
      if (!pose) return;
      if (!actor.player.idleActivity && actor.mover.animate &&
          !(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches)) {
        const motion = pose === 'stretch' ? {scale: '.98 1.04'} : {rotate: pose === 'hum' ? '-4deg' : '4deg'};
        actor.breakMotion = actor.mover.animate([{}, motion, {}], {duration: 950, easing: 'ease-in-out'});
      }
      emotion(actor, breaks[pose]);
    }
    function ordinary(actor, dt, w, h, now) {
      if (actor.shift) {
        seat(actor);
        if (actor.shift.phase === 'working') actor.player.request(actor.mode === 'crosspet' ? 'swamped' : 'working');
        else if (!actor.bubble.textContent) protest(actor);
        return;
      }
      const level = actor.load.level;
      if (level === 5 || (!level && now < actor.load.idleUntil)) {
        actor.seated = true;
        actor.player.request(level === 5 && actor.mode === 'crosspet' ? actor.rules.relief_pose : 'idle');
        return;
      }
      if (realWork(actor) || actor.cheering) {
        actor.roam = null;
        if (walk(actor, actor.desk, dt, w, h)) {
          seat(actor);
          let action = realWork(actor) ? actor.card.state : 'done';
          if (actor.mode === 'crosspet' && action === 'working') {
            const rules = actor.rules;
            if (level === 4) {
              const index = Math.floor((now - actor.load.start) / rules.overload_interval_ms) % 2;
              action = rules.overload_poses[index];
            } else action = rules.level_poses[level] || action;
          }
          actor.player.request(action);
          if (actor.cheering === 'arriving') {
            actor.cheering = now + 2400;
            emotion(actor, '✨');
          } else if (actor.cheering && now >= actor.cheering) {
            actor.cheering = null;
            actor.roam = actor.home;
          }
        } else actor.seated = false;
        return;
      }
      actor.seated = false;
      if (actor.release) {
        if (now < actor.release.until) return;
        actor.release = null;
        say(actor, '');
      }
      if (!actor.roam && (actor.x < .59 || actor.x > .91 || actor.y < .77 || actor.y > .94)) actor.roam = actor.home;
      if (actor.roam) {
        if (walk(actor, actor.roam, dt, w, h)) {
          actor.roam = null;
          restInLounge(actor);
        }
        actor.ground = actor.y;
      } else {
        actor.player.request(actor.card.state === 'error' ? 'error' : 'idle');
        actor.rest -= dt;
        if (actor.rest <= 0) actor.roam = {x: .59 + Math.random() * .32, y: .77 + Math.random() * .17};
      }
    }
    function locked(actor) { return actor.touching || actor.fall || (drag && drag.actor === actor); }
    function tick(now) {
      if (!alive) return;
      const dt = previousTime === null ? 0 : Math.min(.08, (now - previousTime) / 1000);
      previousTime = now;
      const w = Math.max(1, field.clientWidth), h = Math.max(1, field.clientHeight);
      actors.forEach(function (actor) {
        if (actor.breakMotion && (actor.breakMotion.playState === 'finished' || locked(actor) ||
            actor.chatting || actor.shift || realWork(actor) || inScene(actor))) {
          actor.breakMotion.cancel();
          actor.breakMotion = null;
        }
        if (actor.shift && now >= actor.shift.end) finishShift(actor, false, now);
        else if (actor.shift && actor.shift.phase === 'protest' && now >= actor.shift.start) {
          actor.shift.phase = 'working';
          say(actor, '');
        }
        if (actor.complaintUntil && now >= actor.complaintUntil) {
          actor.complaintUntil = 0;
          say(actor, '');
        }
        if (actor.fall) {
          actor.fall.velocity += 1700 * dt;
          actor.y = Math.min(actor.ground, actor.y + actor.fall.velocity * dt / h);
          position(actor);
          if (actor.y >= actor.ground) {
            actor.fall = null; actor.rest = 1.5;
            if (actor.mover.animate) actor.mover.animate([
              {scale: '1.07 .935'}, {scale: '.97 1.03', offset: .42}, {scale: '1 1'}
            ], {duration: 360});
          }
        }
        pressureTick(actor, now);
        if (!locked(actor) && !actor.chatting && !inScene(actor)) ordinary(actor, dt, w, h, now);
      });
      if (acting) advanceScene(dt, w, h);
      else nextScene();
      if (data && data.enabled && !acting && conversation && !document.hidden && seats.length >= 2) {
        nextChat -= dt;
        if (!chatBusy && !conversation.active) {
          if (pendingChats.length) chat.apply(null, pendingChats.shift());
          else if (nextChat <= 0) chat('idle', null, false);
        }
      }
      actors.forEach(function (actor) {
        syncStudioActor(actor);
        const player = actor.player;
        if (player.tick) player.tick(dt);
      });
      frameId = requestAnimationFrame(tick);
    }
    function showDetails() {
      clear(details);
      const actor = actors.get(selected);
      if (!actor || !actor.card) return;
      const card = actor.card;
      const sources = card.sources || [];
      details.classList.toggle('ps-model-details', !!sources.length);
      const heading = add(details, 'div', 'ps-identity');
      add(heading, 'strong', '', card.name);
      add(heading, 'span', 'ps-state', names[effectiveState(card)]);
      const recent = card.last_activity;
      if (recent) {
        const when = new Date(recent.created_at * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
        add(heading, 'small', '', '最近活动 · ' + (recent.tool_name || names[recent.state] || '') + ' ' + when);
      }
      if (effectiveState(card) === 'done') button(heading, '清除提醒', function () {
        const time = Date.now();
        write({action: 'emit', platform: card.primary_platform || card.id, clear_done: true}, '已清除完成提醒', function () {
          tapped.set(card.id, time);
          drawCast();
        });
      });
      if (!sources.length) { quotaRows(details, quotaItems(card.quota, card.id)); return; }
      sources.forEach(function (source) {
        const group = add(details, 'div', 'ps-source');
        add(group, 'strong', '', (source.label || source.platform) + ' · ' + source.active_tasks + ' 个任务');
        quotaRows(group, quotaItems(source.quota, source.platform, card.id));
      });
      if (sources.length > 1 && card.active_task_count > 0) {
        add(details, 'div', 'ps-task-total', '正在处理 ' + card.active_task_count + ' 个任务……');
      }
    }

    function finishScene() {
      const scene = acting;
      acting = null;
      [scene.from_platform, scene.to_platform].forEach(function (id) {
        const actor = actors.get(id);
        if (!actor) return;
        if (!actor.touching && !actor.complaintUntil) say(actor, '');
        actor.anchor.classList.remove('ps-supervisor');
        actor.demoWorking = false;
        look(actor, null);
      });
      drawCast();
      nextScene();
    }
    function advanceScene(dt, w, h) {
      if (acting.script === 'petted') {
        const pet = actors.get(acting.platform);
        if (!pet || !pet.touching) finishScene();
        return;
      }
      const source = actors.get(acting.from_platform), target = actors.get(acting.to_platform);
      if (acting.interrupted || !source || !target) { finishScene(); return; }
      if (locked(source) || locked(target)) return;
      const line = scripts[acting.script];
      const targetAction = target.mode === 'crosspet' && acting.script === 'delegate_supervise' ? 'swamped' : line[3];
      if (acting.phase === 'approach') {
        const gap = Math.min(.10, .22 / target.desk.columns);
        const beside = {x: target.desk.x + (target.desk.x > .33 ? -gap : gap), y: target.desk.y + .018};
        const ready = walk(target, target.desk, dt, w, h);
        if (ready) { seat(target); target.player.request(targetAction); }
        source.seated = false;
        const arrived = walk(source, beside, dt, w, h);
        if (!ready || !arrived) return;
        face(source, target.x - source.x);
        face(target, source.x - target.x);
        look(source, target); look(target, source);
        if (acting.script === 'delegate_supervise') {
          source.anchor.classList.add('ps-supervisor');
          source.anchor.style.setProperty('--ps-lean', (source.x < target.x ? 5 : -5) + 'deg');
          emotion(source, '💢');
          emotion(target, '💦');
          target.demoWorking = true;
        }
        acting.phase = 'talk';
        acting.remaining = 1.8;
      }
      if (acting.phase === 'talk') {
        source.player.request(line[2]);
        target.player.request(targetAction);
        if (source.player.action !== line[2] || source.player.phase !== 'loop') return;
        if (source.bubble.textContent !== line[0]) { say(source, line[0]); say(target, line[1]); chime(); }
        acting.remaining -= dt;
        if (acting.remaining <= 0) {
          source.roam = source.home; target.roam = target.home;
          finishScene();
        }
      }
    }
    function nextScene() {
      if (!alive || !data || acting || chatBusy || (conversation && conversation.active)) return;
      const hidden = data.config.hidden_platforms || [];
      const chosen = data.config.stage_cast || [];
      while (queue.length) {
        const e = queue[0];
        if (e.created_at + e.ttl_sec <= Date.now() / 1000 || (e.id && seen.has(e.id)) ||
            [e.platform, e.from_platform, e.to_platform].some(function (id) {
              return id && (hidden.indexOf(id) >= 0 || (chosen.length && chosen.indexOf(id) < 0));
            })) { queue.shift(); continue; }
        const involved = [e.platform, e.from_platform, e.to_platform].filter(Boolean);
        if (busyCast(involved)) return;
        queue.shift();
        if (e.id) seen.set(e.id, e.created_at + e.ttl_sec);
        acting = Object.assign({phase: 'approach'}, e);
        drawCast();
        if (e.script === 'petted') {
          const actor = actors.get(e.platform);
          if (actor) petActor(actor);
        } else {
          involved.forEach(function (id) { actors.get(id).roam = null; });
        }
        break;
      }
    }
    function rehearse() {
      if (!data) return;
      if (data.config.sound_enabled) unlockAudio();
      if (acting && acting.demo || queue.some(function (e) { return e.demo; })) return;
      let cast = seats;
      if (cast.length < 2 && !(data.config.stage_cast || []).length) {
        cast = ['antigravity', 'codex'].filter(function (id) {
          return (data.config.hidden_platforms || []).indexOf(id) < 0;
        });
      }
      if (cast.length < 2) { notice('请先叫两位角色来试演'); return; }
      cancelChat();
      queue.unshift({demo: true, script: 'delegate_supervise', from_platform: cast[0],
        to_platform: cast[1], created_at: Date.now() / 1000, ttl_sec: 60});
      nextScene();
    }
    function showDesktop() {
      const desktop = data.desktop || {};
      const scale = desktop.scale || data.config.desktop_scale || 1;
      desktopToggle.textContent = desktop.running ? '收回桌面' : '放出桌面';
      desktopToggle.disabled = !desktop.available && !desktop.running;
      desktopToggle.setAttribute('aria-pressed', String(!!desktop.running));
      desktopToggle.title = desktopToggle.disabled ? desktop.reason || '需要 Windows 原生浮窗运行库' :
        desktop.running ? '关闭所有桌面浮窗' : '在桌面置顶显示角色';
      desktopStatus.textContent = desktop.running ? '运行中 · PID ' + desktop.pid :
        desktop.available ? '已收回' : desktopToggle.title;
      summonMode.value = data.config.summon_mode || 'on_demand';
      const seconds = data.config.idle_hide_sec == null ? 300 : data.config.idle_hide_sec;
      if (customIdle && customIdle.value !== String(seconds)) { customIdle.remove(); customIdle = null; }
      if (seconds !== 0 && seconds !== 300 && !customIdle) {
        customIdle = add(idleHide, 'option', '', seconds + ' 秒自动退场');
        customIdle.value = String(seconds);
      }
      idleHide.value = String(seconds);
      const canConfigure = !!desktop.available && (desktop.running || data.enabled);
      resetDesktop.disabled = !canConfigure;
      scaleButtons.forEach(function (node, i) {
        node.disabled = !canConfigure;
        node.setAttribute('aria-pressed', String(scales[i] === scale));
      });
    }
    function sceneEvent(event, characters) {
      const chosen = data.config.stage_cast || [], hidden = data.config.hidden_platforms || [];
      const scene = Object.assign({}, event);
      ['platform', 'from_platform', 'to_platform'].forEach(function (key) {
        const platform = event[key];
        if (!platform || hidden.indexOf(platform) >= 0 || chosen.indexOf(platform) >= 0) return;
        let latest = -1;
        characters.forEach(function (card) {
          if (!card.visible || hidden.indexOf(card.id) >= 0 || (chosen.length && chosen.indexOf(card.id) < 0)) return;
          (card.sources || []).forEach(function (source) {
            const stamp = source.last_active_at || 0;
            if (source.platform === platform && stamp > latest) { latest = stamp; scene[key] = card.id; }
          });
        });
      });
      return scene;
    }
    function render() {
      const daemon = data.daemon || {};
      loadStudioImage(backgrounds.day, 'day');
      loadStudioImage(backgrounds.night, 'night');
      bgPath.textContent = data.custom_bg_dir || '';
      const bgNames = {day: '日景', night: '夜景', desk: '电脑桌'};
      const custom = Object.keys(bgNames).filter(function (key) { return own(data.custom_bg_active, key); });
      bgStatus.textContent = custom.length ? '已使用自定义' + custom.map(function (k) { return bgNames[k]; }).join('、') :
        '正在使用内置插画';
      fold.disabled = sound.disabled = demo.disabled = false;
      shell.classList.toggle('ps-collapsed', !!data.config.collapsed);
      fold.textContent = data.config.collapsed ? '展开小窝' : '折叠小窝';
      fold.setAttribute('aria-expanded', String(!data.config.collapsed));
      sound.textContent = data.config.sound_enabled ? '提示音开' : '提示音关';
      sound.setAttribute('aria-pressed', String(data.config.sound_enabled));
      switcher.textContent = data.enabled ? '运行中' : '已关闭';
      switcher.title = data.enabled ? '关闭办公区' : '开启办公区';
      switcher.setAttribute('aria-label', switcher.title);
      switcher.setAttribute('aria-pressed', String(data.enabled));
      showAccess(data.config.permissions || {});
      daemonLine.textContent = data.start_error || (daemon.running ? '运行中 · PID ' + daemon.pid : '已停止');
      pathLabel.textContent = data.custom_packs_dir || '';
      const modes = {crosspet: 'CrossPet 多姿态', vpet: 'VPet / 序列帧'};
      packModes.textContent = Object.keys(data.packs).map(function (id) {
        const pack = data.packs[id];
        return (pack.name || id) + ' · ' + (modes[pack.mode] || modes.vpet);
      }).join('，');
      showDesktop();
      const snapshot = data.snapshot || {};
      const now = Date.now() / 1000;
      seen.forEach(function (expires, id) { if (expires <= now) seen.delete(id); });
      if (data.enabled) (snapshot.interactions || []).forEach(function (e) {
        if (!e.id || seen.has(e.id) || e.created_at + e.ttl_sec <= now) return;
        if (!own(scripts, e.script) && e.script !== 'petted') return;
        if (queue.some(function (queued) { return queued.id === e.id; })) return;
        const scene = sceneEvent(e, snapshot.characters || []);
        if (scene.from_platform && scene.from_platform === scene.to_platform) {
          seen.set(e.id, e.created_at + e.ttl_sec);
        } else queue.push(scene);
      });
      if (!data.enabled) {
        queue = queue.filter(function (e) { return e.demo; });
        if (acting && !acting.demo) finishScene();
      }
      drawCast();
      nextScene();
    }
    room.addEventListener('pointerdown', function (e) {
      if (!e.target.closest('.ps-anchor') && !e.target.closest('.ps-overlay')) hideDetails();
    });
    room.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') {
        if (!drawer.inert) toggleDrawer(false);
        else hideDetails();
      }
    });
    const onResize = function () { if (alive) drawCast(); };
    window.addEventListener('resize', onResize);
    fold.disabled = sound.disabled = demo.disabled = true;
    attachDialogue();
    if (document.head) [
      ['/api/pet/crosspet.js', 'MemHubCrossPetPlayer'],
      ['/api/pet/dialogue.js', 'MemHubPetDialogue']
    ].forEach(function (entry) {
      preload(entry[0], entry[1]).then(function () {
        if (alive) { attachDialogue(); if (data) drawCast(); }
      }).catch(function (err) { notice(err.message); });
    });
    refresh();
    frameId = requestAnimationFrame(tick);
    return function () {
      alive = false;
      cancelChat();
      reading++;
      clearTimeout(timer); clearTimeout(noticeTimer);
      cancelAnimationFrame(frameId);
      window.removeEventListener('resize', onResize);
      actors.forEach(removeActor);
      if (audio && audio.state !== 'closed') audio.close().catch(function () {});
      clear(container);
    };
  }
  function pause() {
    if (active) active();
    active = null;
    mounted = null;
  }
  window.MemHubPetStage = {
    mount: function (container, api) {
      if (mounted === container) return;
      pause();
      mounted = container;
      active = createStage(container, api);
    },
    pause: pause
  };
}());
