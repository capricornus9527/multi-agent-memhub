"""用虚拟时钟驱动生产播放器，检查实际绘制帧及媒体生命周期。"""
from pathlib import Path
import unittest

from tests.test_wave3_web import run_dialog_script


PLAYER = (Path(__file__).resolve().parents[1] / "addons/pet/web_player.js").read_text("utf-8")
HARNESS = """
    const window = {}, result = [], clock = new Map(), assets = [];
    let next = 0, picture, player, deferImages = false;
    function setTimeout(fn, delay) { clock.set(++next, {fn:fn, delay:delay}); return next; }
    function clearTimeout(id) { clock.delete(id); }
    function tick() {
      if (clock.size !== 1) throw Error('expected one pending frame, got ' + clock.size);
      const id = clock.keys().next().value, task = clock.get(id);
      clock.delete(id);
      task.fn();
      return task.delay;
    }
    function Image() { this.complete = false; assets.push(this); }
    Object.defineProperty(Image.prototype, 'src', {
      set: function(url) {
        this.url = url;
        if (!deferImages) this.ready();
      }, get: function() { return this.url; }
    });
    Image.prototype.ready = function() {
      this.complete = true;
      this.naturalWidth = 30;
      this.naturalHeight = 20;
      if (this.onload) this.onload();
    };
    const document = {createElement: function(tag) {
      return {tag:tag, pause:function() { this.paused = true; }, play:function() {},
        removeAttribute:function() { this.src = ''; }, load:function() {},
        getContext:function() { return {
          clearRect:function() {}, drawImage:function(img,x,y) { result.push([x,y]); }
        }; }};
    }};
    function mount(states) {
      picture = {dataset:{}, firstChild:null,
        removeChild:function() { this.firstChild = null; },
        appendChild:function(node) { this.firstChild = node; }};
      player = window.MemHubPetPlayer.create(picture, function(pack, path) { return path; });
      const pack = {id:'p', states:states};
      player.setPack(pack, 0);
      return pack;
    }
    function still(path) { return {type:'image', path:path}; }
    function phase() { return [player.action, player.phase, picture.firstChild.src]; }
"""


class PetPlayerTests(unittest.TestCase):
    def run_player(self, scenario):
        return run_dialog_script(HARNESS + PLAYER + scenario)

    def test_switch_plays_end_then_latest_start_then_timed_loop(self):
        observed = self.run_player("""
          const pack = mount({
            idle: {start:still('wake'), loop:still('rest'), end:still('leave')},
            working: {start:still('sit'), loop:{type:'frames', fps:5,
                      frames:[{path:'key-up', duration_ms:80}, 'key-down']}},
            move: still('walk')
          });
          player.request('idle'); result.push(phase());
          tick(); result.push(phase());
          player.request('move'); result.push(phase());
          player.request('working'); result.push(phase());
          tick(); result.push(phase());
          player.setPack(JSON.parse(JSON.stringify(pack)), 0);
          player.request('working');
          tick(); result.push(phase());
          result.push(tick(), phase(), tick(), phase());
          player.destroy(); result.push(clock.size, picture.firstChild);
        """)
        self.assertEqual(observed, [
            ["idle", "start", "wake"], ["idle", "loop", "rest"],
            ["idle", "end", "leave"], ["idle", "end", "leave"],
            ["working", "start", "sit"], ["working", "loop", "key-up"],
            80, ["working", "loop", "key-down"], 200, ["working", "loop", "key-up"], 0, None,
        ])

    def test_full_touch_cycle_and_switch_requested_during_start(self):
        observed = self.run_player("""
          mount({idle:still('idle'), touch_head:{start:still('eyes-shut'),
            loop:{type:'frames', fps:10, frames:['touch-1','touch-2']}, end:still('eyes-open')},
            raised:{start:still('lift'), loop:still('legs'), end:still('land')}});
          player.request('idle');
          player.once('touch_head', function() { result.push('complete'); player.request('idle'); });
          result.push(phase());
          tick(); result.push(phase());
          tick(); result.push(phase());
          tick(); result.push(phase());
          tick(); result.push(phase());
          player.request('raised'); player.request('idle'); result.push(phase());
          tick(); result.push(phase());
          tick(); result.push(phase(), clock.size);
        """)
        self.assertEqual(observed, [
            ["touch_head", "start", "eyes-shut"], ["touch_head", "loop", "touch-1"],
            ["touch_head", "loop", "touch-2"], "complete", ["touch_head", "end", "eyes-open"],
            ["idle", "loop", "idle"], ["raised", "start", "lift"], ["raised", "end", "land"],
            ["idle", "loop", "idle"], 0,
        ])

    def test_sprite_offset_native_image_timing_and_webm_ended(self):
        observed = self.run_player("""
          mount({move:{start:{type:'apng', path:'move.apng', duration_ms:350},
            loop:{type:'spritesheet', path:'sheet.svg', frame_width:10, frame_height:10,
              frame_count:2, frame_offset:2, fps:8}, end:{type:'webm', path:'halt.webm'}},
            idle:{type:'webm', path:'rest.webm'}});
          player.request('move'); result.push(phase());
          const delay = tick(); result.push(delay);
          tick(); tick();
          player.request('idle');
          const old = picture.firstChild, ended = old.onended;
          result.push(old.src, old.loop, old.muted);
          ended();
          const rest = picture.firstChild;
          result.push(old.paused, rest.src, rest.loop);
          ended(); result.push(rest === picture.firstChild);
          player.destroy(); result.push(rest.paused, clock.size);
        """)
        self.assertEqual(observed, [
            ["move", "start", "move.apng"], [20, 0], 350, [0, 10], [20, 0],
            "halt.webm", False, True, True, "rest.webm", True, True, True, 0,
        ])

    def test_late_asset_completion_cannot_replace_new_pack_or_restart_after_cleanup(self):
        observed = self.run_player("""
          deferImages = true;
          mount({idle:still('v1.png')});
          player.request('idle');
          const stale = assets[0].onload;
          player.setPack({id:'p', states:{idle:still('v2.png')}}, 1);
          assets[1].ready(); stale();
          result.push(phase());
          const staleAgain = assets[1].onload;
          player.destroy(); staleAgain();
          result.push(clock.size, picture.firstChild);
        """)
        self.assertEqual(observed, [["idle", "loop", "v2.png"], 0, None])
