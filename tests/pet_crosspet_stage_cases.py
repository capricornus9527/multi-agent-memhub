"""Windows JSRT 使用虚拟时钟、固定种子 42 和合成角色验证真实舞台入口。"""
import unittest

from tests.test_pet_stage import DOM, PET, SCRIPTS
from tests.test_wave3_web import run_dialog_script


MODULES = "\n".join((PET / name).read_text("utf-8") for name in
                    ("web_crosspet.js", "web_dialogue.js"))

FIXTURE = """
  const poses = {};
  ('idle idle-2 idle-blink stretch hum yawn asking thinking reading writing searching running ' +
   'delegating drawing proud tired sleeping pat dizzy annoyed puffed redhot sulk coaxed forgiven ' +
   'surprised greet_morning greet_noon greet_afternoon greet_evening greet_night greet_dawn')
   .split(' ').forEach(function(id){ poses[id] = id+'.webp'; });
  const pack = {id:'qwen',name:'千问',mode:'crosspet',source:'custom',crosspet:{poses:poses}};
  function newPlayer() {
    const pic = new Element('span'), symbols = [];
    const player = window.MemHubCrossPetPlayer.create(pic,function(_,path){return 'asset/'+path;},
      function(s){symbols.push(s);});
    player.setPack(pack, 0);
    return {p:player, pic:pic, symbols:symbols};
  }
"""


class CrossPetStageTests(unittest.TestCase):
    def test_l1_work_overload_idle_quota_and_shake_fallbacks(self):
        observed = run_dialog_script(DOM + MODULES + FIXTURE +
                                    "const contract=" + (PET / "animation_spec.json").read_text("utf-8") + ";" + """
          pack.crosspet.poses = {};
          'idle thinking asking proud oops pat surprised running'.split(' ').forEach(
            key => pack.crosspet.poses[key] = key+'.webp');
          [false,true].forEach(shared=>{
            if(shared) Object.assign(pack.crosspet,
              {version:1,action_map:contract.action_map,fallbacks:contract.fallbacks,animations:{}});
            const s=newPlayer(), p=s.p, pic=s.pic;
            p.setActivity({state:'working',last_activity:{tool_name:'read_file'}});
            ['working','dizzy','tired'].forEach(name=>{p.request(name);result.push(pic.dataset.pose);});
            p.request('idle');p.setActivity({quota:{primary:{used_percent:95}}});
            result.push(pic.dataset.pose);p.request('raised');
            for(let i=0;i<7;i++) if(p.drag(i%2?-900:900,0)) result.push(pic.dataset.pose);
            p.destroy();
          });
        """)
        self.assertEqual(observed, ["thinking", "thinking", "thinking", "idle",
                                    "surprised", "surprised", "surprised"] * 2)

    def test_effective_sequences_and_flat_fallbacks(self):
        observed = run_dialog_script(DOM + MODULES + FIXTURE + """
          pack.crosspet = {poses:{idle:'a', 'idle-2':'b', smile:'c', wink:'d'},
            animations:{idle:{type:'static',frames:['idle']},
              wave:{type:'loop',frames:['idle','wink','smile'],fps:4},
              greet:{type:'oneshot',frames:['wink','idle','smile'],frame_ms:[100,300,100]}},
            action_map:{hello:'greet'}, fallbacks:{missing:['absent'], absent:['wink'], default:['idle']}};
          const s=newPlayer(), p=s.p;
          const sample=()=>result.push(s.pic.dataset.pose);
          p.tick(.3);sample();p.request('wave');sample();
          [0.25,0.25,0.25].forEach(dt=>{p.tick(dt);sample();});
          p.request('hello');sample();[.1,.299,.002,2].forEach(dt=>{p.tick(dt);sample();});
          p.request('missing');sample();p.destroy();
        """)
        self.assertEqual(observed, ["idle","idle","wink","smile","idle",
                                    "wink","idle","idle","smile","smile","idle"])

    def test_frame_decode_error_uses_base_and_stale_decode_cannot_replace_new_pack(self):
        observed = run_dialog_script(DOM + MODULES + FIXTURE + """
          let stale;
          Image.prototype.decode = function() {
            const path=this.src;
            return {then:function(ok,fail){
              if(path==='asset/broken') fail();
              else if(path==='asset/slow') stale=ok;
              else ok();
            }};
          };
          pack.crosspet={poses:{idle:'idle',a:'base',b:'broken',c:'slow'},
            animations:{wave:{type:'loop',frames:['a','b','c'],fps:4}}};
          const s=newPlayer(), p=s.p;
          p.request('wave');p.tick(.25);result.push(s.pic.dataset.pose);
          p.tick(.25);
          pack.crosspet={poses:{idle:'replacement'}};
          p.setPack(pack,1);stale();result.push(s.pic.firstChild.src);p.destroy();
        """)
        self.assertEqual(observed, ["a", "asset/replacement"])

    def test_forgiven_prefers_canonical_pose_and_accepts_legacy_alias(self):
        observed = run_dialog_script(DOM + MODULES + FIXTURE + """
          pack.crosspet.poses={'coaxed':'a','coaxed-2':'b',forgiven:'c',idle:'d'};
          [true,false].forEach(canonical=>{
            if(!canonical) delete pack.crosspet.poses.forgiven;
            const s=newPlayer(), p=s.p;
            p.request('raised');p.drag(900,0);p.drag(-900,0);p.drag(900,0);
            p.once('touch_head');p.tick(.95);result.push(s.pic.dataset.pose);p.destroy();
          });
        """)
        self.assertEqual(observed, ["forgiven", "coaxed-2"])

    def test_walk_preloads_numeric_frames_and_reuses_images_on_stage_clock(self):
        observed = run_dialog_script(DOM + MODULES + FIXTURE + """
          const pending = [], paths = [], decoding = [];
          Image.prototype.decode = function(){
            return {then:function(ready){ decoding.push(ready); }};
          };
          const load = Object.getOwnPropertyDescriptor(Image.prototype, 'src').set;
          Object.defineProperty(Image.prototype, 'src', {set:function(url){
            paths.push(url);
            if (url.indexOf('asset/walk-') === 0) pending.push(this);
            else load.call(this, url);
          }});
          pack.crosspet.poses = {idle:'idle.webp',running:'running.webp'};
          ['10','2','4','1','3','extra'].forEach(function(id){
            pack.crosspet.poses['walk-'+id] = 'walk-'+id+'.webp';
          });
          const s = newPlayer(), p = s.p, pic = s.pic;
          result.push(paths.filter(path => path.indexOf('asset/walk-') === 0));
          p.request('move');
          // 图片逆序到达，整组就绪前保持可用的 running 姿态。
          for (let i=pending.length-1; i>0; i--) pending[i].onload();
          p.tick(1);
          result.push(pic.dataset.pose);
          pending[0].onload();
          result.push(pic.dataset.pose, decoding.length);
          decoding.forEach(ready => ready());
          const count = paths.length, sampled = [];
          function sample() {
            sampled.push(pic.dataset.pose);
            if (pending.indexOf(pic.firstChild) < 0 || pic.firstChild.className ||
                pic.children.length !== 1) throw Error('walk frame remounted with new art or animation');
          }
          sample(); p.tick(.14); sample(); p.tick(.015); sample();
          p.setPack(pack, 0); p.request('move');
          for (let i=0; i<4; i++) { p.tick(.155); sample(); }
          result.push(sampled, paths.length === count);
          p.request('idle'); p.request('move'); result.push(pic.dataset.pose); p.destroy();
        """)
        frames = ["walk-1", "walk-2", "walk-3", "walk-4", "walk-10"]
        self.assertEqual(observed, [["asset/" + key + ".webp" for key in frames], "running", "running", 5,
                                    ["walk-1", *frames, "walk-1"], True, "walk-1"])

    def test_walk_cache_follows_source_for_identically_named_packs(self):
        observed = run_dialog_script(DOM + MODULES + FIXTURE + """
          const pic = new Element('span');
          const p = window.MemHubCrossPetPlayer.create(pic, (pkg, path) => pkg.source + '/' + path);
          pack.crosspet.poses = {idle:'idle.webp','walk-1':'walk-1.webp','walk-2':'walk-2.webp'};
          p.setPack(pack, 0); p.request('move');
          result.push(pic.firstChild.src);
          pack.source = 'builtin'; p.setPack(pack, 0);
          result.push(pic.firstChild.src); p.destroy();
        """)
        self.assertEqual(observed, ["custom/walk-1.webp", "builtin/walk-1.webp"])

    def test_unusable_or_replaced_walk_sequence_falls_back(self):
        observed = run_dialog_script(DOM + MODULES + FIXTURE + """
          const pending = [];
          const load = Object.getOwnPropertyDescriptor(Image.prototype, 'src').set;
          Object.defineProperty(Image.prototype, 'src', {set:function(url){
            if (url.indexOf('asset/walk-') === 0) pending.push(this);
            else load.call(this, url);
          }});
          pack.crosspet.poses = {idle:'idle.webp','walk-1':'walk-1.webp','walk-2':'walk-2.webp'};
          const s = newPlayer(), p = s.p;
          p.request('move'); pending[0].onload(); pending[1].onerror(); p.tick(.4);
          result.push(s.pic.dataset.pose);
          p.setPack(pack, 1);
          pack.crosspet.poses = {running:'run.webp','walk-1':'walk-1.webp'};
          p.setPack(pack, 2);
          pending[2].onload(); pending[3].onload(); p.tick(2);
          result.push(s.pic.dataset.pose, pending.length); p.destroy();
        """)
        self.assertEqual(observed, ["idle", "running", 4])

    def test_walk_faces_its_destination_and_leaves_labels_outside_mirror(self):
        observed = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + """
          data.enabled = true; data.config.stage_cast = ['qwen']; data.packs.qwen = pack;
          poses['walk-1'] = 'walk-1.webp'; poses['walk-2'] = 'walk-2.webp';
          const card = {id:'qwen',name:'千问',state:'working',pack_id:'qwen'};
          data.snapshot.characters = [card];
          scenario(function(){
            const a = anchors()[0], mover = a.find('ps-mover'), pic = a.find('ps-picture');
            until('walk towards desk', () => pic.dataset.pose === 'walk-2');
            let x = xy(a)[0]; frame(); result.push(xy(a)[0] < x, mover.dataset.facing);
            until('at desk', () => pic.dataset.action === 'working');
            card.state = 'idle'; window.fire('resize');
            until('walk back', () => pic.dataset.pose === 'walk-2');
            x = xy(a)[0]; frame(); result.push(xy(a)[0] > x, mover.dataset.facing);
            result.push(mover.contains(pic), mover.contains(bubble(a)), mover.contains(a.find('ps-tag')));
            cleanup();
          });
        """)
        self.assertEqual(observed, [True, "left", True, "right", True, False, False, [0, 0, 0, 0]])

    def test_toolbar_supervision_and_manual_chat(self):
        observed = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + """
          data.packs.generic=pack;
          scenario(function(){
            root.find('ps-demo').fire('click');frame();
            const cards=anchors();
            until('supervision at the desk',()=>!!bubble(cards[0]).textContent);
            result.push(cards.map(a=>bubble(a).textContent),
              cards.map(a=>a.find('ps-picture').dataset.pose),writes.length);
            until('curtain',()=>!bubble(cards[0]).textContent);
            root.find('ps-settings').fire('click');root.find('ps-chat').fire('click');
            result.push(writes[0][1]);cleanup();
          });
        """)
        self.assertEqual(observed, [["进度怎么样啦？", "马上给你看！"], ["delegating", "writing"], 0,
                                    {"action": "dialogue", "cast_ids": ["antigravity", "codex"],
                                     "mode": "local", "trigger": "idle"}, [0, 0, 0, 0]])

    def test_offline_cast_protests_works_and_rests_even_after_background_pause(self):
        observed = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + """
          data.packs.generic=pack;data.config.stage_cast=['qwen'];
          scenario(function(){
            const a=anchors()[0],pic=a.find('ps-picture'),desk=part('ps-workstation','qwen');
            dragTo(a,.25,.83);result.push(pic.dataset.pose,bubble(a).textContent);
            now+=2199;frame();result.push(pic.dataset.pose,desk.dataset.state);
            dragTo(a,.72,.83);result.push(pic.dataset.pose,bubble(a).textContent);
            for(let i=0;i<100;i++)frame();
            dragTo(a,.25,.83);
            now+=35000;frame();result.push(pic.dataset.pose,bubble(a).textContent,desk.dataset.state);
            until('back in lounge',()=>lounge(a));result.push(writes.length);cleanup();
          });
        """)
        self.assertEqual(observed,['puffed','加班要配双倍奶茶才行～','writing','overtime','stretch',
                                   '终于下班啦！','tired','总算熬到下班了…','',0,[0,0,0,0]])

    def test_selected_offline_actor_greets_and_blinks(self):
        observed = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + """
          Date.prototype.getHours=function(){return 16;};
          data.packs.qwen=pack;data.enabled=true;data.config.stage_cast=['qwen'];
          data.snapshot.platforms=[{id:'qwen',name:'千问',state:'offline',pack_id:'qwen'}];
          scenario(function(){
            const picture=root.find('ps-picture');
            result.push(picture.dataset.pose);
            until('offline blink',()=>picture.dataset.pose==='idle-blink');
            result.push(root.find('ps-actor').dataset.state,writes.length);
            const s=newPlayer();s.p.request('offline');result.push(s.pic.dataset.pose);
            for(let i=0;i<400 && s.pic.dataset.pose!=='idle-blink';i++)s.p.tick(.02);
            result.push(s.p.action,s.pic.dataset.pose);s.p.destroy();cleanup();
          });
        """)
        self.assertEqual(observed, ["greet_afternoon", "offline", 0, "greet_afternoon",
                                    "offline", "idle-blink", [0, 0, 0, 0]])

    def test_lounge_chat_only_invites_off_duty_cast(self):
        observed = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + """
          data.enabled=true;data.packs.generic=pack;
          data.snapshot.platforms=['codex','qwen','kimi'].map((id,i)=>({
            id:id,name:id,pack_id:'generic',state:i?'idle':'working'
          }));
          scenario(function(){
            for(let i=0;i<2350;i++)frame();
            result.push(writes.map(v=>v[1]),part('ps-anchor','codex').classList.contains('ps-seated'),
              lounge(part('ps-anchor','qwen')),lounge(part('ps-anchor','kimi')));
            cleanup();
          });
        """)
        self.assertEqual(observed,[[{"action":"dialogue","cast_ids":["qwen","kimi"],"trigger":"idle","mode":"auto"}],
                                   True,True,True,[0,0,0,0]])

    def test_walk_ends_with_available_break_pose_and_work_can_interrupt(self):
        observed = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + """
          data.enabled=true;data.config.stage_cast=['qwen'];
          pack.crosspet.poses={idle:'idle.webp',running:'running.webp',drink:'drink.webp',thinking:'thinking.webp'};
          data.packs.qwen=pack;
          const card={id:'qwen',name:'千问',state:'idle',pack_id:'qwen'};
          data.snapshot.characters=[card];
          scenario(function(){
            const a=anchors()[0],pic=a.find('ps-picture');
            until('walk across the lounge',()=>pic.dataset.pose==='running' && lounge(a));
            until('stop to drink',()=>pic.dataset.pose==='drink');
            result.push(lounge(a),a.find('ps-emotion').textContent);
            const spot=a.style.left;
            for(let i=0;i<35;i++)frame();
            result.push(spot===a.style.left,pic.dataset.pose);
            card.state='working';window.fire('resize');frame();result.push(pic.dataset.pose);
            until('arrive at desk',()=>a.classList.contains('ps-seated'));
            result.push(pic.dataset.pose);cleanup();
          });
        """)
        self.assertEqual(observed,[True,'☕',True,'drink','running','thinking',[0,0,0,0]])

    def test_settings_payload_and_cast_selection_survive_polling(self):
        observed = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + """
          data.config.stage_cast=['qwen','workbuddy','kimi']; data.packs.qwen=pack;
          data.packs.kimi={id:'kimi',name:'Kimi 娘'};
          data.snapshot.characters=[{id:'qwen',name:'Qwen 娘',pack_id:'qwen'}];
          data.snapshot.platforms=[{id:'workbuddy',name:'WorkBuddy',pack_id:'generic'}];
          data.llm_status={enabled:false,base_url:'',model:'',cooldown_sec:900,use_memhub_context:true,has_api_key:true};
          async function settled(){for(let i=0;i<12;i++)await Promise.resolve();}
          async function run(){
            mount();await settled();
            const drawer=root.find('ps-drawer'), settings=drawer.find('ps-llm');
            result.push(drawer.find('ps-cast').children.map(c=>c.children[1].textContent),
              writes.length,data.config.stage_cast.slice());
            const fields=settings.children.filter(x=>x.tag==='label').map(x=>x.firstChild);
            const buttons=settings.find('ps-actions').children;
            result.push(fields[0].checked,fields[4].checked,fields[5].value||'',fields[5].placeholder);
            fields[0].checked=true;fields[1].value='http://127.0.0.1:11434/v1';fields[2].value='local';
            fields[4].checked=false;fields[5].value='synthetic';
            fields[5].fire('input');window.fire('resize');result.push(fields[5].value);
            buttons[0].fire('click');await settled();result.push(writes[0][1],fields[5].value);
            buttons[1].fire('click');await settled();result.push(writes[1][1]);
            const box=drawer.find('ps-cast').children[0].firstChild;
            box.checked=false;box.fire('change');await settled();
            result.push(writes[2][1],anchors().length);cleanup();
          }
          run().catch(e=>result.push(String(e)));
        """)
        self.assertEqual(observed, [["Qwen 娘", "Kimi 娘"], 0, ["qwen", "workbuddy", "kimi"],
                                    False, False, "", "已配置，留空保留", "synthetic",
                                    {"action": "llm_config", "llm": {"enabled": True,
                                     "base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                     "cooldown_sec": 900, "use_memhub_context": False},
                                     "api_key": "synthetic"}, "",
                                    {"action": "llm_config", "llm": {}, "clear_key": True},
                                    {"action": "config", "config": {"stage_cast": ["kimi"]}}, 1, [0, 0, 0, 0]])

    def test_consecutive_horizontal_reversals_and_full_reconciliation(self):
        observed = run_dialog_script(DOM + MODULES + FIXTURE + """
          const s = newPlayer(), p=s.p, pic=s.pic;
          p.request('raised');
          for(let i=0;i<16;i++){p.drag(900,20);p.tick(.02);}
          for(let i=0;i<8;i++){p.drag(i%2 ? -90 : 90,900);p.tick(.02);}
          result.push(pic.dataset.pose);
          p.drag(0,0);
          for(let i=0;i<=10;i++) {
            if(p.drag(i%2 ? -900 : 900,20)) result.push(pic.dataset.pose);
            p.tick(.04);
          }
          p.drag(0,0); p.request('idle'); p.tick(2); result.push(pic.dataset.pose);
          let finished=0;
          p.once('touch_head',function(){finished++;});
          result.push(pic.dataset.pose);
          p.tick(1); result.push(pic.dataset.pose, finished);
          p.tick(1.4); result.push(pic.dataset.pose, finished, s.symbols);
          p.destroy(); result.push(pic.children.length);
        """)
        self.assertEqual(observed, ["surprised", "dizzy", "annoyed", "puffed", "redhot", "sulk",
                                    "sulk", "coaxed", "forgiven", 0, "idle", 1,
                                    ["💫", "💢", "💢", "🔥", "💧", "💗"], 0])

    def test_greetings_blink_activity_quota_sleep_and_idle_variants(self):
        observed = run_dialog_script(DOM + MODULES + FIXTURE + """
          [1,8,12,16,20,23].forEach(function(hour){
            Date.prototype.getHours=function(){return hour;};
            const s=newPlayer(); result.push(s.pic.dataset.pose); s.p.destroy();
          });
          const s=newPlayer(), p=s.p, pic=s.pic;
          for(let i=0;i<500;i++){p.tick(.02);if(pic.dataset.pose==='idle-blink')break;}
          result.push(pic.dataset.pose); p.tick(.2); result.push(pic.dataset.pose);
          p.request('working');
          ['thinking','read_file','apply_patch','exec_command','web_search','spawn_agent','imagegen']
            .forEach(function(tool){p.setActivity({last_activity:{tool_name:tool}});result.push(pic.dataset.pose);});
          p.request('idle');p.setActivity({quota:{secondary:{used_percent:95}}});result.push(pic.dataset.pose);
          Date.prototype.getHours=function(){return 2;};
          p.setActivity({}); const idle=new Set();
          for(let i=0;i<6800;i++){p.tick(.02);idle.add(pic.dataset.pose);}
          result.push(pic.dataset.pose,['stretch','hum','yawn','idle-2'].some(x=>idle.has(x)));
        """)
        self.assertEqual(observed, ["greet_dawn", "greet_morning", "greet_noon", "greet_afternoon",
                                    "greet_evening", "greet_night", "idle-blink", "idle", "thinking",
                                    "reading", "writing", "running", "searching", "delegating", "drawing",
                                    "tired", "sleeping", True])

    def test_selected_cast_and_multispeaker_timeline_with_unmount(self):
        observed = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + """
          data.config.stage_cast=['qwen','kimi','claude'];
          data.social_summary={hearts:{'kimi+qwen':6}};
          data.packs.qwen=pack;
          const lines=data.config.stage_cast.map(function(id,i){return {platform:id,text:'第'+i+'句',
            pose:'reading',emotion:'happy',delay_ms:300*i,duration_ms:240};});
          async function run(){
            window.MemHubPetStage.mount(root,function(url,body){
              if(body){writes.push(body);return Promise.resolve({timeline:lines,source:'local'});}
              return Promise.resolve(data);
            });
            await Promise.resolve();
            const cards=anchors();
            result.push(cards.map(c=>c.find('ps-tag').textContent),root.find('ps-cast').children.length,
              root.find('ps-friendship').textContent.indexOf('6/10')>=0);
            for(let i=0;i<6100;i++)frame();
            result.push(writes.length);
            root.find('ps-settings').fire('click');root.find('ps-chat').fire('click');
            await Promise.resolve(); frame();
            result.push(writes[0],bubble(cards[0]).textContent,cards[0].find('ps-picture').dataset.pose);
            until('second speaker',()=>!!bubble(cards[1]).textContent);
            result.push(bubble(cards[0]).textContent,bubble(cards[1]).textContent);
            until('third speaker',()=>!!bubble(cards[2]).textContent);
            result.push(bubble(cards[2]).textContent);
            cleanup();
          }
          run().catch(e=>result.push(String(e)));
        """)
        self.assertEqual(observed, [["千问", "Kimi 娘", "Claude 娘"], 1, True, 0,
                                    {"action": "dialogue", "cast_ids": ["qwen", "kimi", "claude"],
                                     "trigger": "idle", "mode": "local"},
                                    "第0句", "reading", "", "第1句", "第2句", [0, 0, 0, 0]])
