"""在真实舞台 JS 上验证模型来源和抽屉交互，使用独立的探针响应。"""
import unittest

from tests.test_pet_stage import DOM, SCRIPTS
from tests.test_wave3_web import run_dialog_script


def stage(script):
    return run_dialog_script(DOM + SCRIPTS + """
        function descendants(node) {
          return [node].concat(...node.children.map(descendants));
        }
        function visibleText(node) {
          return descendants(node).map(n => n.textContent).filter(Boolean).join(' ');
        }
    """ + script)


class PetStageModelTests(unittest.TestCase):
    def test_one_model_shows_both_platforms_and_only_percentage_items_get_bars(self):
        observed = stage("""
          data.enabled = true;
          data.snapshot.platforms = ['workbuddy', 'qoder_cn'].map(id =>
            ({id:id, name:id, state:'working', pack_id:'generic'}));
          data.snapshot.characters = [{id:'deepseek', name:'DeepSeek 娘', visible:true,
            state:'working', pack_id:'generic', primary_platform:'workbuddy', active_task_count:3,
            sources:[
              {platform:'workbuddy',label:'WorkBuddy',active_tasks:2,state:'working',
               quota:{items:[{label:'周额度', remaining_percent:62}, {label:'时段', remaining_percent:25},
                 {label:'临界', remaining_percent:10}, {label:'空窗口', remaining_percent:0},
                 {label:'过期额度', remaining_percent:90, resets_at:1}]}},
              {platform:'qoder_cn',label:'Qoder CN',active_tasks:1,state:'working',
               quota:{items:[{label:'积分余额', text:'剩余 1,240 积分'}]}}
            ]}];
          scenario(function() {
            const cast = anchors();
            result.push(cast.map(a => a.dataset.platform));
            cast[0].fire('mouseenter');
            const details = root.find('ps-details');
            const sources = descendants(details).filter(n => n.classList.contains('ps-source'));
            result.push(sources.map(n => [visibleText(n), descendants(n)
              .filter(e => e.tag === 'progress').map(p => [p.value,p.max,p.dataset.level])]));
            result.push(visibleText(details.find('ps-task-total')));
            cleanup();
          });
        """)
        actors, sources, summary, cleaned = observed
        self.assertEqual(actors, ["deepseek"])
        self.assertEqual(len(sources), 2)
        work, qoder = sources
        self.assertRegex(work[0], r"WorkBuddy.*2 个任务")
        self.assertRegex(work[0], r"周额度.*62%")
        self.assertNotIn("过期额度", work[0])
        self.assertEqual(work[1], [[62, 100, "normal"], [25, 100, "low"],
                                   [10, 100, "critical"], [0, 100, "critical"]])
        self.assertRegex(qoder[0], r"Qoder CN.*1 个任务.*剩余 1,240 积分")
        self.assertEqual(qoder[1], [])
        self.assertIn("3 个任务", summary)
        self.assertEqual(cleaned, [0, 0, 0, 0])

    def test_summon_controls_read_server_preferences_and_save_both_directions(self):
        observed = stage("""
          data.config.summon_mode = 'always';
          data.config.idle_hide_sec = 0;
          scenario(async function() {
            root.find('ps-settings').fire('click');
            const summon = root.find('ps-summon-mode'), idle = root.find('ps-idle-hide');
            result.push([summon.value, idle.value, writes.length]);
            async function change(select, value) {
              const next = new Promise(resolve => { onRead = resolve; });
              select.value = value; select.fire('change');
              await next; await Promise.resolve();
            }
            await change(summon, 'on_demand'); await change(idle, '300');
            await change(summon, 'always'); await change(idle, '0');
            result.push(writes, [summon.value, idle.value]);
            cleanup();
          });
        """)
        changes = [{"summon_mode": "on_demand"}, {"idle_hide_sec": 300},
                   {"summon_mode": "always"}, {"idle_hide_sec": 0}]
        self.assertEqual(observed, [["always", "0", 0],
                                    [["/api/pet", {"action": "config", "config": patch}]
                                     for patch in changes], ["always", "0"], [0, 0, 0, 0]])

    def test_registered_probe_lists_on_open_and_runs_only_the_selected_platform(self):
        observed = stage("""
          const calls = [];
          const provider = {id:'studio_probe', label:'工作室 CLI', enabled:true,
                            modes:['quota','status'], quota_pools:['gemini','claude']};
          function api(url, body) {
            calls.push([url, body || null]);
            if (url === '/api/pet/providers') return Promise.resolve({providers:[provider]});
            if (body && body.mode === 'status') return Promise.resolve({result:{
              ok:false, platform:provider.id, reason:'暂无活跃回合'}});
            if (body && body.action === 'provider_test') return Promise.resolve({result:{
              ok:true, platform:provider.id, pool:'claude', updated_at:123,
              items:[{label:'月余额',text:'剩余 750 积分'}]}});
            return Promise.resolve(data);
          }
          async function waitFor(predicate) {
            for (let n=0; n<24; n++) {
              if (predicate()) return;
              await Promise.resolve();
            }
            throw Error('探针交互未完成');
          }
          window.MemHubPetStage.mount(root, api);
          Promise.resolve().then(async function() {
            result.push(calls.slice());
            root.find('ps-settings').fire('click');
            await waitFor(() => root.find('ps-provider'));
            const row = root.find('ps-provider'), mode = row.find('ps-probe-mode');
            result.push(visibleText(row), calls.slice());
            mode.value = mode.children.find(o => o.textContent.indexOf('claude') >= 0).value;
            mode.fire('change');
            const test = row.find('ps-probe-test'), report = row.find('ps-probe-result');
            test.fire('click'); test.fire('click');
            await waitFor(() => !test.disabled && visibleText(report).indexOf('750') >= 0);
            result.push(visibleText(report));
            mode.value = mode.children.find(o => o.textContent === '状态').value;
            mode.fire('change'); test.fire('click');
            await waitFor(() => !test.disabled && report.textContent.indexOf('暂无活跃回合') >= 0);
            result.push(calls.filter(c => c[1]), report.textContent);
            cleanup();
          }).catch(err => result.push(String(err)));
        """)
        first, label, opened, report, requests, reason, cleaned = observed
        self.assertEqual(first, [["/api/pet", None]])
        self.assertIn("工作室 CLI", label)
        self.assertEqual(opened, first + [["/api/pet/providers", None]])
        probe = {"action": "provider_test", "platform": "studio_probe"}
        self.assertEqual(requests, [["/api/pet", dict(probe, mode="quota", pool="claude")],
                                    ["/api/pet", dict(probe, mode="status")]])
        self.assertIn("750 积分", report)
        self.assertIn("暂无活跃回合", reason)
        self.assertEqual(cleaned, [0, 0, 0, 0])
