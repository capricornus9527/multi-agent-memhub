"""在独立项目根中验证 VPet 图集、逐帧动作与素材访问。"""
import json
from pathlib import Path
import struct
import unittest
from xml.etree import ElementTree

from addons.pet.packs import ACTIONS, discover_packs, resolve_asset_path
from addons.pet.web_api import resource
from memhub.models import HubError
from tests.common import isolated


class VPetPackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.pack = self.root / "data" / "pet" / "custom_packs" / "dragon"
        self.pack.mkdir(parents=True)

    def put(self, path, content=b""):
        asset = self.pack / path
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_bytes(content)

    def manifest(self, states):
        self.put("pack.json", json.dumps({"states": states}).encode())

    def states(self):
        return discover_packs(self.root)["dragon"]["states"]

    def test_optional_desk_is_safe_and_never_inferred_as_action(self):
        self.put("idle.png")
        self.put("desk.webp", b"table")
        self.put("desk.png")
        packs = discover_packs(self.root)
        for key in ("gpt", "deepseek", "gemini", "dragon"):
            self.assertEqual(packs[key]["desk"], "desk.webp")
        self.assertNotIn("desk", packs["dragon"]["states"])
        key = "asset/custom/dragon/desk.webp/v/2"
        self.assertEqual(resource(self.root, key)[0], b"table")
        self.put("pack.json", b'{"states":{"idle":"idle.png"},"desk":"other.png"}')
        self.put("other.png")
        self.assertEqual(discover_packs(self.root)["dragon"]["desk"], "other.png")
        (self.pack.parent / "linked").hardlink_to(self.pack / "other.png")
        (self.pack.parent / "linked2").hardlink_to(self.pack / "desk.webp")
        self.assertEqual(discover_packs(self.root)["dragon"]["desk"], "desk.png")
        with self.assertRaises(HubError):
            resource(self.root, key)
        (self.pack / "desk.png").unlink()
        (self.pack.parent / "outside.png").write_bytes(b"private")
        self.put("pack.json", b'{"states":{"idle":"idle.png"},"desk":"../outside.png"}')
        self.assertNotIn("desk", discover_packs(self.root)["dragon"])

    def test_generic_action_phases_change_internal_poses(self):
        pack = discover_packs(self.root)["generic"]
        self.assertEqual(pack["mode"], "vpet")
        sheet = pack["states"]["idle"]["loop"]["path"]
        asset = resolve_asset_path(self.root, "builtin", "generic", sheet)
        # 每个画格的外层 transform 只是它在图集内的位置，比较内部部件姿势。
        frames = ElementTree.parse(asset).getroot()[-1].findall("{http://www.w3.org/2000/svg}g")
        for name in ACTIONS:
            action = pack["states"][name]
            with self.subTest(action=name):
                self.assertEqual(set(action), {"start", "loop", "end"})
                for clip in action.values():
                    self.assertEqual(clip["path"], sheet)
                    start = clip.get("frame_offset", 0)
                    stop = start + clip["frame_count"]
                    self.assertLessEqual(stop, len(frames))
                    poses = {b"".join(ElementTree.tostring(part) for part in frame)
                             for frame in frames[start:stop]}
                    self.assertGreater(len(poses), 1)

    def test_directory_phases_natural_order_default_alias_and_durations(self):
        files = ("default/start/frame_80ms.png", "default/loop/10_120.png",
                 "default/loop/2.webp", "default/loop/1_60.PNG", "default/end/1.png",
                 "move/frame_11.png", "move/frame_3.png", "move/readme.json")
        for name in files:
            self.put(name)
        states = self.states()
        self.assertEqual(states["idle"], states["default"])
        action = states["idle"]
        self.assertEqual(set(action), {"start", "loop", "end"})
        self.assertEqual(action["start"]["frames"][0]["duration_ms"], 80)
        self.assertEqual(action["loop"]["frames"], [
            {"path": "default/loop/1_60.PNG", "duration_ms": 60},
            {"path": "default/loop/2.webp", "duration_ms": 100},
            {"path": "default/loop/10_120.png", "duration_ms": 120},
        ])
        self.assertEqual(set(states["move"]), {"loop"})
        self.assertEqual(states["move"]["loop"]["frames"], [
            {"path": "move/frame_3.png", "duration_ms": 100},
            {"path": "move/frame_11.png", "duration_ms": 100},
        ])
        self.assertFalse((self.pack / "pack.json").exists())

    def test_manifest_clip_formats_and_video_endpoint(self):
        self.put("sheet.png")
        self.put("motion.WebM", b"webm fixture")
        self.put("tip.webp")
        self.manifest({"working": {
            "start": {"frames": ["tip.webp", {"path": "sheet.png", "duration_ms": 220}], "fps": 12},
            "loop": {"type": "spritesheet", "path": "sheet.png", "frame_width": 24,
                     "frame_height": 48, "frame_count": 4, "frame_offset": 8},
            "end": "motion.WebM"}, "idle": {"type": "webp", "path": "tip.webp", "duration_ms": 600}})
        states = self.states()
        self.assertEqual(states["working"]["start"]["fps"], 12)
        self.assertEqual(states["working"]["start"]["frames"][1]["duration_ms"], 220)
        self.assertEqual(states["working"]["loop"]["frame_offset"], 8)
        self.assertEqual(states["working"]["end"], {"type": "webm", "path": "motion.WebM"})
        self.assertEqual(states["idle"]["duration_ms"], 600)
        self.assertEqual(resource(self.root, "asset/custom/dragon/motion.WebM")[:2],
                         (b"webm fixture", "video/webm"))
        with self.assertRaises(HubError):
            resource(self.root, "asset/custom/dragon/pack.json")

    def test_animated_image_cycle_durations(self):
        # GIF 的图像数据、WebP 的图块与 PNG 的 CRC 无需解码即可读取时长。
        frame = bytes.fromhex("2c 0000 0000 0100 0100 00 02 02 4401 00")
        gif = b"GIF89a" + bytes.fromhex("0100 0100 80 00 00 000000 ffffff")
        for delay in (5, 12):
            gif += b"\x21\xf9\x04\x00" + struct.pack("<H", delay) + b"\x00\x00" + frame
        self.put("start.gif", gif + b";")
        png = b"\x89PNG\r\n\x1a\n"
        riff = b"WEBP"
        for delay in (50, 120):
            chunk = bytes(20) + struct.pack(">HHBB", delay, 1000, 0, 0)
            png += struct.pack(">I", len(chunk)) + b"fcTL" + chunk + bytes(4)
            riff += b"ANMF" + struct.pack("<I", 16) + bytes(12) + delay.to_bytes(3, "little") + b"\x00"
        self.put("loop.webp", b"RIFF" + struct.pack("<I", len(riff)) + riff)
        self.put("end.apng", png)
        self.manifest({"touch_head": {"start": "start.gif", "loop": "loop.webp", "end": "end.apng"}})
        self.assertEqual([clip["duration_ms"] for clip in self.states()["touch_head"].values()],
                         [170, 170, 170])

    def test_invalid_nested_specs_are_isolated_from_other_packs(self):
        self.put("a.png")
        self.put("a.webm")
        for action in (
            {"start": "a.png"}, {"loop": {"frames": []}},
            {"loop": {"frames": [{"path": "a.png", "duration_ms": 0}]}},
            {"loop": {"frames": [{"path": "a.png", "duration_ms": True}]}},
            {"loop": {"frames": ["pack.json"]}}, {"loop": {"frames": ["../a.png"]}},
            {"loop": {"frames": ["a.webm"]}}, {"loop": {"type": "webm", "path": "a.png"}},
            {"loop": {"type": "spritesheet", "path": "a.png", "frame_width": 1,
                      "frame_height": 1, "frame_count": 1, "frame_offset": -1}},
        ):
            with self.subTest(action=action):
                self.manifest({"idle": action})
                found = discover_packs(self.root)
                self.assertNotIn("dragon", found)
                self.assertIn("generic", found)
