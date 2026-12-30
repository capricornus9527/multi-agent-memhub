"""用独立源码包实际启动，防止当前工作树掩盖缺失模块。"""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
import zipfile

from addons.pet import version as pet_version
from memhub import config
from memhub.models import HubError
from tests import host_environment
from tests.common import FLAGS, PYTHON, isolated
from tools import build_pet, release_check as release


class PetComponentReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Path(cls.enterClassContext(isolated()))
        cls.full, cls.core, cls.pet = (cls.folder / name for name in ("all.zip", "core.zip", "pet.zip"))
        release.build(cls.full)
        release.build(cls.core, component="core")
        release.build(cls.pet, component="pet")

    def test_inventory_matches_complete_release_and_excludes_private_art(self):
        result = release.verify_split(self.full, self.core, self.pet)
        self.assertEqual(result["files"], result["core"] + result["pet"])
        with zipfile.ZipFile(self.full) as full:
            self.assertNotIn("component", json.loads(full.read("MANIFEST.json")))
            self.assertEqual(set(full.namelist()), release.FILES | {"MANIFEST.json"})
        for part, bundle in (("core", self.core), ("pet", self.pet)):
            with zipfile.ZipFile(bundle) as archive:
                manifest = json.loads(archive.read("MANIFEST.json"))
                self.assertEqual(manifest["component"], part)
                self.assertEqual(manifest["version"], pet_version.VERSION if part == "pet" else release.VERSION)
                if part == "pet":
                    self.assertEqual(manifest["api_version"], 1)
                    self.assertEqual(manifest["core_min"], "v1.4.4")
                    self.assertEqual(manifest["core_max"], "v1.99.99")
                for name in manifest["files"]:
                    self.assertEqual(name.startswith("addons/pet/"), part == "pet", name)
                    self.assertFalse(name.startswith(("studio/", "data/")), name)
                    self.assertNotRegex(name, r"(?:custom_packs|local-packs|gpt-dragon-c2)")

    def test_core_links_are_self_contained(self):
        report = release.verify(self.core, component="core")
        self.assertEqual(report["cross_component_link_files"], [])
        self.assertEqual(report["broken_link_files"], [])

    def test_kind_must_be_chosen_by_verifier(self):
        for path, expected in ((self.core, None), (self.core, "pet"), (self.pet, "core"),
                               (self.full, "pet"), (self.full, "unknown")):
            with self.subTest(kind=expected), self.assertRaises(ValueError):
                release.verify(path, component=expected)

    def slot(self):
        install = self.folder / self._testMethodName
        core = install / "versions/v1.4.5"
        core.mkdir(parents=True)
        for name in ("MANIFEST.json", "MemoBridgeWindow.exe"):
            (core / name).touch()
        self.enterContext(patch.object(config, "ROOT", core))
        return install / "components/pet"

    def test_slot_compatibility(self):
        slot = self.slot()
        self.assertEqual(config.pet_component_status()["state"], "absent")
        folder = slot / "versions/v1.4.4"
        with zipfile.ZipFile(self.pet) as pet:
            pet.extractall(folder)
        self.assertEqual(config.pet_component_status()["state"], "broken")
        (slot / "active.json").write_text('{"active":"v1.4.4"}')
        path = folder / "MANIFEST.json"
        doc = dict(json.loads(path.read_bytes()), version="v1.4.4", core_min="v1.4.4", core_max="v1.4.10")
        for core, state, changes in (
            ("v1.4.4", "installed", {}), ("v1.4.5", "installed", {}), ("v1.4.10", "installed", {}),
            ("v1.4.3", "incompatible", {}), ("v1.4.11", "incompatible", {}),
            ("v2.0.0", "installed", dict(core_max="v2.0.0")),
            ("v1.4.5", "incompatible", dict(api_version=2)),
            ("v1.4.5", "broken", dict(channel="preview")), ("v1.4.5", "broken", dict(channel=None)),
            ("v1.4.5", "broken", dict(api_version=True)), ("v1.4.5", "broken", dict(component="core")),
            ("v1.4.5", "broken", dict(core_min="v1.4.11")), ("v1.4.5", "broken", dict(core_max="*")),
            ("v1.4.5", "broken", dict(version="v1.4.5")), ("v1.4.5", "broken", dict(files={})),
        ):
            with self.subTest(core=core, changes=changes), patch("memhub.version.VERSION", core):
                path.write_text(json.dumps(dict(doc, **changes)))
                self.assertEqual(config.pet_component_status()["state"], state)
                if state == "installed":
                    self.assertEqual(config.pet_root(), folder)
                else:
                    with self.assertRaises(HubError) as error:
                        config.ensure_pet_importable()
                    self.assertEqual(error.exception.code, "PET_" + state.upper())
                    self.assertNotIn(str(folder), sys.path)

    def test_slot_rejects_unlisted_changed_and_redirected_files(self):
        slot = self.slot()
        folder = slot / "versions" / pet_version.VERSION
        with zipfile.ZipFile(self.pet) as pet:
            pet.extractall(folder)
        pointer = slot / "active.json"
        for raw in ('{"active":"../escape"}', '{"active":"v1.0.0","active":"' + pet_version.VERSION + '"}', '[]'):
            pointer.write_text(raw)
            self.assertEqual(config.pet_component_status()["state"], "broken")
        pointer.write_text(json.dumps(dict(active=pet_version.VERSION)))
        self.assertTrue(config.pet_installed())
        extra = folder / "addons/pet/extra.py"
        extra.touch()
        self.assertEqual(config.pet_component_status()["state"], "broken")
        extra.unlink()
        script = folder / "addons/pet/providers/codex_cli.py"
        alias = slot / "alias.py"
        alias.hardlink_to(script)
        self.assertEqual(config.pet_component_status()["state"], "broken")
        alias.unlink()
        script.write_bytes(b"changed")
        self.assertEqual(config.pet_component_status()["state"], "broken")
        script.unlink()
        self.assertEqual(config.pet_component_status()["state"], "broken")

    def test_checksums_cover_the_independent_pet_archive(self):
        folder = self.folder / "checksums"
        build_pet.build_pet(folder)
        report = build_pet.audit(folder)
        self.assertEqual(report["release_tag"], "pet-" + pet_version.VERSION)
        self.assertEqual(report["broken_link_files"], [])
        self.assertEqual(report["cross_component_link_files"], [])
        proof = folder / "BUILD.json"
        proof.write_bytes(proof.read_bytes().replace(report["release_tag"].encode(), b"wrong-tag"))
        sums = folder / "SHA256SUMS.txt"
        sums.write_bytes(b"".join(f"{sha256((folder / n).read_bytes()).hexdigest()}  {n}\n".encode()
                                  for n in (build_pet.PET_ARCHIVE, proof.name)))
        with self.assertRaisesRegex(ValueError, "BUILD.json"):
            build_pet.audit(folder)

    def changed(self, source, label, name=None, **metadata):
        """模拟重算了自身清单的异版归档，其他分包及本机白名单保持原样。"""
        target = self.folder / (label + ".zip")
        with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "x") as new:
            doc = json.loads(old.read("MANIFEST.json"))
            doc.update(metadata)
            for item in doc["files"]:
                data = old.read(item)
                if item == name:
                    data += b"\n"
                    doc["files"][item] = sha256(data).hexdigest()
                new.writestr(item, data)
            new.writestr("MANIFEST.json", json.dumps(doc, sort_keys=True, ensure_ascii=False, indent=2) + "\n")
        return target

    def test_components_pin_art_and_version_even_with_self_consistent_hashes(self):
        for part, bundle, image in (("core", self.core, "memhub/web_assets/icon.ico"),
                                    ("pet", self.pet, "addons/pet/packs/default/generic/avatar.svg")):
            with self.subTest(part=part):
                with self.assertRaisesRegex(ValueError, "素材已变化"):
                    release.verify(self.changed(bundle, part + "-art", image), component=part)
                with self.assertRaisesRegex(ValueError, "版本或摘要"):
                    release.verify(self.changed(bundle, part + "-version", version="v0.0.0"), component=part)
        with self.assertRaisesRegex(ValueError, "分包与全包"):
            release.verify_split(self.full, self.core, self.changed(self.pet, "other", "addons/pet/README.md"))

    def run_entry(self, install, *args, code=0):
        # 解出的程序有自己的 ROOT，子进程的模拟宿主与用户夹具都必须位于该 ROOT。
        host = install / ".test-host-split"
        user = install / ".test-split-cli/repo/user"
        host.mkdir(exist_ok=True)
        user.mkdir(parents=True, exist_ok=True)
        env = dict(host_environment(host), MEMHUB_TEST_ROOT=str(user))
        process = subprocess.run([PYTHON, *FLAGS, "-S", install / "hub.py", "--isolated", "--root", user,
                                  "--json", *args], cwd=user, env=env, capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(process.returncode, code, process.stderr or process.stdout[:300])
        return json.loads(process.stderr if code else process.stdout)

    def test_standalone_core_starts_without_pet(self):
        install = self.folder / "standalone"
        with zipfile.ZipFile(self.core) as core:
            core.extractall(install)
        self.assertFalse((install / "addons").exists())
        report = self.run_entry(install, "preflight")
        self.assertEqual((report["mode"], report["state"]), ("isolated", "empty"))
        self.assertTrue(Path(report["user_root"]).is_relative_to(install))
        self.assertEqual(self.run_entry(install, "pet", "packs", code=2)["error"]["code"], "NOT_FOUND")

    def test_only_full_legacy_package_enables_builtin_assets(self):
        install = self.folder / "with-pet"
        with zipfile.ZipFile(self.full) as full:
            full.extractall(install)
        packs = self.run_entry(install, "pet", "packs")
        self.assertEqual(set(packs), {"generic", "gpt", "gemini", "claude", "deepseek"})
        self.assertTrue(all(pack["source"] == "builtin" for pack in packs.values()))
