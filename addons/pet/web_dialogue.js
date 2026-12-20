/* 时间线的 delay_ms 从同一段开场算起。离开页面、换阵容、新场次均可立即撤场。 */
(function () {
  'use strict';
  const symbols = {happy: '✨', proud: '✨', joy: '✨', cheer: '✨', shy: '💗', love: '💗',
    warm: '💗', calm: '☕', curious: '❓', surprise: '❓', annoyed: '💢', playful: '♪',
    sad: '💧', tired: '💤', worried: '💦', focused: '💭', thinking: '💭'};
  function timeline(show, hide) {
    const timers = [], speakers = new Map();
    function stop() {
      timers.forEach(clearTimeout);
      timers.length = 0;
      speakers.forEach(function (_, id) { hide(id); });
      speakers.clear();
    }
    function play(lines) {
      stop();
      let end = 0;
      (Array.isArray(lines) ? lines : []).slice(0, 40).forEach(function (line) {
        if (!line || typeof line.platform !== 'string' || typeof line.text !== 'string') return;
        const when = Math.max(0, Math.min(300000, Number(line.delay_ms) || 0));
        const duration = Math.max(200, Math.min(30000, Number(line.duration_ms) || 2400));
        end = Math.max(end, when + duration);
        timers.push(setTimeout(function () {
          speakers.set(line.platform, line);
          const symbol = Object.prototype.hasOwnProperty.call(symbols, line.emotion) ? symbols[line.emotion] : line.emotion;
          show(line, symbol);
        }, when));
        timers.push(setTimeout(function () {
          if (speakers.get(line.platform) === line) {
            speakers.delete(line.platform); hide(line.platform);
          }
        }, when + duration));
      });
      if (end) timers.push(setTimeout(stop, end + 1));
    }
    return {play: play, stop: stop, get active() { return timers.length > 0; }};
  }

  function controls(parent, add, button, saveCast, chat, saveLLM) {
    const social = add(parent, 'section', 'ps-section ps-social');
    add(social, 'h3', '', '叫她出来');
    const chips = add(social, 'div', 'ps-actions ps-cast');
    const talk = button(social, '💬 聊一句', chat, 'ps-chat');
    const summary = add(social, 'p', 'ps-friendship');
    const settings = add(parent, 'details', 'ps-section ps-llm');
    add(settings, 'summary', '', '可选 LLM 动态台词设置');
    function field(label, type) {
      const row = add(settings, 'label', 'ps-llm-field');
      const input = add(row, 'input');
      input.type = type;
      add(row, 'span', '', label);
      return input;
    }
    const enabled = field('启用动态台词（默认关闭）', 'checkbox');
    const url = field('兼容接口地址', 'url');
    url.placeholder = 'http://127.0.0.1:11434/v1';
    const model = field('模型名称', 'text');
    const cooldown = field('两次生成的最短间隔（秒）', 'number');
    cooldown.min = 60; cooldown.max = 7200; cooldown.step = 1;
    const context = field('允许发送最多 5 条可共享全局记忆的脱敏标题和摘要（默认关闭）', 'checkbox');
    const key = field('API Key', 'password');
    key.autocomplete = 'new-password';
    const notice = add(settings, 'p', '');
    const actions = add(settings, 'div', 'ps-actions');
    let dirty = false, lastStatus = '', castSignature = '', selected = [], previous = {};
    function checkTarget() {
      const changed = !!((previous.base_url && previous.base_url !== url.value.trim()) ||
        (previous.model && previous.model !== model.value.trim()));
      enabled.disabled = changed;
      if (changed) enabled.checked = false;
      context.disabled = !enabled.checked;
      if (context.disabled) context.checked = false;
      notice.textContent = changed ? '请先保存新接口或模型，再重新勾选授权。' :
        '启用后，互动和闲聊可调用此模型。关闭记忆发送时仅提供角色、互动事件和亲密度等级。';
    }
    url.addEventListener('input', checkTarget);
    model.addEventListener('input', checkTarget);
    enabled.addEventListener('change', checkTarget);
    settings.addEventListener('input', function () { dirty = true; });
    const save = button(actions, '保存设置', function () {
      checkTarget();
      const seconds = Number(cooldown.value);
      if (!Number.isInteger(seconds) || seconds < 60 || seconds > 7200) {
        cooldown.focus(); if (cooldown.reportValidity) cooldown.reportValidity(); return;
      }
      const body = {action: 'llm_config', llm: {enabled: enabled.checked, base_url: url.value.trim(),
        model: model.value.trim(), cooldown_sec: seconds, use_memhub_context: context.checked}};
      if (key.value) body.api_key = key.value;
      submit(body);
    });
    const forget = button(actions, '清除本地 Key', function () {
      submit({action: 'llm_config', llm: {}, clear_key: true});
    });
    function submit(body) {
      save.disabled = forget.disabled = true;
      saveLLM(body, function () {
        key.value = ''; dirty = false; lastStatus = '';
      }).then(function () { save.disabled = forget.disabled = false; });
    }
    function update(data, seats) {
      const packs = data.packs || {}, roster = new Map();
      (data.snapshot.characters || []).forEach(function (c) { roster.set(c.id, c.name); });
      Object.keys(packs).forEach(function (id) {
        if (id !== 'generic' && !roster.has(id)) roster.set(id, packs[id].name || id);
      });
      const selection = (data.config.stage_cast || []).filter(function (id) { return roster.has(id); });
      const signature = JSON.stringify([Array.from(roster.entries()), selection, data.config.hidden_platforms]);
      if (castSignature !== signature) {
        castSignature = signature; selected = selection;
        while (chips.firstChild) chips.removeChild(chips.firstChild);
        roster.forEach(function (name, id) {
          if ((data.config.hidden_platforms || []).indexOf(id) >= 0) return;
          const chip = add(chips, 'label', 'ps-cast-chip');
          const box = add(chip, 'input'); box.type = 'checkbox'; box.checked = selected.indexOf(id) >= 0;
          add(chip, 'span', '', name);
          box.addEventListener('change', function () {
            selected = selected.filter(function (p) { return p !== id; });
            if (box.checked) selected.push(id);
            castSignature = '';
            saveCast(selected.slice());
          });
        });
      }
      talk.disabled = seats.length < 2;
      talk.title = talk.disabled ? '至少需要两位角色在场' : '让在场角色依次接话';
      const ledger = data.social_summary || {}, pairs = ledger.hearts || {};
      const rows = [];
      seats.forEach(function (id, i) {
        seats.slice(i + 1).forEach(function (other) {
          const h = pairs[[id, other].sort().join('+')];
          if (h || seats.length === 2) rows.push((roster.get(id) || id) + ' × ' +
            (roster.get(other) || other) + '　♡ ' + (h || 0) + '/10');
        });
      });
      summary.textContent = rows.length ? rows.join('\n') : '一起聊天会积累亲密度';
      const status = data.llm_status || {}, configKey = JSON.stringify(status);
      if (dirty || lastStatus === configKey) return;
      lastStatus = configKey;
      previous = status;
      enabled.checked = status.enabled === true; context.checked = status.use_memhub_context === true;
      url.value = status.base_url || ''; model.value = status.model || '';
      checkTarget();
      cooldown.value = status.cooldown_sec || 900;
      key.placeholder = status.has_api_key ? '已配置，留空保留' : '可留空';
    }
    return {update: update};
  }
  window.MemHubPetDialogue = {timeline: timeline, controls: controls};
}());
