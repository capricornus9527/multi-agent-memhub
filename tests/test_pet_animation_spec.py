"""共享 CrossPet 契约、旧包兼容与专用素材发现的回归。"""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from addons.pet.animation_spec import effective_contract, render_appendix_markdown, shared_spec
from addons.pet.packs import discover_packs, resolve_asset_path
from tests.common import isolated


class AnimationSpecTests(unittest.TestCase):
    def test_appendix_tracks_contract_and_escapes_table_delimiters(self):
        spec = shared_spec() | {"legacy_pair_fps": 5.25}
        with patch("addons.pet.animation_spec.shared_spec", return_value=spec):
            result = render_appendix_markdown()
        for fragment in ("## 附录 A", "| L1 推荐 | 10 |", "| L2 完整 | 38 |", "2720×148",
                         "`oneshot`", "5.25 fps", "10.4 fps", "`coaxed-2` | `forgiven`",
                         "`walk` | `running`", r"image\|draw\|绘图", "`relief_duration_ms` | `5500`",
                         "`mini`、`qa_*`"):
            self.assertIn(fragment, result)

    def test_business_rules_are_global_and_ordered(self):
        spec = shared_spec()
        contract = effective_contract({}, {"tool_rules": [], "workload": {}})
        self.assertEqual([r["pose"] for r in contract["tool_rules"]],
                         ["delegating", "drawing", "searching", "writing", "reading", "running"])
        self.assertEqual(contract["workload"], spec["workload"])

    def assert_invalid_business(self, **changes):
        raw = json.dumps(shared_spec() | changes)
        with patch.object(Path, "read_text", return_value=raw), self.assertRaises(ValueError):
            shared_spec.__wrapped__()

    def test_reject_invalid_tools(self):
        rule = {"pattern": "write", "pose": "writing"}
        for rules in (None, [], [None], [{}], [dict(rule, extra=True)], [dict(rule, pose="../bad")],
                      *([dict(rule, pattern=p)] for p in (None, 1, "", " ", "[", "x|", "(?i)x"))):
            with self.subTest(rules=rules):
                self.assert_invalid_business(tool_rules=rules)

    def test_reject_invalid_workload(self):
        rules = shared_spec()["workload"]
        for change in ({"relief_duration_ms": 0}, {"overload_interval_ms": -1},
                       {"line_cooldown_ms": 2**31}, {"relief_min_peak_tasks": True},
                       {"max_level": 5}, {"max_level": 2.5}, {"level_poses": {"2": "a"}},
                       {"level_poses": {"2": "a", "3": "/"}}, {"overload_poses": ["a"]},
                       {"overload_poses": ["a", ""]}, {"relief_pose": None}, {"extra": 1}):
            with self.subTest(change=change):
                self.assert_invalid_business(workload=rules | change)
        self.assert_invalid_business(workload={})

    def test_published_tiers_match_builtin_asset_sets_and_rates(self):
        root = self.enterContext(isolated())
        packs = discover_packs(root)
        spec = shared_spec()
        tiers = spec["tiers"]
        self.assertEqual((len(tiers["L1"]["required"]), len(tiers["L1"]["recommended"])), (8, 2))
        base, extra = (set(tiers["L2"][k]) for k in ("base", "additional"))
        self.assertEqual((len(base), len(base | extra)), (31, 38))
        rates = {"writing": 3.6, "sprint_sweat": 10.4, "hectic": 7.6, "relief": 2.2, "walk": 6.5}
        expected = {pose: pose + ".webp" for pose in base | extra}
        for name in ("deepseek", "gpt", "gemini", "claude"):
            with self.subTest(pack=name):
                pack = packs[name]
                pet = pack["crosspet"]
                for field in ("tool_rules", "workload"):
                    self.assertEqual(pet[field], spec[field])
                self.assertTrue(pet["compatibility_mode"])
                self.assertEqual(pet["poses"], expected)
                animations = pet["animations"]
                self.assertEqual(set(animations), {"idle", *rates})
                self.assertEqual(animations["idle"], {"type": "static", "frames": ["idle"]})
                for key, fps in rates.items():
                    frames = ([f"walk-{i}" for i in range(1, 5)] if key == "walk" else [key, key + "-2"])
                    self.assertEqual(animations[key], {"type": "loop", "frames": frames, "fps": fps})
                    self.assertTrue(set(frames) <= pet["poses"].keys())
                self.assertEqual(pack["desk"], "desk.webp")
                directory = resolve_asset_path(root, "builtin", name, pack["desk"]).parent
                manifest = json.loads((directory / "pack.json").read_bytes())
                self.assertEqual((manifest["id"], manifest["poses"]), (name, expected))
                for filename in [*expected.values(), pack["desk"]]:
                    path = resolve_asset_path(root, "builtin", name, filename)
                    with path.open("rb") as stream:
                        header = stream.read(12)
                    self.assertEqual(header[:4] + header[8:], b"RIFFWEBP", path)
                    self.assertEqual(int.from_bytes(header[4:8], "little") + 8, path.stat().st_size, path)

    def test_version_precedes_global_defaults_and_walk_is_naturally_sorted(self):
        poses = dict.fromkeys(("idle", "idle-2", "walk-10", "walk-1", "walk-2"))
        legacy = effective_contract(poses)
        self.assertTrue(legacy["compatibility_mode"])
        self.assertEqual(legacy["animations"]["idle"], {"type": "loop", "frames": ["idle", "idle-2"], "fps": 4})
        self.assertEqual(legacy["animations"]["walk"]["frames"], ["walk-1", "walk-2", "walk-10"])
        for declaration in ({"version": 1}, {"animations": {"idle": {"type": "static"}}}):
            explicit = effective_contract(poses, declaration)
            self.assertFalse(explicit["compatibility_mode"])
            self.assertEqual(explicit["animations"]["idle"], {"type": "static", "frames": ["idle"]})

    def test_r13_reserved_images_cannot_be_poses_or_previews(self):
        with isolated() as root:
            directory = Path(root) / "data/pet/custom_packs/sample"
            directory.mkdir(parents=True)
            for stem in ("mini", "Qa_pose", "qa_preview"):
                (directory / (stem + ".webp")).touch()
            (directory / "character.json").write_text("{}", "utf-8")
            self.assertNotIn("sample", discover_packs(root))
            (directory / "zebra.png").touch()
            manifest = {"preview": "mini.webp", "crosspet": {"version": 1,
                        "animations": {"hi": {"type": "oneshot", "frames": ["zebra"], "frame_ms": [120]}}}}
            (directory / "pack.json").write_text(json.dumps(manifest), "utf-8")
            pack = discover_packs(root)["sample"]
            self.assertEqual(pack["preview"], "zebra.png")
            self.assertEqual(pack["crosspet"]["poses"], {"zebra": "zebra.png"})
            self.assertEqual(pack["crosspet"]["animations"]["hi"], manifest["crosspet"]["animations"]["hi"])

    def test_reject_invalid_primitives_timing_frames_and_versions(self):
        poses = {"idle": "idle.png"}
        loop = {"type": "loop", "frames": ["idle"], "fps": 4}
        for change in ({"hz": 2}, {"type": "ab"}, {"fps": 0}, {"fps": True}, {"frames": ["missing"]},
                       {"frames": []}, {"frame_ms": [100]}, {"type": "static"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                effective_contract(poses, {"animations": {"idle": loop | change}})
        for durations in ([], [0], [True], 100):
            with self.subTest(durations=durations), self.assertRaises(ValueError):
                effective_contract(poses, {"animations": {"idle": {
                    "type": "oneshot", "frames": ["idle"], "frame_ms": durations}}})
        for declaration in ({"version": 2}, {"version": True}, {"animations": None},
                            {"action_map": []}, {"fallbacks": {"idle": "thinking"}}):
            with self.subTest(declaration=declaration), self.assertRaises(ValueError):
                effective_contract(poses, declaration)
