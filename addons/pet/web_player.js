/* 每个角色独立持有播放时钟。舞台只提交期望动作，转场由播放器串行执行。 */
(function () {
  'use strict';

  function create(picture, assetUrl) {
    let pack = null, signature = '', desired = null, current = null, phase = '';
    let timer = null, detach = null, generation = 0, destroyed = false;
    const images = new Map();

    function show(node) {
      if (picture.firstChild === node) return;
      while (picture.firstChild) picture.removeChild(picture.firstChild);
      if (node) picture.appendChild(node);
    }
    function cancel() {
      generation++;
      clearTimeout(timer);
      if (detach) detach();
      detach = null;
    }
    function actionSpec(name) {
      const states = pack && pack.states;
      if (!states) return {};
      const spec = states[name] || states.idle || states.default;
      return spec && spec.type ? {loop: spec} : (spec || {});
    }

    function play(clip, repeat, finish) {
      cancel();
      const ticket = generation;
      function valid() { return ticket === generation && !destroyed; }
      function later(fn, ms) {
        timer = setTimeout(function () { if (valid()) fn(); }, ms);
      }
      function failed() {
        if (!valid()) return;
        clearTimeout(timer);
        show(null);
        picture.textContent = '✦';
        // 坏素材也必须能离开 start/end；循环坏素材等待下一次状态更新。
        if (!repeat) later(finish, 100);
      }
      if (!clip) { failed(); return; }
      const delay = clip.fps ? 1000 / clip.fps : 100;

      function loadImage(path, cache, render) {
        const url = assetUrl(pack, path);
        if (!url) { failed(); return; }
        let img = cache && images.get(url);
        if (img && img.complete && img.naturalWidth) { render(img); return; }
        if (!img) {
          img = new Image();
          img.draggable = false;
          img.alt = '';
          if (cache) images.set(url, img);
        }
        img.onload = function () { if (valid()) render(img); };
        img.onerror = function () { images.delete(url); failed(); };
        detach = function () { img.onload = img.onerror = null; };
        img.src = url;
      }
      function sequence(count, paint, durations) {
        let index = 0;
        function step() {
          paint(index, function () {
            if (!valid()) return;
            if (repeat && count === 1) return;
            later(function () {
              index++;
              if (index === count) {
                if (!repeat) { finish(); return; }
                index = 0;
              }
              step();
            }, durations(index));
          });
        }
        step();
      }
      if (clip.type === 'frames') {
        sequence(clip.frames.length, function (index, ready) {
          const frame = clip.frames[index];
          loadImage(typeof frame === 'string' ? frame : frame.path, true, function (img) {
            show(img);
            ready();
          });
        }, function (index) { return clip.frames[index].duration_ms || delay; });
      } else if (clip.type === 'spritesheet') {
        loadImage(clip.path, true, function (img) {
          const w = clip.frame_width, h = clip.frame_height;
          const cols = Math.floor(img.naturalWidth / w), rows = Math.floor(img.naturalHeight / h);
          const offset = clip.frame_offset || 0;
          if (offset + clip.frame_count > cols * rows) { failed(); return; }
          const canvas = document.createElement('canvas');
          canvas.width = w;
          canvas.height = h;
          const ctx = canvas.getContext('2d');
          if (!ctx) { failed(); return; }
          show(canvas);
          sequence(clip.frame_count, function (index, ready) {
            const n = offset + index;
            ctx.clearRect(0, 0, w, h);
            ctx.drawImage(img, (n % cols) * w, Math.floor(n / cols) * h, w, h, 0, 0, w, h);
            ready();
          }, function () { return delay; });
        });
      } else if (clip.type === 'webm') {
        const video = document.createElement('video');
        video.muted = video.playsInline = true;
        video.loop = repeat;
        video.onended = function () { if (valid() && !repeat) finish(); };
        video.onerror = failed;
        detach = function () {
          video.onended = video.onerror = null;
          video.pause();
          video.removeAttribute('src');
          video.load();
        };
        video.src = assetUrl(pack, clip.path);
        show(video);
        const playback = video.play();
        if (playback) playback.catch(failed);
      } else {
        // 动图由浏览器解码，按照清单或后端解析的单周期时长退出。
        const animated = ['gif', 'webp', 'apng'].indexOf(clip.type) !== -1;
        loadImage(clip.path, !animated, function (img) {
          show(img);
          if (!repeat) later(finish, clip.duration_ms || delay);
          else if (animated && clip.duration_ms) {
            // 重新设置同一 src 会从头重播，也兼容编码为只播放一次的动图。
            later(function () { img.src = img.src; }, clip.duration_ms);
          }
        });
      }
    }

    function enter(nextPhase) {
      phase = nextPhase;
      picture.dataset.action = current.name;
      picture.dataset.phase = phase;
      const spec = actionSpec(current.name);
      if (phase === 'start') {
        if (!spec.start) { enter('loop'); return; }
        play(spec.start, false, function () { enter(current === desired ? 'loop' : 'end'); });
      } else if (phase === 'end') {
        if (spec.end) play(spec.end, false, startDesired);
        else startDesired();
      } else {
        play(spec.loop, !current.once, function () {
          const previous = current;
          const callback = current.done;
          if (callback) callback();
          if (!destroyed && desired === previous) {
            desired = {name: previous.resume};
            reconcile();
          }
        });
      }
    }
    function startDesired() {
      current = desired;
      if (current) enter('start');
    }
    function reconcile() {
      if (!pack || destroyed || !desired) return;
      if (!current) startDesired();
      else if (desired !== current && phase === 'loop') enter('end');
    }
    return {
      get action() { return current && current.name; },
      get phase() { return phase; },
      setPack: function (next, version) {
        if (destroyed) return;
        const key = JSON.stringify([version, next]);
        if (key === signature) return;
        cancel();
        images.clear();
        current = null;
        phase = '';
        pack = next;
        signature = key;
        show(null);
        reconcile();
      },
      request: function (action) {
        if (destroyed || (desired && desired.name === action)) return;
        desired = {name: action};
        reconcile();
      },
      once: function (action, onLoopComplete) {
        if (destroyed) return;
        const resume = desired ? (desired.resume || desired.name) : 'idle';
        desired = {name: action, once: true, done: onLoopComplete, resume: resume};
        reconcile();
      },
      destroy: function () {
        destroyed = true;
        cancel();
        desired = current = pack = null;
        phase = '';
        images.clear();
        show(null);
      }
    };
  }

  window.MemHubPetPlayer = {create: create};
}());
