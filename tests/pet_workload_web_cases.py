"""用固定种子 42 和虚拟舞台时钟驱动真实 CrossPet 播放器。"""
import unittest

from tests.pet_crosspet_stage_cases import FIXTURE, MODULES
from tests.test_pet_stage import DOM, SCRIPTS
from tests.test_wave3_web import run_dialog_script


SETUP = """
  const card = {id:'qwen',name:'千问',visible:true,state:'working',pack_id:'qwen',
    last_activity:{tool_name:'apply_patch'}, active_task_count:1, sources:[]};
  data.enabled=true; data.packs.qwen=pack; data.snapshot.characters=[card];
  function update(count, split) {
    card.state=count?'working':'done';
    card.active_task_count=count;
    card.sources=[{label:'WorkBuddy',state:card.state,active_tasks:split?count-1:count}];
    if (split) card.sources.push({label:'Qoder CN',state:'working',active_tasks:1});
    window.fire('resize'); frame();
  }
"""


class WorkloadWebTests(unittest.TestCase):
    def test_pressure_poses_dialogue_and_recovery(self):
        result = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + SETUP + """
          ['writing-2','sprint_sweat','sprint_sweat-2','hectic','hectic-2','relief','relief-2']
            .forEach(k => poses[k]=k+'.webp');
          scenario(function(){
            const a=anchors()[0], pic=a.find('ps-picture');
            function pair() {
              const first=pic.dataset.pose, image=pic.firstChild;
              until('second frame',()=>pic.dataset.pose!==first);
              result.push([first,pic.dataset.pose]);
              until('first frame',()=>pic.dataset.pose===first);
              if (image!==pic.firstChild) throw Error('frame was not reused');
            }
            until('work',()=>pic.dataset.pose==='writing'); pair();
            update(2,false); pair();
            update(2,true); result.push(bubble(a).textContent);
            now+=4500; update(2,true); result.push(bubble(a).textContent);
            now+=41000; frame(); result.push(bubble(a).textContent);
            update(3,true); pair();
            update(6,true); result.push(pic.dataset.pose,anchors().length);
            now+=3500; frame(); result.push(pic.dataset.pose);
            update(1,false); update(0,false);
            const end=now-20+5500;
            result.push(bubble(a).textContent); pair();
            now=end-40; frame(); result.push(pic.dataset.action);
            frame(); result.push(pic.dataset.action,bubble(a).textContent);
            cleanup();
          });
        """)
        rivalry = "WorkBuddy 和 Qoder CN 两边都在催我，要分身啦！"
        self.assertEqual(result, [["writing", "writing-2"], ["sprint_sweat", "sprint_sweat-2"],
                                  rivalry, "", rivalry, ["hectic", "hectic-2"], "dizzy", 1, "tired",
                                  "呼……刚才的 6 个任务总算全部搞定，先坐下喘口气～",
                                  ["relief", "relief-2"], "relief", "idle", "", [0, 0, 0, 0]])

    def test_missing_art_new_wave_and_single_task_completion(self):
        result = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + SETUP + """
          card.active_task_count=2;
          scenario(function(){
            const a=anchors()[0], pic=a.find('ps-picture');
            function sample(){result.push([pic.dataset.pose,bubble(a).textContent]);}
            frame(); sample();
            update(3,false); sample();
            update(1,false); update(0,false); sample();
            update(1,false); sample(); update(0,false); sample();
            cleanup();
          });
        """)
        self.assertEqual(result, [["running", "两个任务一起跑，笔尖都要冒烟啦！"],
                                  ["running", "3 个任务挤在一起，先接住哪一个呀？"],
                                  ["sleeping", "呼……刚才的 3 个任务总算全部搞定，先坐下喘口气～"],
                                  ["writing", ""], ["proud", ""], [0, 0, 0, 0]])

    def test_pair_frequencies_including_unlisted_pose(self):
        observed = run_dialog_script(DOM + MODULES + FIXTURE + """
          const rates={writing:1.8,sprint_sweat:5.2,hectic:3.8,relief:1.1,custom:2};
          Object.keys(rates).forEach(k => {poses[k]=k+'.webp';poses[k+'-2']=k+'-2.webp';});
          const s=newPlayer();
          Object.keys(rates).forEach(k => {
            s.p.request(k);
            const read=()=>s.pic.dataset.pose;
            s.p.tick(.49/rates[k]); const a=read();
            s.p.tick(.02/rates[k]); const b=read();
            s.p.tick(.5/rates[k]); result.push([a,b,read()]);
          });
          s.p.destroy();
        """)
        self.assertEqual(observed, [[k, k + "-2", k] for k in
                                    ("writing", "sprint_sweat", "hectic", "relief", "custom")])

    def test_invisible_finisher_and_immediate_restart_with_new_peak(self):
        result = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + SETUP + """
          card.active_task_count=4;
          scenario(function(){
            const a=anchors()[0], pic=a.find('ps-picture');
            frame(); card.visible=false; update(0,false);
            result.push(anchors().length,pic.dataset.pose,bubble(a).textContent);
            card.visible=true; update(2,false); result.push(pic.dataset.pose,bubble(a).textContent);
            update(0,false); result.push(bubble(a).textContent);
            now+=5500; frame(); window.fire('resize'); frame();
            result.push(pic.dataset.action,bubble(a).textContent);
            cleanup();
          });
        """)
        self.assertEqual(result, [1, "sleeping", "呼……刚才的 4 个任务总算全部搞定，先坐下喘口气～",
                                  "running", "两个任务一起跑，笔尖都要冒烟啦！",
                                  "呼……刚才的 2 个任务总算全部搞定，先坐下喘口气～", "idle", "", [0, 0, 0, 0]])
