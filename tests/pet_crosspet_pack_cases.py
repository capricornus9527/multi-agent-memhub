"""供 test_pet_crosspet 汇总的角色包导入与资产访问回归。"""
import base64
import json
import os
from pathlib import Path
import subprocess
import unittest

from addons.pet.crosspet_import import CHARACTERS, import_crosspet
from addons.pet.packs import discover_packs
from addons.pet.web_api import resource
from memhub.models import HubError
from tests.common import ENTRY, FLAGS, PYTHON, isolated
from tests.test_pet_integration import pet_environment


POSES = """annoyed asking avatar busy_left busy_right bye coaxed-2 coaxed compact delegating dizzy drawing drink
edge_left edge_left_peek edge_right edge_right_peek fest_christmas fest_dragonboat fest_halloween fest_lantern
fest_midautumn fest_national fest_newyear fest_spring forgiven greet_afternoon greet_dawn greet_evening
greet_morning greet_night greet_noon happy hum idle-2 idle-3 idle-blink idle listening mini oops pat portrait-card
portrait proud puffed reading redhot reset reset_bell reset_check reset_hope reset_maybe reset_nope roll_call running
searching sleeping stretch sulk surprised swamped_left swamped_right thinking tired update writing yawn""".split()
# 透明单像素占位图，不依赖上游仓库或立绘。
WEBP = base64.b64decode("UklGRhoAAABXRUJQVlA4TA0AAAAvAAAAEAcQERGIiP4HAA==")
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGMw8ghrAAAC0QFRq3FzlgAAAABJRU5ErkJggg==")


class CrossPetPackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.source = self.root / "crosspet-fixture"
        self.library = self.source / "characters"
        self.library.mkdir(parents=True)
        self.license = self.library / "LICENSE.md"
        self.license.write_text("CC BY-NC-SA 4.0\nAttribution fixture\n", "utf-8")
        self.packs = self.root / "data/pet/custom_packs"

    def character(self, name, poses=("idle",)):
        directory = self.library / name
        directory.mkdir()
        (directory / "character.json").write_text(json.dumps(dict(name=name.upper())), "utf-8")
        for pose in poses:
            (directory / (pose + ".webp")).write_bytes(WEBP)
        return directory

    def cli(self, *args):
        result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, "pet", "import-crosspet",
                                 self.source, "--json", *args], cwd=self.root, env=pet_environment(self.root),
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_top_level_cli_all_poses_license_and_safe_coexistence(self):
        gpt = self.character("gpt", POSES)
        (gpt / "custom_pose.png").write_bytes(PNG)
        (gpt / "idle.png").write_bytes(PNG)
        (gpt / "invalid.name.webp").write_bytes(WEBP)
        (gpt / "private.json").write_text("{}")
        self.character("gemini")
        old = self.packs / "gpt"
        old.mkdir(parents=True)
        (old / "idle.png").write_bytes(PNG)
        self.assertEqual(self.cli("--characters", "gpt,gemini"), dict(imported=["gemini"], skipped=["gpt"]))
        self.assertEqual(discover_packs(self.root)["gpt"]["mode"], "vpet")
        args = ("--characters", "gpt", "--map", "gpt=gpt_crosspet")
        self.assertEqual(self.cli(*args), dict(imported=["gpt_crosspet"], skipped=[]))
        self.assertEqual(self.cli(*args), dict(imported=[], skipped=["gpt_crosspet"]))
        target = self.packs / "gpt_crosspet"
        pack = discover_packs(self.root)["gpt_crosspet"]
        self.assertEqual((pack["mode"], pack["preview"], pack["name"]), ("crosspet", "idle.webp", "GPT"))
        expected = {pose: pose + ".webp" for pose in POSES if pose != "mini"}
        self.assertEqual((target / "mini.webp").read_bytes(), WEBP)
        expected["custom_pose"] = "custom_pose.png"
        self.assertGreater(len(expected), 60)
        self.assertEqual(pack["crosspet"]["poses"], expected)
        self.assertEqual((target / "LICENSE.md").read_bytes(), self.license.read_bytes())
        self.assertEqual((target / "character.json").read_bytes(), (gpt / "character.json").read_bytes())
        self.assertEqual(json.loads((target / "pack.json").read_text("utf-8"))["id"], "gpt_crosspet")
        self.assertFalse((target / "invalid.name.webp").exists())
        self.assertFalse((target / "private.json").exists())
        (target / "private.json").write_text("{}")
        for name in ("private.json", "pack.json", "character.json", "LICENSE.md"):
            with self.subTest(name=name), self.assertRaises(HubError):
                resource(self.root, "asset/custom/gpt_crosspet/" + name)
        self.assertEqual(resource(self.root, "asset/custom/gpt_crosspet/idle.webp")[:2], (WEBP, "image/webp"))

    def test_ten_default_ids_and_mode_priority(self):
        for key in CHARACTERS:
            self.character(key)
        expected = {"gpt", "gemini", "deepseek", "claude", "glm", "qwen", "kimi", "grok", "doubao", "minimax"}
        result = import_crosspet(self.root, self.library)
        self.assertEqual(set(result["imported"]), expected)
        pack = self.packs / "deepseek"
        (pack / "pack.json").unlink()  # 原生包直接发现同样生效。
        discovered = discover_packs(self.root)["deepseek"]
        self.assertEqual((discovered["source"], discovered["mode"]), ("custom", "crosspet"))
        (pack / "character.json").unlink()
        self.assertEqual(discover_packs(self.root)["deepseek"]["mode"], "vpet")

    def test_unsafe_ids_duplicates_and_absent_license_never_publish(self):
        self.character("gpt")
        self.character("gemini")
        for characters, mapping in (("../gpt", {}), ("con", {}), ("gpt", {"gpt": "../gpt"}),
                                    ("gpt", {"gpt": "lpt1"}), ("gpt", {"claude": "new"}),
                                    ("gpt,gemini", {"gemini": "gpt"}), ("gpt,gpt", {})):
            with self.subTest(characters=characters, mapping=mapping), self.assertRaises((ValueError, HubError)):
                import_crosspet(self.root, self.source, characters=characters, mapping=mapping)
        self.license.unlink()
        with self.assertRaises(OSError):
            import_crosspet(self.root, self.source)
        self.assertFalse(self.packs.exists())

    def test_reject_redirected_source_target_and_hardlinked_pose(self):
        gpt = self.character("gpt")
        other = self.root / "unrelated"
        other.mkdir()

        def link_dir(link, source):
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(source), str(link))
            else:
                link.symlink_to(source, target_is_directory=True)

        link_dir(self.library / "alias", gpt)
        with self.assertRaises(ValueError):
            import_crosspet(self.root, self.source, characters="alias")
        self.packs.mkdir(parents=True)
        link_dir(self.packs / "gpt", other)
        with self.assertRaises(ValueError):
            import_crosspet(self.root, self.source, characters="gpt")
        self.assertEqual(list(other.iterdir()), [])
        secret = other / "private"
        secret.write_bytes(b"fixture")
        os.link(secret, gpt / "avatar.webp")
        with self.assertRaises(ValueError):
            import_crosspet(self.root, self.source, characters="gpt", mapping={"gpt": "new"})
        self.assertFalse((self.packs / "new").exists())
        self.assertFalse(list(self.packs.parent.glob(".import-crosspet-*")))
        direct = self.packs / "direct"
        direct.mkdir()
        (direct / "character.json").write_text("{}")
        (direct / "idle.png").write_bytes(PNG)
        os.link(secret, direct / "avatar.webp")
        self.assertEqual(discover_packs(self.root)["direct"]["crosspet"]["poses"], {"idle": "idle.png"})
        with self.assertRaises(HubError):
            resource(self.root, "asset/custom/direct/avatar.webp")
