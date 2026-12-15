"""同一份 Python 下发结果分别交给 Win32 选帧与真实 Web 播放器。"""
import json
import unittest
from unittest.mock import patch

from addons.pet.animation_spec import effective_contract, shared_spec
from addons.pet.desktop.art import ab_pose, choose_pose
from addons.pet.workload import WorkloadTracker
from tests.pet_crosspet_stage_cases import FIXTURE, MODULES
from tests.pet_workload_web_cases import SETUP
from tests.test_pet_stage import DOM, SCRIPTS
from tests.test_wave3_web import run_dialog_script


class AnimationParityTests(unittest.TestCase):
    def test_missing_pressure_poses_keep_context_before_work(self):
        poses = {p: p + ".png" for p in ("idle", "reading", "thinking")}
        contract = effective_contract(poses, {"fallbacks": {"overload_dizzy": []}})
        samples = [["read_file", action] for action in ("sprint_sweat", "hectic", "dizzy")]
        samples.append(["unknown", "sprint_sweat"])
        expected = ["reading", "thinking", "reading", "thinking"]
        script = "pack.crosspet=" + json.dumps(dict(contract, poses=poses)) + ";"
        script += "const samples=" + json.dumps(samples) + ";"
        observed = run_dialog_script(DOM + MODULES + FIXTURE + script + """
          const s = newPlayer();
          samples.forEach(pair => {
            s.p.setActivity({state:'working',last_activity:{tool_name:pair[0]}});
            s.p.request(pair[1]);
            result.push(s.pic.dataset.pose);
          });
          s.p.destroy();
        """)
        for (tool, action), web, target in zip(samples, observed, expected, strict=True):
            with self.subTest(tool=tool, action=action):
                self.assertEqual(web, target)
                card = {"state": "working", "last_activity": {"tool_name": tool}}
                self.assertEqual(choose_pose(card, action, poses, contract, overload=action == "dizzy"), target)

    def test_vpet_uses_top_level_workload(self):
        observed = run_dialog_script(DOM + SCRIPTS + """
          data.enabled=true;
          data.workload={max_level:2, relief_duration_ms:1000};
          const card={id:'v',name:'VPet',pack_id:'generic',visible:true,state:'working',active_task_count:4};
          data.snapshot.characters=[card];
          scenario(function(){
            const pic=anchors()[0].find('ps-picture');
            frame(); result.push(pic.dataset.pressure);
            card.state='done'; card.active_task_count=0;
            window.fire('resize'); frame(); result.push(pic.dataset.pressure);
            now+=940; frame(); result.push(pic.dataset.pressure);
            frame(); result.push(pic.dataset.pressure);
            cleanup();
          });
        """)
        self.assertEqual(observed, ["2", "5", "5", "", [0, 0, 0, 0]])

    def test_r09_first_available_tool_match(self):
        for tool, extra, expected in (("DRAW_write", "drawing writing", "drawing"),
                                      ("DRAW_write", "writing", "writing"),
                                      ("DRAW_write", "", "thinking"),
                                      ("read_url_content", "reading", "reading"),
                                      (None, "writing", "thinking"), (42, "writing", "thinking"),
                                      (["write"], "writing", "thinking"), ({"name": "read"}, "reading", "thinking")):
            with self.subTest(tool=tool, extra=extra):
                poses = {p: p + ".png" for p in ("idle thinking " + extra).split()}
                contract = effective_contract(poses)
                card = {"state": "working", "last_activity": {"tool_name": tool}}
                self.assertEqual(choose_pose(card, None, poses, contract), expected)
                script = "pack.crosspet=" + json.dumps(dict(contract, poses=poses)) + ";"
                observed = run_dialog_script(DOM + MODULES + FIXTURE + script + """
                  const s = newPlayer();
                  s.p.setActivity(""" + json.dumps(card) + """);
                  s.p.request('working');
                  result.push(s.pic.dataset.pose);
                  s.p.destroy();
                """)
                self.assertEqual(observed, [expected])

    def test_r11_r12_custom_pressure_timing_and_poses(self):
        rules = dict(shared_spec()["workload"], overload_interval_ms=500, relief_duration_ms=1000,
                     overload_poses=["tired", "dizzy"], relief_pose="sleeping")
        with patch.dict(shared_spec(), workload=rules):
            tracker = WorkloadTracker()
            native = [tracker.update(count, (), t).pose or "idle"
                      for count, t in [(6, 0), (6, .5), (0, 1), (0, 1.98), (0, 2)]]
            contract = effective_contract({"idle": "idle.webp"})
        script = "Object.assign(pack.crosspet," + json.dumps(contract) + ");"
        observed = run_dialog_script(DOM + SCRIPTS + MODULES + FIXTURE + SETUP + script + """
          card.active_task_count=6;
          scenario(function(){
            const pic=anchors()[0].find('ps-picture');
            function sample(){result.push(pic.dataset.pose);}
            frame(); sample();
            now+=480; frame(); sample();
            update(0,false); sample();
            now+=940; frame(); sample();
            frame(); sample();
            cleanup();
          });
        """)
        self.assertEqual(native, ["tired", "dizzy", "sleeping", "sleeping", "idle"])
        self.assertEqual(observed, native + [[0, 0, 0, 0]])

    def compare_frames(self, names, declaration, samples, expected):
        poses = {name: name + ".png" for name in names.split()}
        contract = effective_contract(poses, declaration)
        script = "pack.crosspet=" + json.dumps(dict(contract, poses=poses)) + ";"
        script += "const samples=" + json.dumps(samples) + ";"
        observed = run_dialog_script(DOM + MODULES + FIXTURE + script + """
          const s = newPlayer();
          samples.forEach(pair => {
            s.p.request(pair[0]);
            s.p.tick(pair[1]);
            result.push(s.pic.dataset.pose);
          });
          s.p.destroy();
        """)
        self.assertEqual(observed, expected)
        native = []
        previous, elapsed = None, 0
        for action, delta in samples:
            elapsed = delta if previous != action else elapsed + delta
            previous = action
            pose = choose_pose({"state": "idle"}, action, poses, contract)
            native.append(ab_pose(pose, contract["animations"], elapsed))
        self.assertEqual(native, expected)

    def test_r01_l1_recommended_read_file_prefers_working_target(self):
        tier = shared_spec()["tiers"]["L1"]
        poses = {key: key + ".png" for key in tier["required"] + tier["recommended"]}
        contract = effective_contract(poses)
        card = {"state": "working", "last_activity": {"tool_name": "read_file"}}
        self.assertEqual(choose_pose(card, None, poses, contract), "thinking")
        script = "pack.crosspet=" + json.dumps(dict(contract, poses=poses)) + ";"
        script += "const card=" + json.dumps(card) + ";"
        observed = run_dialog_script(DOM + MODULES + FIXTURE + script + """
          const s = newPlayer();
          s.p.setActivity(card);
          s.p.request(card.state);
          result.push(s.pic.dataset.pose);
          s.p.destroy();
        """)
        self.assertEqual(observed, ["thinking"])

    def test_r05_alias_is_not_a_frame_of_coaxed(self):
        for suffix, resolved in (("", "coaxed-2"), (" forgiven", "forgiven")):
            with self.subTest(resolved=resolved):
                self.compare_frames("idle coaxed coaxed-2" + suffix, {},
                                    [("coaxed", .3), ("coaxed-2", 0), ("forgiven", 0)],
                                    ["coaxed", resolved, resolved])

    def test_r09_action_context_wins_without_following_target_chain(self):
        self.compare_frames("idle pat surprised", {
            "action_map": {"special": "absent", "empty": "absent"},
            "fallbacks": {"special": ["missing", "pat"], "empty": [],
                          "absent": ["surprised"], "missing": ["special", "surprised"]}},
            [("special", 0), ("empty", 0), ("missing", 0)], ["pat", "idle", "surprised"])

    def test_r08_variable_loop_and_fixed_oneshot(self):
        frames = ["a", "b", "c"]
        self.compare_frames("idle a b c", {"animations": {
            "wave": {"type": "loop", "frames": frames, "frame_ms": [125, 250, 125]},
            "bow": {"type": "oneshot", "frames": frames, "fps": 4}}},
            [("wave", t) for t in (0, .125, .125, .125, .125)] +
            [("bow", t) for t in (0, .25, .25, 1)], list("abbcaabcc"))
