"""只用合成安装树演练发行边界。"""
import ast
from hashlib import sha256
from importlib.machinery import SourceFileLoader
from importlib.util import resolve_name
import json
from pathlib import Path
import py_compile
import unittest
import zipfile

from memhub.db import SCHEMA_VERSION
from tests.common import isolated
from tools import audit_desktop, build_desktop, release_check


class ReleaseTests(unittest.TestCase):
    def test_roundtable_avatar_references_match_http_disk_and_release(self):
        from memhub.roundtable.web_api import STATIC_TYPES

        prefix = "memhub/web_assets/"
        assets = release_check.ROOT / prefix
        catalog = json.loads((assets / "rt_avatars.json").read_bytes())
        keys = {catalog["host"]["default_avatar"], *(item["id"] for item in catalog["host"]["avatars"])}
        for seat in catalog["seats"]:
            keys.add(seat["avatar_key"])
            keys.update(skin["id"] for skin in seat["skins"])
        referenced = {f'rt_avatars/{style["id"]}_{key}.webp' for style in catalog["styles"] for key in keys}
        served = {name for name, mime in STATIC_TYPES.items() if mime == "image/webp"}
        on_disk = {path.relative_to(assets).as_posix() for path in (assets / "rt_avatars").glob("*.webp")}
        packed = {name.removeprefix(prefix) for name in release_check.FILES
                  if name.startswith(prefix + "rt_avatars/") and name.endswith(".webp")}
        self.assertEqual(len(referenced), 38)
        self.assertEqual(referenced, served)
        self.assertEqual(referenced, on_disk)
        self.assertEqual(referenced, packed)

    def test_signing_stages_and_final_checksums(self):
        import subprocess
        import tempfile
        from tests.common import FLAGS, PYTHON

        root = release_check.ROOT
        with tempfile.TemporaryDirectory(dir=root, prefix=".test-signing-") as temp:
            folder = Path(temp)
            cmd = [PYTHON, *FLAGS, "tools/build_desktop.py"]
            result = subprocess.run([*cmd, "--prebuilt-binaries-dir", folder,
                                     "--output-dir", temp + "-out"], cwd=root, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("缺少预编译入口", result.stderr.decode("utf-8"))
            self.assertFalse(Path(temp + "-out").exists())

            setup = folder / "MemoBridge-Setup.exe"
            portable = folder / "MemoBridge-portable.zip"
            manifest = folder / "MANIFEST.json"
            proof = folder / "BUILD.json"
            outputs = {}
            for path in (setup, portable, manifest):
                path.write_bytes(path.name.encode())
                outputs[path.name] = sha256(path.read_bytes()).hexdigest()
            proof.write_text(json.dumps(dict(outputs=outputs)), encoding="utf-8")
            setup.write_bytes(b"replacement")
            subprocess.run([*cmd, "--write-checksums", folder], cwd=root, check=True)
            self.assertEqual(json.loads(proof.read_bytes())["outputs"][setup.name],
                             sha256(setup.read_bytes()).hexdigest())
            sums = folder / "SHA256SUMS.txt"
            expected = "".join(f"{sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
                               for p in (setup, portable, manifest, proof))
            self.assertEqual(sums.read_bytes(), expected.encode("ascii"))
            portable.write_bytes(b"different build")
            with self.assertRaisesRegex(ValueError, "MemoBridge-portable.zip"):
                build_desktop.write_checksums(folder)

    def test_only_fixed_dist_pet_is_readable_for_audit(self):
        from unittest.mock import patch
        root = Path(self.enterContext(isolated()))
        target = root / "dist" / "MemoBridge-pet.zip"
        target.parent.mkdir()
        release_check.build(target, component="pet")
        with patch.object(release_check, "ROOT", root):
            self.assertEqual(release_check.verify(target, component="pet")["component"], "pet")
            with self.assertRaisesRegex(ValueError, "非隔离目录"):
                release_check.build(target, component="pet")
            with self.assertRaisesRegex(ValueError, "非隔离目录"):
                release_check.verify(target.with_name("other.zip"), component="pet")
            target.with_name("alias.zip").hardlink_to(target)
            with self.assertRaisesRegex(ValueError, "路径重定向"):
                release_check.verify(target, component="pet")

    def test_refuse_old_pet_in_core_output(self):
        import subprocess
        import tempfile
        from tests.common import FLAGS, PYTHON

        with tempfile.TemporaryDirectory(dir=release_check.ROOT, prefix=".test-mixed-") as temp:
            old = Path(temp) / "MemoBridge-pet.zip"
            old.write_bytes(b"historical")
            for option in ("--output-dir", "--write-checksums"):
                result = subprocess.run([PYTHON, *FLAGS, "tools/build_desktop.py", option, temp],
                                        capture_output=True, encoding="utf8", cwd=release_check.ROOT)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("MemoBridge-pet.zip", result.stderr)
                self.assertEqual(list(old.parent.iterdir()), [old])
                self.assertEqual(old.read_bytes(), b"historical")

    def test_desktop_output_boundary_and_named_resource(self):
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
        folder = Path(self.enterContext(isolated()))
        for name in ("DLLs/unlisted.dll", "Lib/json/notes.py", "tcl/tk8.6/notes.txt"):
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"extra")
        with patch.object(sys, "base_prefix", str(folder)), patch.object(build_desktop, "PACKAGES", []), \
                patch.object(build_desktop, "read_file", return_value=b"fixture"):
            with self.assertRaises(ValueError):
                list(build_desktop.runtime_files())

    def test_precompiled_cache_matches_readonly_cpython_format(self):
        root = Path(self.enterContext(isolated()))
        data = b"class Example:\n    label = 'ready'\n"
        for name in ("memhub/example.py", "runtime/Lib/example.py"):
            source = root / name
            source.parent.mkdir(parents=True)
            source.write_bytes(data)
            expected = Path(py_compile.compile(str(source), dfile=name, doraise=True,
                            invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH))
            cache, generated = build_desktop.bytecode(name, data)
            self.assertEqual(cache, expected.relative_to(root).as_posix())
            self.assertEqual(generated, expected.read_bytes())
            self.assertNotIn(str(root).encode(), generated)
            # 解压会改变时间戳。在 -B 下刻意破坏合成源码，仅命中预编译缓存才能运行。
            expected.write_bytes(generated)
            source.write_bytes(b"invalid syntax!")
            loader = SourceFileLoader("example", str(source))
            namespace = {}
            exec(loader.get_code("example"), namespace)
            self.assertEqual(namespace["Example"].label, "ready")

    def test_release_delivers_brand_license_and_complete_icon(self):
        import struct
        folder = Path(self.enterContext(isolated()))
        output = folder / "core.zip"
        report = release_check.build(output)
        self.assertEqual(report["broken_link_files"], [])
        with zipfile.ZipFile(output) as archive:
            from memhub.version import CHANNEL, VERSION
            manifest = json.loads(archive.read("MANIFEST.json"))
            self.assertEqual((manifest["version"], manifest["channel"]), (VERSION, CHANNEL))
            self.assertIn(f"## {VERSION} ·", archive.read("HISTORY.md").decode())
            self.assertIn("## v1.4.4 ·", archive.read("HISTORY.md").decode())
            self.assertIn(f"## {VERSION.upper()} 更新亮点", archive.read("docs/V1-NOTES.md").decode())
            self.assertEqual((manifest["data_schema_min"], manifest["data_schema_max"]),
                             (SCHEMA_VERSION, SCHEMA_VERSION))
            self.assertEqual((manifest["schema_version"], manifest["archive_schema_version"]), (SCHEMA_VERSION, 1))
            self.assertIs(manifest["requires_exclusive_upgrade"], True)
            self.assertNotIn("tools/bench_mcp_startup.py", manifest["files"])
            self.assertNotIn("tests/test_mcp_startup.py", manifest["files"])
            self.assertIn("memhub/evidence.py", manifest["files"])
            self.assertIn("memhub/eligibility.py", manifest["files"])
            self.assertIn("memhub/changes.py", manifest["files"])
            self.assertFalse(any(name.endswith(".pyc") for name in manifest["files"]))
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
        self.assertEqual(report["findings"], {})
        self.assertTrue({"desktop/Window.cs", "tools/render_icon.ps1", "tools/build_desktop.py",
                         "desktop/Shim.cs", "desktop/McpShim.cs", "desktop/Layout.cs",
                         "desktop/Updater.cs", "tests/test_desktop_updater.py"} <= names)
        self.assertIn("tests/test_v13_writeback.py", report["source_only"])
        self.assertIn("tests/test_v13_writeback.py", names)
        self.assertTrue({"memhub/changes.py", "memhub/eligibility.py"} <= names)
        self.assertIn("tests/test_v145_batch2_provenance.py", report["source_only"])
        self.assertTrue({"tests/test_v145_batch8_rc.py", "tools/bench_v145_rc.py",
                         "tests/worktree/sitecustomize.py", "tests/test_v145_rc_review.py"} <= set(report["source_only"]))
        self.assertFalse(release_check.FILES.intersection(report["source_only"]))
        self.assertFalse(any(name.startswith(("data/", "views/", "integrations/", ".build/", "dist/"))
                             or name.endswith((".sqlite3", ".log", ".lnk")) for name in names))
        self.assertEqual(report["files"]["LICENSE"],
                         sha256((release_check.ROOT / "LICENSE").read_bytes()).hexdigest())

    def test_source_inventory_covers_local_imports(self):
        from tools.source_inventory import SOURCE_ONLY
        names = release_check.FILES | SOURCE_ONLY
        root = release_check.ROOT
        imports = set()

        for name in sorted(names):
            if not name.endswith(".py"):
                continue
            package = ".".join(Path(name).parent.parts)
            for node in ast.walk(ast.parse((root / name).read_bytes(), filename=name)):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = resolve_name("." * node.level + (node.module or ""), package)
                    modules = [base, *(base + "." + alias.name for alias in node.names if alias.name != "*")]
                else:
                    continue
                for module in modules:
                    parts = module.split(".")
                    for end in range(1, len(parts) + 1):
                        imports.add("/".join(parts[:end]))
        # 包和子模块都要移交。from 包 import 属性 时只检查存在的 Python 文件。
        missing = {candidate for path in imports for candidate in (path + ".py", path + "/__init__.py")
                   if candidate not in names and (root / candidate).is_file()}
        self.assertEqual(missing, set())

    def test_only_listed_files_and_no_local_marker(self):
        root = Path(self.enterContext(isolated()))
        source, output = root / "程序", root / "预演.zip"
        for name in release_check.FILES:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.suffix in (".ico", ".webp", ".svg") or name in ("memhub/db.py", "memhub/archive_schema.sql"):
                path.write_bytes(release_check._local(name, workspace=True).read_bytes())
            else:
                path.write_bytes(b"{}" if path.suffix == ".json" else b"public")
        for name in ("data/hub.sqlite3", "views/old.md", "integrations/generated/mcp.json",
                     "memhub/notes.py", "studio/private.webp", "addons/pet/packs/default/personal/pack.json", "tests/cache.py"):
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

    def test_rehearsal_rejects_schema_drift_before_packaging(self):
        from unittest.mock import patch
        for change in (dict(schema_version=5, data_schema_min=5, data_schema_max=5,
                            requires_exclusive_upgrade=False),
                       dict(schema_version=SCHEMA_VERSION + 1), dict(archive_schema_version=True),
                       dict(data_schema_max=SCHEMA_VERSION + 1), dict(requires_exclusive_upgrade=False)):
            with self.subTest(change=change), patch.dict(release_check.COMPATIBILITY, change):
                with self.assertRaisesRegex(ValueError, "Schema"):
                    release_check._manifest(dict(version=release_check.VERSION, files={}))
