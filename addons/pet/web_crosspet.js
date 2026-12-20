/* 所有姿态共用舞台时钟，图片按需加载。较慢的上一张不能盖住新动作。 */
(function () {
  'use strict';
  const moods = ['dizzy', 'annoyed', 'puffed', 'redhot', 'sulk'];
  const symbols = ['💫', '💢', '💢', '🔥', '💧'];
  // 旧舞台只下发姿态文件，在切包时转换为同一种播放描述。
  const legacyFps = {writing: 3.6, sprint_sweat: 10.4, hectic: 7.6, relief: 2.2};
  const legacyActions = {default: 'idle', offline: 'idle', move: 'walk', raised: 'surprised',
    supervise: 'delegating', working: 'thinking', waiting_input: 'asking', done: 'proud',
    error: 'oops', touch_head: 'pat', 'coaxed-2': 'forgiven'};
  const legacyFallbacks = {working: ['working', 'swamped', 'writing', 'thinking', 'running'],
    swamped: ['writing', 'working', 'thinking'],
    sprint_sweat: ['running', 'writing'], hectic: ['running', 'swamped'], relief: ['sleeping', 'tired'],
    walk: ['running'], default: ['idle', 'idle-2', 'avatar'],
    overload_dizzy: ['tired', 'thinking', 'running'], overload_tired: ['dizzy', 'thinking', 'running'],
    dizzy: ['puffed', 'surprised'], redhot: ['annoyed', 'surprised'],
    forgiven: ['coaxed-2', 'happy', 'pat'], coaxed: ['pat'],
    done: ['happy', 'stretch'], tired: ['stretch', 'yawn'], happy: ['stretch', 'proud'],
    sulk: ['annoyed', 'surprised'], puffed: ['annoyed', 'surprised'], annoyed: ['puffed', 'surprised']};

  function legacyAnimations(poses) {
    const animations = Object.create(null);
    Object.keys(poses).forEach(key => {
      if (poses[key + '-2'] && !legacyActions[key + '-2']) {
        animations[key] = {type: 'loop', frames: [key, key + '-2'], fps: legacyFps[key] || 4};
      }
    });
    const walk = Object.keys(poses).filter(key => /^walk-\d+$/.test(key))
      .sort((a, b) => Number(a.slice(5)) - Number(b.slice(5)));
    if (walk.length >= 2) animations.walk = {type: 'loop', frames: walk, fps: 6.5};
    return animations;
  }
  function greeting() {
    const hour = new Date().getHours();
    return 'greet_' + (hour < 5 ? 'dawn' : hour < 11 ? 'morning' : hour < 14 ? 'noon' :
      hour < 18 ? 'afternoon' : hour < 22 ? 'evening' : 'night');
  }
  function frameAt(anim, elapsed) {
    if (anim.type === 'static') return anim.frames[0];
    const count = anim.frames.length;
    if (anim.frame_ms) {
      const duration = anim.frame_ms.reduce((sum, ms) => sum + ms, 0);
      let t = anim.type === 'loop' ? elapsed % duration : elapsed;
      let index = 0;
      while (index < count - 1 && t >= anim.frame_ms[index]) t -= anim.frame_ms[index++];
      return anim.frames[index];
    }
    const step = Math.floor(elapsed * anim.fps / 1000);
    return anim.frames[anim.type === 'loop' ? step % count : Math.min(step, count - 1)];
  }
  const legacyTools = [
    {pattern: 'invoke_subagent|codex_|run_workflow|spawn|delegat|agent_task|派单', pose: 'delegating'},
    {pattern: 'image|draw|绘图', pose: 'drawing'},
    {pattern: 'search|grep|browse|web|read_url_content|搜索', pose: 'searching'},
    {pattern: 'patch|edit|write|replace_file_content|写入', pose: 'writing'},
    {pattern: 'read|list|view|find_by_name|读取', pose: 'reading'},
    {pattern: 'exec|command|shell|terminal|bash|运行', pose: 'running'}
  ];
  function create(picture, assetUrl, emit) {
    let pack, signature, poses = {}, action = 'idle', pose = '', work = [], tools = [], tired = false;
    let destroyed = false, image = null, failed = new Set();
    let animations, actions = legacyActions, fallbacks, working = false;
    let levels, overload;
    let walkReady = false, walkImages = new Map();
    const frames = new Map();
    let sequence = '', elapsed = 0;
    let overlay = '', remaining = 0, completion = null, resume = 'idle', forgiving = false;
    let mood = -1, turns = 0, direction = 0, sinceTurn = 0;
    let blink = 3, flourish = 12, idleFor = 0, greeted = '';
    picture.classList.add('ps-crosspet');
    function has(key) { return Object.prototype.hasOwnProperty.call(poses, key) && !failed.has(key); }
    function resting(name) { return name === 'idle' || name === 'offline' || name === 'default'; }
    function base() {
      if (mood >= 0) return moods[mood];
      if (resting(action) && tired) return 'tired';
      if (resting(action) && idleFor > 75) {
        const hour = new Date().getHours();
        if (hour < 6 || hour >= 23) return 'sleeping';
      }
      return Object.prototype.hasOwnProperty.call(actions, action) ? actions[action] : action;
    }
    function preloadWalk() {
      const cache = walkImages = new Map();
      walkReady = false;
      if (!animations.walk || animations.walk.type === 'static') return;
      const keys = animations.walk.frames;
      let pending = keys.length;
      keys.forEach(function (key) {
        const frame = new Image();
        frame.alt = ''; frame.draggable = false;
        function settled(loaded) {
          frame.onload = frame.onerror = null;
          if (destroyed || cache !== walkImages) return;
          if (loaded) cache.set(key, frame);
          else failed.add(key);
          if (--pending === 0) {
            if (!pack.crosspet.animations) {
              const usable = keys.filter(k => cache.has(k));
              if (usable.length >= 2) animations.walk.frames = usable;
              walkReady = usable.length >= 2;
            } else walkReady = cache.has(keys[0]);
            paint();
          }
        }
        frame.onload = function () {
          if (frame.decode) frame.decode().then(() => settled(true), () => settled(false));
          else settled(true);
        };
        frame.onerror = function () { settled(false); };
        const url = assetUrl(pack, poses[key]);
        if (url) frame.src = url;
        else settled(false);
      });
    }
    function show(next, target) {
      if (picture.firstChild) picture.firstChild.remove();
      picture.textContent = '';
      picture.appendChild(next);
      picture.dataset.pose = target;
    }
    function paint() {
      if (destroyed || !pack) return;
      const desired = base();
      let context = mood >= 0 || resting(action) ? desired : action;
      const active = mood < 0 && working && !resting(action);
      const overloaded = active && overload.indexOf(action) >= 0;
      if (overloaded) context = 'overload_' + action;
      const pressure = overloaded || (active && (action === levels[2] || action === levels[3]));
      const matches = mood < 0 && action === 'working' ? work : [];
      const candidates = [overlay].concat(fallbacks[overlay] || [], matches, desired,
        fallbacks[context] || fallbacks[desired] || []);
      if (pressure) {
        const target = actions.working || 'working';
        candidates.push(...work, target, ...(fallbacks.working || fallbacks[target] || []));
      }
      candidates.push(...(fallbacks.default || []));
      function available(key) {
        if (!key) return false;
        const anim = animations[key];
        if (!anim) return has(key);
        return has(anim.frames[0]) && (key !== 'walk' || anim.type === 'static' || walkReady);
      }
      const key = candidates.find(available) || Object.keys(poses).find(has);
      if (sequence !== key) { sequence = key; elapsed = 0; }
      const anim = animations[key];
      let target = anim ? frameAt(anim, elapsed) : key;
      if (anim && !has(target)) target = anim.frames[0];
      if (!target) {
        pose = '';
        image = null;
        picture.dataset.pose = '';
        if (picture.firstChild) picture.firstChild.remove();
        picture.textContent = '✦';
        return;
      }
      if (pose === target) return;
      const previous = pose;
      pose = target;
      if (image) image.onload = image.onerror = null;
      if (walkImages.has(target) || frames.has(target)) {
        image = walkImages.get(target) || frames.get(target);
        show(image, target);
        return;
      }
      image = new Image();
      const next = image;
      next.alt = ''; next.draggable = false;
      function loaded() {
        if (destroyed || image !== next) return;
        show(next, target);
        if (anim && anim.type !== 'static') frames.set(target, next);
        else if (target !== 'idle-blink' && previous !== 'idle-blink') next.className = 'ps-crosspet-enter';
      }
      function rejected() {
        if (image !== next || destroyed) return;
        failed.add(target);
        paint();
      }
      next.onload = function () {
        if (anim && anim.type !== 'static' && next.decode) next.decode().then(loaded, rejected);
        else loaded();
      };
      next.onerror = rejected;
      const url = assetUrl(pack, poses[target]);
      if (url) next.src = url;
      else next.onerror();
    }
    function brief(key, seconds) {
      overlay = key;
      remaining = seconds;
      paint();
    }
    function idleActivity(choices) {
      if (!resting(action) || mood >= 0 || tired) return '';
      const available = choices.filter(has);
      if (!available.length) return '';
      const key = available[Math.floor(Math.random() * available.length)];
      brief(key, 2.2);
      return key;
    }
    function request(next) {
      if (destroyed || next === action) return;
      if (next === 'raised') {
        completion = null;
        forgiving = false;
      }
      const keepIdle = resting(action) && resting(next);
      action = next;
      sequence = '';
      picture.dataset.action = next;
      if (!keepIdle) { overlay = ''; idleFor = 0; }
      paint();
    }
    return {
      get action() { return action; },
      get upset() { return mood >= 0; },
      get phase() { return 'loop'; },
      setPack: function (next, version, workload) {
        const key = JSON.stringify([next && next.source, next && next.id, next && next.crosspet, version, workload]);
        if (destroyed || key === signature) return;
        signature = key;
        pack = next;
        poses = next && next.crosspet && next.crosspet.poses || {};
        const spec = next && next.crosspet || {};
        const rules = workload || spec.workload || {};
        levels = rules.level_poses || {2: 'sprint_sweat', 3: 'hectic'};
        overload = rules.overload_poses || ['dizzy', 'tired'];
        animations = Object.assign(Object.create(null), spec.animations ||
          (spec.version === undefined ? legacyAnimations(poses) : {}));
        tools = (spec.tool_rules || legacyTools).map(rule => ({
          pattern: new RegExp(rule.pattern, 'i'), pose: rule.pose
        }));
        work = [];
        actions = Object.assign(Object.create(null), spec.action_map || legacyActions);
        fallbacks = Object.assign(Object.create(null), spec.fallbacks || legacyFallbacks);
        pose = sequence = ''; frames.clear(); failed.clear();
        if (image) image.onload = image.onerror = null;
        image = null;
        preloadWalk();
        picture.dataset.action = action;
        picture.dataset.phase = 'loop';
        greeted = greeting();
        if (has(greeted) && resting(action)) brief(greeted, 1.8);
        else paint();
      },
      setActivity: function (card) {
        working = card.state === 'working';
        const name = card.last_activity && card.last_activity.tool_name;
        const tool = typeof name === 'string' ? name : '';
        work = tools.filter(rule => rule.pattern.test(tool)).map(rule => rule.pose);
        tired = ['primary', 'secondary'].some(function (k) {
          return card.quota && card.quota[k] && card.quota[k].used_percent >= 90;
        });
        paint();
      },
      request: request,
      idleActivity: idleActivity,
      once: function (name, done) {
        resume = action;
        request(name);
        completion = typeof done === 'function' ? done : function () {};
        forgiving = name === 'touch_head' && mood >= 0;
        if (forgiving) { mood = -1; direction = turns = 0; }
        brief(forgiving ? 'coaxed' : actions[name] || name, .9);
        if (emit && name === 'touch_head') emit('💗');
      },
      drag: function (vx, vy) {
        if (!vx && !vy) { direction = turns = 0; return false; }
        if (Math.abs(vx) < 550 || Math.abs(vx) < Math.abs(vy)) return false;
        const sign = Math.sign(vx);
        if (sign === direction) return false;
        if (direction && sinceTurn <= .65) turns++;
        else turns = 0;
        direction = sign; sinceTurn = 0;
        if (turns < 2 || mood === moods.length - 1) return false;
        turns = 0; mood++;
        overlay = '';
        paint();
        if (emit) emit(symbols[mood]);
        return true;
      },
      tick: function (dt) {
        if (destroyed) return;
        sinceTurn += dt;
        // 帧就绪后再计时，慢速加载时保留上一张，不反复撤销尚未完成的加载。
        const anim = animations && animations[sequence];
        if (anim && anim.type !== 'static' && image && image === picture.firstChild) {
          const before = frameAt(anim, elapsed);
          elapsed += dt * 1000;
          if (before !== frameAt(anim, elapsed)) paint();
        }
        if (overlay) {
          remaining -= dt;
          if (remaining > 0) return;
          if (forgiving) {
            forgiving = false;
            brief('forgiven', 1.3);
            return;
          }
          overlay = '';
          if (completion) {
            const done = completion;
            completion = null;
            request(resume);
            done();
          }
          paint();
        }
        if (!resting(action) || mood >= 0 || tired) return;
        idleFor += dt;
        if (greeting() !== greeted) {
          greeted = greeting();
          if (has(greeted)) { brief(greeted, 2); return; }
        }
        if (base() === 'sleeping' && has('sleeping')) { paint(); return; }
        blink -= dt; flourish -= dt;
        if (flourish <= 0) {
          flourish = 10 + Math.random() * 12;
          idleActivity(['idle-2', 'idle-3', 'stretch', 'yawn', 'hum', 'drink']);
        } else if (blink <= 0) {
          blink = 2.6 + Math.random() * 3.4;
          if (has('idle-blink')) brief('idle-blink', .15);
        }
      },
      destroy: function () {
        destroyed = true;
        completion = null;
        if (image) image.onload = image.onerror = null;
        walkImages.clear();
        frames.clear();
        if (picture.firstChild) picture.firstChild.remove();
        picture.textContent = '';
        picture.classList.remove('ps-crosspet');
        delete picture.dataset.pose;
        pack = image = null;
      }
    };
  }
  window.MemHubCrossPetPlayer = {create: create};
}());
