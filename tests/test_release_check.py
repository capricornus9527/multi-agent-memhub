"""只用合成安装树演练发行边界。"""
from hashlib import sha256
import json
from pathlib import Path
import unittest
import zipfile

from tests.common import isolated
from tools import release_check


class ReleaseTests(unittest.TestCase):
    def test_desktop_output_boundary_and_named_resource(self):
        import sys
        from unittest.mock import patch
        with patch.dict(sys.modules, release_check=release_check):
            from tools import build_desktop
            with patch.dict(sys.modules, build_desktop=build_desktop):
                from tools import audit_desktop
        root = Path(self.enterContext(isolated()))
        for value in (release_check.ROOT / "dist", root / ".test-nested", release_check.ROOT.parent / ".test-other"):
            with self.assertRaises(ValueError):
                build_desktop.rehearsal_folder(value)
        fake = root / "sample.exe"
        fake.write_bytes(b"not a managed assembly" + b"PK" * 64)
        with self.assertRaises(ValueError):
            audit_desktop.resource_hash(fake)

    def test_runtime_rejects_unreviewed_local_files(self):
        import sys
        from unittest.mock import patch
        with patch.dict(sys.modules, release_check=release_check):
            from tools import build_desktop
        folder = Path(self.enterContext(isolated()))
        for name in ("DLLs/unlisted.dll", "Lib/json/notes.py", "tcl/tk8.6/notes.txt"):
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"extra")
        with patch.object(sys, "base_prefix", str(folder)), patch.object(build_desktop, "PACKAGES", []), \
                patch.object(build_desktop, "read_file", return_value=b"fixture"):
            with self.assertRaises(ValueError):
                list(build_desktop.runtime_files())

    def test_release_delivers_brand_license_and_complete_icon(self):
        import struct
        folder = Path(self.enterContext(isolated()))
        output = folder / "core.zip"
        report = release_check.build(output)
        self.assertEqual(report["broken_link_files"], [])
        with zipfile.ZipFile(output) as archive:
            manifest = json.loads(archive.read("MANIFEST.json"))
            self.assertEqual((manifest["version"], manifest["channel"]), ("v1.0.0", "stable"))
            self.assertIn("MIT License", archive.read("LICENSE").decode())
            self.assertIn("<title>忆桥 MemoBridge", archive.read("memhub/web_assets/index.html").decode())
            self.assertIn("capricornus_memobridge", archive.read("memhub/platforms.py").decode())
            icon = archive.read("memhub/web_assets/icon.ico")
            count = struct.unpack_from("<H", icon, 4)[0]
            sizes = set()
            for index in range(count):
                width, height, _, _, depth, size, offset = struct.unpack_from("<BBHHHII", icon, 6 + 16*index)
                layer = icon[offset:offset + size]
                self.assertEqual(len(layer), size)
                self.assertEqual(layer[:8], b"\x89PNG\r\n\x1a\n")
                self.assertEqual(struct.unpack_from(">II", layer, 16), (width or 256, height or 256))
                self.assertEqual(depth, 32)
                sizes.add(width or 256)
            self.assertTrue({16, 24, 32, 48, 64, 128, 256} <= sizes)

    def test_office_assets_in_clean_package(self):
        folder = Path(self.enterContext(isolated()))
        output = folder / "office.zip"
        release_check.build(output)
        with zipfile.ZipFile(output) as z:
            packed = set(z.namelist())
            for key in ("claude", "deepseek", "gemini", "gpt"):
                prefix = f"addons/pet/packs/default/{key}/"
                self.assertIn(prefix + "pack.json", packed)
                manifest = json.loads(z.read(prefix + "pack.json"))
                self.assertEqual(manifest["id"], key)
                self.assertTrue(all(prefix + n in packed for n in manifest["poses"].values()))
                self.assertIn(prefix + "character.json", packed)
                self.assertIn(prefix + "desk.webp", packed)
            for part in ("day", "night", "desk", "desk_claude"):
                self.assertIn("addons/pet/assets/studio/studio_" + part + ".webp", packed)

    def test_source_inventory_is_separate_from_runtime(self):
        from tools.source_inventory import inventory
        report = inventory()
        names = set(report["files"])
        self.assertFalse(report["public_ready"])
        self.assertTrue({"desktop/Window.cs", "tools/render_icon.ps1", "tools/build_desktop.py"} <= names)
        self.assertFalse(release_check.FILES.intersection(report["source_only"]))
        self.assertFalse(any(name.startswith(("data/", "views/", "integrations/", ".build/", "dist/"))
                             or name.endswith((".sqlite3", ".log", ".lnk")) for name in names))
        self.assertEqual(report["files"]["LICENSE"],
                         sha256((release_check.ROOT / "LICENSE").read_bytes()).hexdigest())

    def test_only_listed_files_and_no_local_marker(self):
        root = Path(self.enterContext(isolated()))
        source, output = root / "程序", root / "预演.zip"
        for name in release_check.FILES:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.suffix in (".ico", ".webp", ".svg"):
                path.write_bytes(release_check._local(name, workspace=True).read_bytes())
            else:
                path.write_bytes(b"{}" if path.suffix == ".json" else b"public")
        for name in ("data/hub.sqlite3", "views/old.md", "integrations/generated/mcp.json",
                     "memhub/notes.py", "addons/pet/packs/default/personal/pack.json", "tests/cache.py"):
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(release_check.CANARY)
        report = release_check.build(output, source=source)
        with zipfile.ZipFile(output) as archive:
            manifest = json.loads(archive.read("MANIFEST.json"))
            self.assertEqual(report["manifest_sha256"], sha256(archive.read("MANIFEST.json")).hexdigest())
            self.assertEqual(set(manifest["files"]), release_check.FILES)
            for name, expected in manifest["files"].items():
                body = archive.read(name)
                self.assertNotIn(release_check.CANARY, body)
                self.assertEqual(expected, sha256(body).hexdigest())
        with zipfile.ZipFile(source / "README.md", "w") as embedded:
            embedded.writestr("data/local_state.json", release_check.CANARY)
        with self.assertRaises(ValueError):
            release_check.build(root / "污染.zip", source=source)
        self.assertFalse((root / "污染.zip").exists())
        with zipfile.ZipFile(output, "a") as archive:
            archive.writestr("views/injected.md", "oops")
        with self.assertRaises(ValueError):
            release_check.verify(output)
