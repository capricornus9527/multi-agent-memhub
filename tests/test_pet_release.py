"""验证空配置下办公区实际拿到的发行素材，防止源码树里的图库掩盖漏打包。"""
from pathlib import Path
import unittest
from unittest.mock import patch
import zipfile

from addons.pet import packs
from addons.pet.web_api import overview, resource
from tests.common import isolated
from tools import release_check


class PetReleaseTests(unittest.TestCase):
    def test_clean_release_maps_platforms_and_serves_art(self):
        root = Path(self.enterContext(isolated()))
        bundle = root.parent / "core.zip"
        install = root.parent / "program"
        release_check.build(bundle)
        with zipfile.ZipFile(bundle) as archive:
            for name in archive.namelist():
                if name.startswith(("addons/pet/packs/", "addons/pet/assets/")):
                    archive.extract(name, install)
        pet = install / "addons/pet"
        self.enterContext(patch.object(packs, "_BUILTIN", pet / "packs/default"))
        self.enterContext(patch.object(packs, "_STUDIO", pet / "assets/studio"))
        data = overview(root)
        expected = {"codex": "gpt", "antigravity": "gemini", "claude": "claude", "dsh": "deepseek"}
        actual = {card["id"]: card["pack_id"] for card in data["snapshot"]["platforms"]}
        self.assertEqual({key: actual[key] for key in expected}, expected)
        self.assertIn("generic", data["packs"])
        routes = ["studio/day", "studio/night", "studio/desk", "studio/desk/claude"]
        for family in expected.values():
            pack = data["packs"][family]
            self.assertEqual((pack["source"], pack["mode"]), ("builtin", "crosspet"))
            poses = pack["crosspet"]["poses"]
            self.assertEqual(len(poses), 38)
            self.assertNotIn(pack["desk"], poses.values())
            routes.extend(f"asset/builtin/{family}/{file}" for file in (*poses.values(), pack["desk"]))
        for route in routes:
            body, mime, _ = resource(root, route)
            self.assertEqual((mime, body[8:12]), ("image/webp", b"WEBP"), route)
        self.assertFalse((root / "data/pet").exists())
