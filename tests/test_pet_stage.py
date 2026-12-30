"""在轻量 DOM 与虚拟时钟上挂载真实舞台和播放器，按用户事件检查交互。"""
import json
from pathlib import Path
import unittest

from addons.pet.web_api import overview
from tests.common import isolated
from tests.test_wave3_web import run_dialog_script


PET = Path(__file__).resolve().parents[1] / "addons/pet"
SCRIPTS = "\n".join((PET / p).read_text("utf-8") for p in ("web_player.js", "web_stage.js"))
DOM = """
    const result = [], timers = new Map(), raf = new Map();
    let now = 0, serial = 0, seed = 42;
    const performance = {now:function(){return now;}};
    Math.random = function() { seed = (1664525 * seed + 1013904223) >>> 0; return seed / 4294967296; };
    function setTimeout(fn, ms) { timers.set(++serial, {at:now+ms, fn:fn}); return serial; }
    function clearTimeout(id) { timers.delete(id); }
    function requestAnimationFrame(fn) { raf.set(++serial, fn); return serial; }
    function cancelAnimationFrame(id) { raf.delete(id); }
    function frame() {
      now += 20;
      Array.from(timers).forEach(function(pair) {
        if (pair[1].at <= now) { timers.delete(pair[0]); pair[1].fn(); }
      });
      const callbacks = Array.from(raf.values());
      raf.clear();
      callbacks.forEach(function(fn) { fn(now); });
    }
    function until(label, predicate) {
      for (let i = 0; i < 950; i++) { frame(); if (predicate()) return; }
      throw Error('timed out waiting for ' + label);
    }
    class Element {
      constructor(tag) {
        this.tag = tag; this.children = []; this.parent = null; this.attrs = {};
        this.events = {}; this.className = ''; this.dataset = {}; this.textContent = '';
        this.clientWidth = 720; this.clientHeight = 450;
        this.style = {setProperty:function(k,v) { this[k]=v; }, removeProperty:function(k) { delete this[k]; }};
        const self = this;
        this.classList = {
          contains:function(c) { return self.className.split(' ').indexOf(c) >= 0; },
          add:function(c) { if (!this.contains(c)) self.className += ' ' + c; },
          remove:function(c) { self.className = self.className.split(' ').filter(function(v) { return v !== c; }).join(' '); },
          toggle:function(c,on) { if (on) this.add(c); else this.remove(c); }
        };
      }
      get firstChild() { return this.children[0] || null; }
      appendChild(n) { if (n.parent) n.remove(); this.children.push(n); n.parent = this; }
      removeChild(n) { this.children.splice(this.children.indexOf(n), 1); n.parent = null; }
      remove() { if (this.parent) this.parent.removeChild(this); }
      setAttribute(k,v) { this.attrs[k] = String(v); }
      setPointerCapture() {}
      getBoundingClientRect() { return {left:0,top:0,width:this.clientWidth,height:this.clientHeight}; }
      focus() { document.activeElement = this; }
      contains(n) { return !!n && (n === this || this.contains(n.parent)); }
      closest(selector) {
        return this.classList.contains(selector.slice(1)) ? this : this.parent && this.parent.closest(selector);
      }
      find(cls) {
        if (this.classList.contains(cls)) return this;
        for (const n of this.children) { const found = n.find(cls); if (found) return found; }
        return null;
      }
      addEventListener(event, fn) { this.events[event] = fn; }
      removeEventListener(event) { delete this.events[event]; }
      fire(type, props) {
        const e = Object.assign({type:type, target:this}, props);
        for (let n=this; n; n=n.parent) { if (n.events[type]) n.events[type](e); }
      }
    }
    class Image extends Element {
      constructor() { super('img'); }
      set src(url) {
        this.url = url; this.complete = true; this.naturalWidth = 50;
        if (this.onload) this.onload();
      }
      get src() { return this.url; }
    }
    const window = new Element('window'), root = new Element('main');
    const document = {createElement:function(tag) { return new Element(tag); }};
    const states = {};
    ['idle','move','supervise','working','raised','touch_head'].forEach(function(action) {
      states[action] = {};
      ['start','loop','end'].forEach(function(phase) {
        states[action][phase] = {type:'image',path:action+'-'+phase+'.png',duration_ms:100};
      });
    });
    const data = {enabled:false, config:{hidden_platforms:[], positions:{}, poll_interval_sec:300},
      snapshot:{platforms:[],interactions:[]}, daemon:{}, packs:{generic:{id:'p',source:'custom',states:states}}};
    const writes = [];
    let onRead = null;
    function mount() { window.MemHubPetStage.mount(root, function(url, body) {
      if (url === '/api/pet/providers') return Promise.resolve({providers:[]});
      if (body) {
        writes.push([url,body]);
        if (body.action === 'config') Object.assign(data.config, body.config);
      } else if (onRead) { onRead(); onRead = null; }
      return Promise.resolve(data);
    }); }
    function cleanup() {
      window.MemHubPetStage.pause();
      result.push([root.children.length, timers.size, raf.size, Object.keys(window.events).length]);
    }
    function anchors() { return root.find('ps-field').children.filter(e=>e.classList.contains('ps-anchor')); }
    function part(cls, id) {
      return root.find('ps-viewport').children.concat(root.find('ps-field').children)
        .find(e=>e.classList.contains(cls) && e.dataset.platform === id);
    }
    function bubble(a) { return part('ps-overlay',a.dataset.platform).find('ps-bubble'); }
    function xy(node) { return [parseFloat(node.style.left),parseFloat(node.style.top)]; }
    function lounge(a) {
      const p=xy(a); return p[0]>=59 && p[0]<=91 && p[1]>=77 && p[1]<=94.001;
    }
    function dragTo(a, x, y, end) {
      const field=root.find('ps-field'), node=a.find('ps-actor'), p=xy(a);
      const event={button:0,pointerId:7,clientX:p[0]*field.clientWidth/100,
        clientY:p[1]*field.clientHeight/100,timeStamp:now};
      node.fire('pointerdown',event);
      const drop=Object.assign({},event,{clientX:x*field.clientWidth,clientY:y*field.clientHeight,timeStamp:now+20});
      node.fire('pointermove',drop);
      node.fire(end || 'pointerup',drop);
    }
    function scenario(fn) {
      mount();
      Promise.resolve().then(fn).catch(function(err) { result.push(String(err)); });
    }
"""


class PetStageTests(unittest.TestCase):
    def stage(self, scenario):
        return run_dialog_script(DOM + SCRIPTS + scenario)

    def test_component_cards_only_mount_compatible_assets_and_confirm_removal(self):
        app = (PET.parents[1] / "memhub/web_assets/app.js").read_text("utf-8")
        script = app[app.index("function el("):app.index("function fmtDate(")]
        script += app[app.index("const petAssets ="):app.index("function switchTool(")]
        script += app[app.index("function v3Post("):app.index("function renderOnboardingGuide(")]
        observed = run_dialog_script(DOM + """
          const nodes = {}, loads = [], posts = [], state = {page:'tools', tool:'pet', overview:{}};
          function $(id) { return nodes[id] || (nodes[id] = new Element('div')); }
          Element.prototype.append = function() { for (const arg of arguments) this.appendChild(arg); };
          Element.prototype.replaceChildren = function() { this.children = []; this.append.apply(this, arguments); };
          document.createTextNode = function(value) { const n = new Element('text'); n.textContent = value; return n; };
          document.head = {appendChild:function(node) { loads.push(node.href || node.src); node.onload(); }};
          window.setInterval = function() {return 1;};
          window.clearInterval = function() {};
          window.MemHubPetStage = {mount:function() {loads.push('mounted');}, pause:function() {}};
          function text(n) { return n.textContent + n.children.map(text).join(' '); }
          function find(node, tag, match) {
            if (node.tag === tag && text(node).indexOf(match) >= 0) return node;
            for (const child of node.children) { const hit = find(child,tag,match); if (hit) return hit; }
          }
          function v3Label(title, field) { const l = el('label','',title); l.append(field); return l; }
          let confirm, offline, next;
          function confirmAction(title, message, cb) { confirm = cb; result.push(message, posts.length); }
          function openModal(title, build) { offline = build($('dialog')); }
          function api(path, body) { if (body) posts.push([path,body]); return Promise.resolve(next); }
          const absent = {installed:false, saved_enabled:true, state:'absent', mode:'absent'};
          const installed = {installed:true, enabled:true, state:'installed', mode:'component',
            component_version:'v1.0.0', core_version:'v1.4.4', api_version:1,
            verification:{package_sha256:'a'.repeat(64)}, update_available:true, latest_version:'v1.0.1',
            latest_incompatible:{reason:'core_too_old',version:'v2.0.0',core_min:'v1.5.0',core_max:'v1.99.99',api_version:1}};
          const controls = $('petControls');
        """ + script + """
          next = absent;
          showPet().then(function(){
            result.push(text(controls));
            find(controls,'button','离线安装').onclick();
            result.push(text($('dialog')));
            return showPet({installed:false, mode:'component', state:'incompatible'});
          }).then(function(){
            result.push(text(controls));
            return showPet({installed:false, mode:'component', state:'broken'});
          }).then(function(){
            result.push(text(controls), loads.length);
            return showPet(Object.assign({},installed,{restart_required:true}));
          }).then(function(){
            result.push(text(controls), loads.length);
            return showPet(installed);
          }).then(function(){
            result.push(text(controls), loads.slice());
            next = {enabled:false};
            return petStageApi('/api/pet',{action:'disable'});
          }).then(function(){
            result.push(state.overview.pet_component.enabled, text(controls));
            next = absent;
            find(controls,'button','卸载桌宠组件').onclick();
            confirm();
          }).then(function(){return Promise.resolve();}).then(function(){
            result.push(posts, state.overview.pet_installed);
            return showPet(Object.assign({},installed,{mode:'builtin'}));
          }).then(function(){
            result.push(text(controls));
            for (const reason of ['core_too_new', 'api_mismatch']) {
              renderPetComponent(Object.assign({},installed,{latest_incompatible:Object.assign({},
                installed.latest_incompatible,{reason:reason,core_min:'v1.0.0',core_max:'v1.4.3'})}));
              result.push(text(controls));
            }
          }).catch(function(err){result.push(String(err));});
        """)
        self.assertIn("你原本开启了桌宠", observed[0])
        self.assertIn("在线下载安装官方桌宠组件", observed[0])
        self.assertIn("仅执行 SHA-256 完整性校验（未进行代码数字签名）", observed[0])
        self.assertIn("仅使用可信来源", observed[1])
        self.assertIn("不兼容", observed[2])
        self.assertIn("校验失败", observed[3])
        self.assertEqual(observed[4], 0)
        self.assertIn("重启管理台", observed[5])
        self.assertEqual(observed[6], 0)
        for label in ("独立组件 · v1.0.0", "API 1", "在线更新至 v1.0.1", "v2.0.0 需先更新核心", "本地 ZIP 更新", "a" * 64):
            self.assertIn(label, observed[7])
        self.assertEqual(observed[8], ["/api/pet/stage.css", "/api/pet/stage.js", "mounted"])
        self.assertFalse(observed[9])
        self.assertIn("已关闭", observed[10])
        self.assertIn("custom_packs", observed[11])
        self.assertEqual(observed[12:15], [1, [["/api/pet", dict(action="disable")],
                                                ["/api/pet/component", dict(action="uninstall", confirm=True)]], False])
        self.assertIn("内置源码", observed[15])
        self.assertNotIn("卸载", observed[15])
        self.assertIn("仅适配更早的核心", observed[16])
        self.assertIn("接口版本不匹配", observed[17])
        for text in observed[16:18]:
            self.assertNotIn("更新核心", text)

    def test_disable_post_wins_over_failed_followup(self):
        observed = self.stage("""
          let reads = 0;
          data.enabled = true;
          data.config.poll_interval_sec = 1;
          window.MemHubPetStage.mount(root, function(url, body) {
            if (body) return Promise.resolve({enabled:false});
            if (++reads > 1) return Promise.reject(Error('offline'));
            return Promise.resolve(JSON.parse(JSON.stringify(data)));
          });
          Promise.resolve().then(function() {root.find('ps-switch').fire('click');})
            .then(function() {
              let p = Promise.resolve();
              for (let i = 0; i < 12; i++) p = p.then(function() {});
              return p;
            }).then(function() {
              for (let i = 0; i < 800; i++) frame();
              result.push(reads, root.find('ps-switch').textContent);
              cleanup();
            });
        """)
        self.assertEqual(observed, [2, "已关闭", [0, 0, 0, 0]])

    def test_disabled_office_stops_polling_until_user_action_or_reentry(self):
        observed = self.stage("""
          let reads = 0;
          function start() {
            window.MemHubPetStage.mount(root, function(url, body) {
              if (body) data.enabled = body.action === 'enable';
              else reads++;
              return Promise.resolve(data);
            });
          }
          function advance() { for (let i = 0; i < 600; i++) frame(); result.push(reads); }
          function settle() {
            let p = Promise.resolve();
            for (let i = 0; i < 10; i++) p = p.then(function() {});
            return p;
          }
          data.config.poll_interval_sec = 1;
          start();
          settle().then(function() {
            advance();
            root.find('ps-switch').fire('click');
            return settle();
          }).then(function() {
            advance();
            return settle();
          }).then(function() {
            root.find('ps-switch').fire('click');
            return settle();
          }).then(function() {
            advance();
            window.MemHubPetStage.pause();
            start();
            return settle();
          }).then(function() { advance(); cleanup(); });
        """)
        self.assertEqual(observed, [1, 3, 4, 5, [0, 0, 0, 0]])

    def test_offline_characters_ignore_same_named_platforms(self):
        observed = self.stage("""
          data.enabled = true;
          data.config.stage_cast = ['gemini','claude','luna'];
          data.config.pack_bindings = {gemini:'generic'};
          data.snapshot.characters = [];
          data.snapshot.platforms = [{id:'claude',name:'Claude Code',state:'working',pack_id:'generic'}];
          data.packs.gemini = {id:'gemini',name:'Gemini 娘',source:'builtin',states:states};
          data.packs.claude = {id:'claude',name:'Claude 娘',source:'custom',states:states};
          data.packs.luna = {id:'luna',name:'月兔',source:'custom',states:states};
          scenario(function(){
            root.find('ps-settings').fire('click');
            frame();
            result.push(!!root.find('ps-bindings'), writes.length, anchors().map(a => [
              a.find('ps-tag').textContent, a.find('ps-actor').dataset.state,
              a.find('ps-picture').firstChild.src.split('/')[5]]));
            cleanup();
          });
        """)
        self.assertEqual(observed, [False, 0, [["Gemini 娘", "offline", "gemini"],
                                               ["Claude 娘", "offline", "claude"],
                                               ["月兔", "offline", "luna"]], [0, 0, 0, 0]])

    def test_active_card_hot_switches_player_type_and_keeps_working_posture(self):
        observed = self.stage((PET / "web_crosspet.js").read_text("utf-8") + """
          data.enabled = true;
          const card = {id:'codex',name:'Codex',state:'working',pack_id:'codex',
            last_activity:{tool_name:'view_file'}};
          data.snapshot.platforms = [card];
          data.packs.codex = {id:'codex',source:'builtin',states:states};
          data.packs.luna = {id:'luna',source:'custom',mode:'crosspet',crosspet:{
            poses:{idle:'idle.png',reading:'reading.png'}}};
          scenario(function(){
            const actor = part('ps-anchor','codex'), pic = actor.find('ps-picture');
            until('seated', () => pic.dataset.action === 'working');
            card.pack_id = 'luna'; window.fire('resize'); frame();
            result.push(pic.dataset.pose, pic.firstChild.src, actor.classList.contains('ps-seated'));
            card.pack_id = 'codex'; window.fire('resize'); frame();
            result.push(pic.dataset.action, pic.firstChild.src.split('/')[5], actor === part('ps-anchor','codex'));
            cleanup();
          });
        """)
        self.assertEqual(observed, ["reading", "/api/pet/asset/custom/luna/reading.png", True,
                                    "working", "codex", True, [0, 0, 0, 0]])

    def test_copy_antigravity_hook_json(self):
        observed = self.stage("""
          const navigator = {clipboard:{writeText:function(s){
            result.push(JSON.parse(s)); return Promise.resolve();
          }}};
          data.hooks = {antigravity:{'memhub-pet':{Stop:[{type:'command'}]}},
                        qoder_cn:{hooks:{QueryEnd:[{hooks:[{type:'command'}]}]}}};
          scenario(function(){
            const drawer = root.find('ps-drawer');
            const hooks = drawer.children.find(section => section.firstChild && section.firstChild.textContent === 'Hook 上报片段');
            hooks.find('ps-actions').children.find(b => b.textContent === '复制 Antigravity Hook').fire('click');
            hooks.find('ps-actions').children.find(b => b.textContent === '复制 Qoder CN Hook').fire('click');
            cleanup();
          });
        """)
        self.assertEqual(observed, [{"memhub-pet": {"Stop": [{"type": "command"}]}},
                                    {"hooks": {"QueryEnd": [{"hooks": [{"type": "command"}]}]}}, [0, 0, 0, 0]])

    def test_crosspet_uses_antigravity_tool_names_for_working_pose(self):
        cases = {
            "reading": ["read_file", "view_file", "list_dir", "find_by_name"],
            "writing": ["write_file", "edit_file", "replace_file_content", "patch"],
            "running": ["run_command", "command_status", "exec", "shell"],
            "searching": ["search_web", "grep_search", "read_url_content", "browse"],
            "delegating": ["invoke_subagent", "codex_exec", "run_workflow", "spawn", "delegate"],
            "drawing": ["generate_image", "image", "draw"],
        }
        tools = [tool for group in cases.values() for tool in group]
        observed = run_dialog_script(DOM + (PET / "web_crosspet.js").read_text("utf-8") +
                                     "const tools = " + json.dumps(tools) + ";\n" + """
          const pic = new Element('span'), player = window.MemHubCrossPetPlayer.create(pic, (p,path) => path);
          const poses = {};
          ['reading','writing','running','searching','delegating','drawing'].forEach(p => {poses[p] = p+'.png';});
          player.setPack({id:'luna',source:'custom',crosspet:{poses:poses}},0); player.request('working');
          tools.forEach(tool => {player.setActivity({last_activity:{tool_name:tool}}); result.push(pic.dataset.pose);});
          player.destroy();
        """)
        self.assertEqual(observed, [pose for pose, group in cases.items() for _ in group])

    def test_dragging_a_guest_interrupts_supervision_and_keeps_her_workstation(self):
        observed = self.stage("""
          data.enabled=true;
          data.snapshot.platforms=[{id:'kimi',name:'Kimi',state:'idle',pack_id:'generic'}];
          scenario(function(){
            root.find('ps-demo').fire('click'); frame();
            const guest=part('ps-anchor','antigravity');
            dragTo(guest,.23,.75); window.fire('resize');
            result.push(bubble(guest).textContent);
            until('guest starts work',()=>part('ps-workstation','antigravity').dataset.state==='overtime');
            dragTo(guest,.8,.82); result.push(bubble(guest).textContent);
            cleanup();
          });
        """)
        self.assertEqual(observed, ['喵呜！才不要加班！', '终于下班啦！', [0,0,0,0]])

    def test_desk_priority_switch_and_glow(self):
        observed = self.stage("""
          data.enabled = true;
          const card = {id:'codex',name:'Codex',state:'working',pack_id:'dragon'};
          data.snapshot.platforms = [card];
          data.packs.dragon = {id:'dragon',source:'custom',states:states,desk:'desk.webp'};
          data.packs.plain = {id:'plain',source:'builtin',states:states};
          data.studio_desks = ['codex'];
          scenario(function(){
            const desk=part('ps-workstation','codex'), art=desk.find('ps-desk-art');
            let src=art.src, changes=0;
            Object.defineProperty(art,'src',{set:function(url){src=url; changes++;},get:function(){return src;}});
            function check(){
              window.fire('resize'); frame();
              result.push([art.src,desk.classList.contains('ps-custom-desk'),changes]);
            }
            check(); card.pack_id='plain'; check(); check();
            data.studio_desks=[]; check();
            data.custom_bg_active={desk:true}; check(); cleanup();
          });
        """)
        self.assertEqual(observed, [
            ["/api/pet/asset/custom/dragon/desk.webp", True, 0],
            ["/api/pet/studio/desk/codex", True, 1],
            ["/api/pet/studio/desk/codex", True, 1],
            ["/api/pet/studio/desk", False, 2],
            ["/api/pet/studio/desk", True, 2], [0, 0, 0, 0]])
        css = (PET / "web_stage.css").read_text("utf-8")
        for state in ("working", "waiting_input", "overtime"):
            self.assertIn(f'.ps-workstation:not(.ps-custom-desk)[data-state="{state}"]::before', css)

    def test_background_drawer_only_prepares_on_click_and_refreshes_all_images(self):
        observed = self.stage("""
          data.custom_bg_dir='isolated/data/pet/custom_bg';
          data.custom_bg_active={day:false,night:false,desk:false};
          scenario(async function(){
            const scene=root.find('ps-scenery'), drawers=root.find('ps-drawer');
            function sources(){return [scene.find('ps-day'),scene.find('ps-night'),root.find('ps-desk-art')].map(n=>n.src);}
            root.find('ps-settings').fire('click');
            result.push(writes.length,drawers.find('ps-bg-path').textContent,sources());
            async function click(b){
              const read=new Promise(resolve=>{onRead=resolve;});
              b.fire('click'); await read; await Promise.resolve();
            }
            await click(drawers.find('ps-prepare-bg'));
            function refreshButton(e){
              if(e.textContent==='刷新图库') return e;
              for(const child of e.children){const found=refreshButton(child); if(found) return found;}
            }
            await click(refreshButton(drawers));
            result.push(writes.map(call=>call[1].action),sources()); cleanup();
          });
        """)
        sources = ["/api/pet/studio/" + name for name in ("day", "night", "desk")]
        self.assertEqual(observed, [0, "isolated/data/pet/custom_bg", sources,
                                    ["prepare_bg_dir", "refresh_packs"],
                                    [url + "/v/1" for url in sources], [0,0,0,0]])

    def test_builtin_cast_names_walking_and_supervision_at_workstation(self):
        with isolated() as root:
            data = overview(Path(root))
        modules = "\n".join((PET / name).read_text("utf-8") for name in ("web_crosspet.js", "web_dialogue.js"))
        result = self.stage(modules + "\ndata.packs = " + json.dumps(data["packs"])
                            + ";\ndata.snapshot.platforms = " + json.dumps(data["snapshot"]["platforms"]) + ";\n" + """
          scenario(function(){
            const cards=anchors(),a=cards[0],b=cards[1],desk=part('ps-workstation',b.dataset.platform);
            const labels=root.find('ps-cast').children.map(chip=>chip.children[1].textContent);
            result.push(labels.sort(),cards.every(lounge));
            root.find('ps-demo').fire('click');
            until('approach',()=>a.find('ps-picture').dataset.pose==='walk-2');
            result.push(a.find('ps-picture').firstChild.src,!bubble(a).textContent);
            until('dialogue',()=>bubble(a).textContent==='进度怎么样啦？');
            result.push(xy(a)[0]<54, Math.abs(xy(a)[0]-xy(b)[0])<=11,
              xy(b).join()===xy(desk).join(), a.classList.contains('ps-supervisor'),
              a.find('ps-picture').dataset.action,b.find('ps-picture').dataset.action,
              a.find('ps-picture').firstChild.src,b.find('ps-picture').firstChild.src,desk.dataset.state);
            until('go home',()=>cards.every(lounge));
            result.push(!bubble(a).textContent && !a.classList.contains('ps-supervisor'));
            cleanup();
          });
        """)
        self.assertEqual(result, [["Claude 娘", "DeepSeek 娘", "GPT 龙娘", "Gemini 娘"], True,
                                  "/api/pet/asset/builtin/gemini/walk-2.webp", True, True, True, True, True,
                                  "supervise", "swamped", "/api/pet/asset/builtin/gemini/delegating.webp",
                                  "/api/pet/asset/builtin/gpt/writing.webp", "working", True, [0, 0, 0, 0]])

    def test_drawer_touch_and_lounge_movement(self):
        result = self.stage("""
          data.config.stage_mode='bench';
          scenario(function(){
            const room=root.find('ps-room'),drawer=room.find('ps-drawer'),a=anchors()[0];
            const pic=a.find('ps-picture'),actor=a.find('ps-actor');
            result.push(drawer.inert, !room.find('ps-view-bench'), !room.find('ps-view-roam'));
            room.find('ps-settings').fire('click');result.push(drawer.inert);
            room.fire('keydown',{key:'Escape'});result.push(drawer.inert);
            actor.fire('click',{detail:1});
            until('touch',()=>pic.dataset.action==='touch_head' && pic.dataset.phase==='loop');
            result.push(bubble(a).textContent,!!root.find('ps-details'));
            until('idle',()=>pic.dataset.action==='idle');
            dragTo(a,.77,.60);
            result.push(xy(a)[1]<77);
            until('lands',()=>lounge(a));
            const home=a.style.left;
            until('wanders',()=>pic.dataset.action==='move' && a.style.left!==home);
            let inside=true;
            for(let i=0;i<1200;i++){frame();inside=inside && anchors().every(lounge);}
            result.push(inside,writes.length);cleanup();
          });
        """)
        self.assertEqual(result,[True,True,True,False,True,'收到你的摸摸啦！',True,True,True,0,[0,0,0,0]])

    def test_work_wait_escape_completion_and_quota(self):
        result=self.stage("""
          data.enabled=true;
          const card={id:'codex',name:'Codex',state:'idle',pack_id:'generic',
            quota:{primary:{used_percent:42,window_minutes:300}}};
          data.snapshot.platforms=[card];
          scenario(function(){
            const a=anchors()[0],pic=a.find('ps-picture'),desk=part('ps-workstation','codex');
            result.push(lounge(a));
            card.state='working';window.fire('resize');
            until('walk to work',()=>pic.dataset.action==='move');
            until('at workstation',()=>a.classList.contains('ps-seated') && pic.dataset.action==='working');
            a.fire('mouseenter');
            const quota=root.find('ps-quota');
            result.push(xy(a).join()===xy(desk).join(),desk.dataset.state,
              [quota.children[0].textContent,quota.children[1].value,quota.children[1].dataset.level]);
            card.state='waiting_input';window.fire('resize');frame();
            dragTo(a,.85,.86);
            result.push(bubble(a).textContent);
            until('back at work',()=>a.classList.contains('ps-seated') && pic.dataset.action==='waiting_input');
            result.push(desk.dataset.state,xy(a).join()===xy(desk).join());
            card.state='done';window.fire('resize');frame();
            until('celebration',()=>pic.dataset.action==='done');
            result.push(a.find('ps-actor').children.some(e=>e.textContent==='✨'));
            for(let i=0;i<60;i++)frame();
            result.push(xy(a).join()===xy(desk).join());
            until('rest after completion',()=>lounge(a) && pic.dataset.action==='idle');
            for(let i=0;i<400;i++)frame();
            result.push(lounge(a),desk.dataset.state,writes.length);cleanup();
          });
        """)
        self.assertEqual(result,[True,True,'working',['5小时剩余 58%',58,'normal'],'活还没干完，溜不掉呀！',
                                'waiting_input',True,True,True,True,'',0,[0,0,0,0]])

    def test_gemini_remaining_uses_platform_and_omits_expired_window(self):
        result = self.stage("""
          data.enabled=true;
          const quota={primary:{used_percent:80,window_minutes:300},secondary:{used_percent:100,window_minutes:10080}};
          data.snapshot.platforms=[{id:'antigravity',name:'自定义名字',state:'idle',pack_id:'generic',quota:quota}];
          scenario(function(){
            const a=part('ps-anchor','antigravity');
            function rows(){
              a.fire('mouseenter');
              return root.find('ps-details').children.filter(e=>e.classList.contains('ps-quota')).map(row=>
                [row.firstChild.textContent,row.children[1].value,row.children[1].dataset.level]);
            }
            result.push(rows());
            quota.primary.resets_at=1;
            result.push(rows());
            cleanup();
          });
        """)
        self.assertEqual(result, [[['Gemini 5小时剩余 20%', 20, 'low'], ['Gemini 本周剩余 0%', 0, 'critical']],
                                  [['Gemini 本周剩余 0%', 0, 'critical']], [0, 0, 0, 0]])

    def test_shift_protest_deadline_early_release_and_natural_expiration(self):
        result=self.stage("""
          scenario(function(){
            const a=part('ps-anchor','codex'),desk=part('ps-workstation','codex'),p=a.find('ps-picture');
            dragTo(a,.20,.82,'pointercancel');frame();result.push(!bubble(a).textContent,desk.dataset.state);
            dragTo(a,.53,.84);
            result.push(bubble(a).textContent,desk.dataset.state,xy(a).join()===xy(desk).join());
            for(let i=0;i<109;i++)frame();
            result.push(bubble(a).textContent);
            frame();result.push(bubble(a).textContent,desk.dataset.state);
            until('work animation',()=>p.dataset.action==='working');
            dragTo(a,.54,.88);
            result.push(bubble(a).textContent,desk.dataset.state,lounge(a));
            until('happy',()=>p.dataset.action==='done');
            for(let i=0;i<100;i++)frame();
            dragTo(a,.20,.85);const start=now;
            for(let i=0;i<1609;i++)frame();
            result.push(now-start,desk.dataset.state);
            frame();result.push(now-start,desk.dataset.state,bubble(a).textContent);
            until('after overtime',()=>lounge(a) && p.dataset.action==='idle');
            result.push(writes.length);cleanup();
          });
        """)
        self.assertEqual(result,[True,'','……加钱。','',True,'……加钱。','','overtime',
                                '终于下班啦！','',True,32180,'overtime',32200,'','总算熬到下班了…',0,[0,0,0,0]])

    def test_live_task_preempts_shift_and_owns_its_desk_on_resize(self):
        result=self.stage("""
          data.enabled=true;
          const card={id:'deepseek',name:'DeepSeek',state:'idle',pack_id:'generic'};
          data.snapshot.platforms=[card];
          scenario(function(){
            const a=anchors()[0],desk=part('ps-workstation','deepseek');
            dragTo(a,.23,.79);result.push(bubble(a).textContent);
            card.state='working';window.fire('resize');
            now+=40000;frame();result.push(desk.dataset.state,!bubble(a).textContent);
            dragTo(a,.85,.85);
            result.push(bubble(a).textContent);
            until('back at desk',()=>a.classList.contains('ps-seated'));
            result.push(xy(a).join()===xy(desk).join(),writes.length);cleanup();
          });
        """)
        self.assertEqual(result,['我这碗白饭还没吃完呢！','working',True,
                                 '活还没干完，溜不掉呀！',True,0,[0,0,0,0]])

    def test_desk_grid_and_two_row_occlusion(self):
        for count, columns in [(4,2),(6,3),(9,5)]:
            with self.subTest(count=count):
                observed=self.stage("const count="+str(count)+";" + """
                  data.enabled=true;
                  for(let i=0;i<count;i++)data.snapshot.platforms.push({id:'a'+i,name:'AI '+i,
                    state:i%2?'working':'waiting_input',pack_id:'generic'});
                  scenario(function(){
                    const cast=anchors(),desks=cast.map(a=>part('ps-workstation',a.dataset.platform));
                    until('all seated',()=>cast.every(a=>a.classList.contains('ps-seated')));
                    const back=cast.filter(a=>xy(a)[1]<85),front=cast.filter(a=>xy(a)[1]>85);
                    const frontZ=Math.min.apply(null,front.map(a=>Number(a.style.zIndex)));
                    result.push(new Set(desks.map(d=>xy(d).join())).size,new Set(desks.map(d=>xy(d)[0])).size,
                      desks.every(d=>xy(d)[0]>=4 && xy(d)[0]<=52 && xy(d)[1]>=78 && xy(d)[1]<=95),
                      cast.every((a,i)=>Number(a.style.zIndex)<Number(desks[i].style.zIndex)),
                      back.every(a=>Number(part('ps-workstation',a.dataset.platform).style.zIndex)<frontZ));
                    cleanup();
                  });
                """)
                self.assertEqual(observed,[count,columns,True,True,True,[0,0,0,0]])
