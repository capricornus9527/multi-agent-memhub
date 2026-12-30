"""仅用隔离安装树验证组件的真实 ZIP、指针、进程和授权边界。"""
from email.message import Message
from functools import cache
from hashlib import sha256
from io import BytesIO
import json
import subprocess
from pathlib import Path
import unittest
from unittest.mock import patch
import zipfile

from addons.pet import version as pet_version
from memhub import config, pet_install, updates
from tools import release_check as release
from memhub.models import HubError
from tests.common import FLAGS, PYTHON, ROOT, environment, isolated


@cache
def payload_files():
    return {name: (ROOT / name).read_bytes() for name in release.PET_FILES}


def package(path, tag="v1.4.4", *, extra=None, bad=None, missing=(), **metadata):
    files = {name: data for name, data in payload_files().items() if name not in missing}
    module = "addons/pet/version.py"
    if module in files:
        files[module] = files[module].replace(pet_version.VERSION.encode(), tag.encode(), 1)
    files.update(extra or {})
    hashes = {name: sha256(body).hexdigest() for name, body in files.items()}
    doc = json.loads(release._manifest(dict(version=tag, files=hashes), component="pet"))
    doc.update(metadata)
    with zipfile.ZipFile(path, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, b"altered" if name == bad else body,
                             compress_type=zipfile.ZIP_DEFLATED if name.endswith("/bomb") else zipfile.ZIP_STORED)
        archive.writestr("MANIFEST.json", json.dumps(doc))
    return path


class PetLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.user = Path(self.enterContext(isolated()))
        self.paths = config.runtime(self.user)
        self.base = self.paths.install_root
        self.core = self.base / "versions/v1.4.4"
        self.core.mkdir(parents=True)
        for name in ("MemoBridgeWindow.exe", "MANIFEST.json"):
            (self.core / name).touch()
        self.enterContext(patch.object(config, "ROOT", self.core))
        self.slot = self.base / "components/pet"
        self.source = self.user.parent / "pet.zip"

    def test_staging_without_active_and_new_files(self):
        (self.slot / "staging/leftover").mkdir(parents=True)
        self.assertEqual(config.pet_component_status()["state"], "absent")
        with zipfile.ZipFile(package(self.source, extra={"addons/pet/actions/new.py": b"# API 1"})) as archive:
            archive.extractall(self.slot / "versions/v1.4.4")
        (self.slot / "active.json").write_text('{"active":"v1.4.4"}')
        self.assertTrue(config.pet_installed())

    def install(self, tag="v1.4.4", **options):
        return pet_install.manage(self.paths, "install_local", path=str(package(self.source, tag, **options)))

    def test_install_update_uninstall_and_reinstall(self):
        data = self.user / "data/pet"
        saved = ["enabled", "config.json", "custom_packs/mine/pack.json", "custom_bg/desk.webp"]
        for name in saved:
            path = data / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
        first = self.install()
        self.assertTrue(first["enabled"] and first["saved_enabled"])
        self.assertEqual(first["verification"]["package_sha256"], sha256(self.source.read_bytes()).hexdigest())
        self.assertIs(first["verification"]["authenticode_signed"], False)
        self.assertEqual(first["verification"]["source"], "local_zip")
        newer = self.install("v1.4.5", extra={"addons/pet/pose/new.webp": b"new"})
        self.assertEqual(newer["component_version"], "v1.4.5")
        self.assertEqual(json.loads((self.slot / "previous.json").read_bytes())["active"], "v1.4.4")
        self.assertEqual(self.install("v2.0.0")["component_version"], "v2.0.0")
        self.assertEqual({p.name for p in (self.slot / "versions").iterdir()}, {"v1.4.5", "v2.0.0"})
        absent = pet_install.uninstall_pet_component(self.paths)
        self.assertEqual((absent["state"], absent["enabled"], absent["saved_enabled"]), ("absent", False, True))
        self.assertFalse(self.slot.exists())
        self.assertTrue(self.install()["enabled"])
        for name in saved:
            self.assertEqual((data / name).read_bytes(), name.encode())

    def test_local_rejects_nonstable_or_wrong_direction(self):
        for channel in ("preview", None):
            with self.assertRaises(HubError) as error:
                self.install(channel=channel)
            self.assertEqual(error.exception.code, "PET_BROKEN")
        with self.assertRaisesRegex(HubError, "更早") as error:
            self.install(core_min="v1.0.0", core_max="v1.4.3")
        self.assertNotIn("更新核心", error.exception.message)
        with self.assertRaisesRegex(HubError, "先更新核心"):
            self.install(core_min="v1.5.0")
        with self.assertRaisesRegex(HubError, "接口"):
            self.install(api_version=2)

    def test_invalid_packages_and_health_rollback(self):
        with self.assertRaisesRegex(HubError, "验活"):
            self.install(extra={"addons/pet/web_api.py": b"raise RuntimeError()"})
        self.assertEqual(config.pet_component_status()["state"], "absent")
        self.install()
        before = (self.slot / "active.json").read_bytes()
        for options in (dict(component="core"), dict(api_version=2), dict(core_min="v1.9.0"),
                        dict(core_min="v1.1.0", core_max="v1.4.3"), dict(bad="addons/pet/cli.py"),
                        dict(extra={"addons/pet/../outside.py": b""}), dict(extra={"other.py": b""}),
                        dict(extra={"addons/pet/CON.txt": b""}), dict(extra={"addons/pet/CLI.py": b""}),
                        dict(extra={"addons/pet/bomb": bytes(200000)})):
            with self.subTest(keys=list(options)):
                with self.assertRaises(HubError):
                    self.install("v1.4.5", **options)
                self.assertEqual((self.slot / "active.json").read_bytes(), before)
                self.assertFalse((self.slot / "versions/v1.4.5").exists())

        with self.assertRaises(HubError) as failed:
            self.install("v1.4.5", extra={"addons/pet/new.py": b"# new", "addons/pet/cli.py": b"raise RuntimeError()"})
        self.assertEqual(failed.exception.code, "PET_HEALTH")
        self.assertEqual((self.slot / "active.json").read_bytes(), before)
        self.assertEqual(config.pet_component_status()["component_version"], "v1.4.4")
        self.assertFalse((self.slot / "versions/v1.4.5").exists())

    def test_official_release_check_resume_update_and_rejections(self):
        tag = "v1.0.0"
        calls = []
        wrong_url = None
        payload = package(self.source, tag).read_bytes()
        digest = sha256(payload).hexdigest()
        sums = f"{digest}  MemoBridge-pet.zip\n".encode()
        bounds = release.contract()
        build_digest = None
        prefix = lambda: updates._DOWNLOAD + "pet-" + tag + "/"

        manifest_digest = None

        def record():
            with zipfile.ZipFile(BytesIO(payload)) as archive:
                manifest = manifest_digest or sha256(archive.read("MANIFEST.json")).hexdigest()
            return json.dumps(dict(version=tag, pet_component=bounds, product="MemoBridge",
                                   component="pet", channel="stable", release_tag="pet-" + tag,
                                   outputs={"MemoBridge-pet.zip": sha256(payload).hexdigest(), "MANIFEST.json": manifest})).encode()

        class Official:
            def open(self, req, timeout):
                url = req.full_url
                calls.append(url)
                status = 200
                headers = Message()
                if url.startswith(updates._API + "?"):
                    assets = [dict(name=name, browser_download_url=prefix() + name)
                              for name in ("MemoBridge-pet.zip", "SHA256SUMS.txt", "BUILD.json")]
                    if wrong_url:
                        assets[0]["browser_download_url"] = wrong_url
                    body = json.dumps([dict(tag_name="pet-" + tag, assets=assets, draft=False, prerelease=False,
                                            published_at="2026-12-29T00:00:00Z")]).encode()
                elif url == prefix() + "SHA256SUMS.txt":
                    bh = build_digest or sha256(record()).hexdigest()
                    body = sums + f"{bh}  BUILD.json\n".encode()
                elif url == prefix() + "BUILD.json":
                    body = record()
                elif url == prefix() + "MemoBridge-pet.zip":
                    body = payload
                    if req.get_header("Range"):
                        assert req.get_header("Range") == "bytes=50-"
                        status = 206
                        body = payload[50:]
                        headers["Content-Range"] = f"bytes 50-{len(payload)-1}/{len(payload)}"
                else:
                    raise AssertionError(url)
                response = BytesIO(body)
                headers["Content-Length"] = str(len(body))
                response.headers, response.status = headers, status
                return response

        def online(action="install_online", **opts):
            return pet_install.manage(self.paths, action, opener=Official(), **opts)

        self.assertTrue(online("check")["update_available"])
        self.assertFalse(any(url.endswith(".zip") for url in calls))
        self.slot.mkdir(parents=True, exist_ok=True)
        (self.slot / ".download.part").write_bytes(payload[:50])
        (self.slot / ".download.json").write_text(json.dumps(
            dict(url=prefix() + "MemoBridge-pet.zip", sha256=digest, total=len(payload))))
        snapshots = []
        report = online(progress=snapshots.append)
        self.assertTrue(any(s["downloaded_bytes"] == 50 for s in snapshots))
        self.assertEqual(report["verification"], dict(
            integrity_sha256=True, package_sha256=digest, source="official_release", authenticode_signed=False,
            notice="已完成 SHA-256 完整性校验（未进行数字签名）"))
        self.assertTrue(report["changed"])
        self.assertFalse(report["update_available"])
        calls.clear()
        self.assertFalse(online()["changed"])
        self.assertFalse(any(url.endswith(".zip") for url in calls))
        tag = "v1.0.1"
        payload = package(self.source, tag, extra={"addons/pet/new.py": b"# new"}).read_bytes()
        for sums in (b"", b"0" * 64 + b"  MemoBridge-pet.zip\n", sums + sums):
            with self.assertRaises(HubError) as error:
                online()
            self.assertEqual(error.exception.code, "UPDATE_CHECKSUM")
            self.assertEqual(config.pet_component_status()["component_version"], "v1.0.0")
        sums = f"{sha256(payload).hexdigest()}  MemoBridge-pet.zip\n".encode()
        wrong_url = "https://untrusted.invalid/MemoBridge-pet.zip"
        with self.assertRaises(HubError):
            online()
        wrong_url = None
        self.assertEqual(bounds["core_min"], "v1.4.4")
        calls.clear()
        build_digest = "0" * 64
        with self.assertRaisesRegex(HubError, "构建记录"):
            online()
        build_digest = None
        for change, hint in [(dict(core_min="v1.5.0"), "先更新核心"), (dict(api_version=2), "接口")]:
            bounds = dict(release.contract(), **change)
            with self.assertRaisesRegex(HubError, hint):
                online("check")
            with self.assertRaisesRegex(HubError, hint):
                online()
        self.assertFalse(any(url.endswith(".zip") for url in calls))
        bounds = release.contract()
        self.assertTrue(online("check")["update_available"])
        manifest_digest = "0" * 64
        with self.assertRaises(HubError) as error:
            online(version=tag)
        self.assertEqual(error.exception.code, "UPDATE_CHECKSUM")
        self.assertEqual(config.pet_component_status()["component_version"], "v1.0.0")
        manifest_digest = None
        self.assertEqual(online(version=tag)["component_version"], tag)
        self.assertTrue((self.slot / "versions" / tag / "addons/pet/new.py").is_file())

    def test_mutual_exclusion_and_interruption_recovery(self):
        from concurrent.futures import ThreadPoolExecutor
        from memhub.db import file_lock
        self.install()
        with file_lock(self.base / ".pet.lock"), ThreadPoolExecutor(1) as pool:
            with self.assertRaisesRegex(HubError, "变更中"):
                pool.submit(pet_install.uninstall_pet_component, self.paths).result(timeout=5)
        old = json.loads((self.slot / "active.json").read_bytes())
        (self.slot / "pending.json").write_text(json.dumps(dict(old=old, previous=None)))
        (self.slot / "active.json").write_text('{"active":"v1.4.5"}')
        for name in ("staging/interrupted", "versions/v1.4.5", "versions/v1.0.0"):
            path = self.slot / name
            path.mkdir(parents=True)
            (path / "partial").touch()
        self.assertEqual(config.pet_component_status()["component_version"], "v1.4.4")
        pet_install.recover(self.paths)
        self.assertEqual(json.loads((self.slot / "active.json").read_bytes()), old)
        self.assertEqual([f.name for f in (self.slot / "versions").iterdir()], ["v1.4.4"])
        for name in ("pending.json", "staging"):
            self.assertFalse((self.slot / name).exists())

    def test_busy_file_preserves_whole_slot(self):
        self.install()
        script = self.slot / "versions/v1.4.4/addons/pet/cli.py"
        with script.open("rb"), self.assertRaisesRegex(HubError, "占用"):
            pet_install.uninstall_pet_component(self.paths)
        self.assertTrue(config.pet_installed())

    def test_other_process_cannot_change_slot(self):
        from memhub.db import file_lock
        script = """
import sys
from pathlib import Path
from memhub import config, pet_install
from memhub.models import HubError
paths = config.runtime(Path(sys.argv[1]))
config.ROOT = Path(sys.argv[2])
try:
    pet_install.uninstall_pet_component(paths)
except HubError as exc:
    print(exc.code)
"""
        self.install()
        with file_lock(self.base / ".pet.lock"):
            result = subprocess.run([PYTHON, *FLAGS, "-c", script, self.user, self.core], env=environment(self.user),
                                    cwd=ROOT, capture_output=True, timeout=20, check=True)
        self.assertEqual(result.stdout.strip(), b"PET_BUSY")
        self.assertTrue(config.pet_installed())

    def test_stop_failure_and_linked_archive_do_not_damage_installation(self):
        self.install()
        marker = self.user / "data/pet/desktop.pid"
        marker.parent.mkdir(parents=True)
        marker.write_text("{}")
        with self.assertRaisesRegex(HubError, "停止"):
            pet_install.uninstall_pet_component(self.paths)
        with self.assertRaisesRegex(HubError, "停止"):
            self.install("v1.4.5")
        alias = self.source.with_name("alias.zip")
        alias.hardlink_to(self.source)
        with self.assertRaises(HubError):
            pet_install.manage(self.paths, "install_local", path=str(alias))
        self.assertEqual(config.pet_component_status()["component_version"], "v1.4.4")
        self.assertTrue(marker.exists())

    def test_missing_pointer_is_not_permission_to_delete(self):
        target = self.slot / "versions/v1.4.4"
        target.mkdir(parents=True)
        (target / "keep").write_bytes(b"keep")
        pet_install.recover(self.paths)
        self.assertEqual((target / "keep").read_bytes(), b"keep")
        self.assertEqual(config.pet_component_status()["state"], "broken")
        with self.assertRaisesRegex(HubError, "缺少活动指针"):
            self.install("v1.4.5")
        self.assertEqual((target / "keep").read_bytes(), b"keep")
        self.assertEqual(pet_install.uninstall_pet_component(self.paths)["state"], "absent")

    def test_uninstall_ignores_damaged_pointers(self):
        for name in ("active", "previous", "pending"):
            with self.subTest(name=name):
                self.slot.mkdir(parents=True, exist_ok=True)
                marker = self.slot / (name + ".json")
                marker.write_bytes(b"{")
                result = pet_install.uninstall_pet_component(self.paths)
                self.assertEqual(result["state"], "absent")
                self.assertFalse(self.slot.exists())

    def test_inert_cli_cannot_be_activated(self):
        with self.assertRaises(HubError):
            self.install(extra={"addons/pet/cli.py": b""})
        self.assertFalse(config.pet_installed())
        self.install()
        for missing in ["version.py", "web_player.js", "animation_spec.json", "providers/_common.py",
                        "providers/qoder_cn_cli.py"]:
            with self.subTest(missing=missing), self.assertRaisesRegex(HubError, "校验失败"):
                self.install("v1.4.5", missing=["addons/pet/" + missing])
        for name, body in (("cli.py", b"# empty"), ("web_api.py", b"def overview(root): pass"),
                           ("animation_spec.json", b"{}"), ("web_stage.css", b"  ")):
            with self.subTest(name=name), self.assertRaises(HubError):
                self.install("v1.4.5", extra={"addons/pet/" + name: body})
            self.assertEqual(config.pet_component_status()["component_version"], "v1.4.4")

    def test_cached_resources_check_requested_bytes_and_pointer(self):
        self.install()
        script = """
import sys
from pathlib import Path
from memhub import config
from memhub.models import HubError
config.ROOT = Path(sys.argv[1])
folder = config.ensure_pet_importable()
from addons.pet.web_api import resource
read = Path.read_bytes
seen = []
def count(path):
    if path.is_relative_to(folder):
        seen.append(path.name)
    return read(path)
Path.read_bytes = count
for i in range(3):
    config.ensure_pet_importable(resource=True)
    resource(None, 'stage.js')
assert sorted(seen) == sorted(['web_player.js', 'web_stage.js'] * 3), seen
pointer = folder.parents[1] / 'active.json'
before = pointer.read_bytes()
(folder.parents[1] / 'active.json').write_text('{"active":"../bad"}')
try:
    config.ensure_pet_importable(resource=True)
except HubError as exc:
    assert exc.code == 'PET_BROKEN'
else:
    raise AssertionError('tampered pointer accepted')
pointer.write_bytes(before)
config.ensure_pet_importable(resource=True)
player = folder / 'addons/pet/web_player.js'
player.write_bytes(b'altered')
try:
    config.ensure_pet_importable(resource=True)
    resource(None, 'stage.js')
except HubError as exc:
    assert exc.code == 'PET_BROKEN'
else:
    raise AssertionError('tampered resource accepted')
"""
        result = subprocess.run([PYTHON, *FLAGS, "-c", script, self.core], env=environment(self.user),
                                cwd=ROOT, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])

    def test_noop_functions_fail_health(self):
        stubs = b"def overview(root): pass\ndef write(root, body): pass\ndef resource(root, key): pass"
        with self.assertRaisesRegex(HubError, "验活"):
            self.install(extra={"addons/pet/web_api.py": stubs})

    def test_invalid_first_install_journal_cannot_authorize_pruning(self):
        self.install()
        before = (self.slot / "active.json").read_bytes()
        (self.slot / "pending.json").write_text(json.dumps(dict(old=None, previous=None, target="v1.4.4")))
        with self.assertRaises(HubError):
            pet_install.recover(self.paths)
        self.assertEqual((self.slot / "active.json").read_bytes(), before)
        self.assertTrue((self.slot / "versions/v1.4.4/addons/pet/cli.py").is_file())

    def test_unrelated_live_pid_cannot_be_terminated_on_corrupt_uninstall(self):
        import _winapi
        from memhub.pet_process import _identity
        self.slot.mkdir(parents=True)
        (self.slot / "active.json").write_bytes(b"broken")
        path = self.user / "data/pet/daemon.pid"
        path.parent.mkdir(parents=True)
        with subprocess.Popen([PYTHON, *FLAGS, "-c", "import sys;sys.stdin.readline()"],
                              cwd=self.user, env=environment(self.user), stdin=subprocess.PIPE) as proc:
            try:
                handle = _winapi.OpenProcess(0x1000 | _winapi.SYNCHRONIZE, False, proc.pid)
                try:
                    _, birth, _ = _identity(handle)
                finally:
                    _winapi.CloseHandle(handle)
                path.write_text(json.dumps(dict(pid=proc.pid, birth=birth, token="a"*32, phase="running")))
                with self.assertRaisesRegex(HubError, "身份"):
                    pet_install.uninstall_pet_component(self.paths)
                self.assertIsNone(proc.poll())
                self.assertTrue(self.slot.exists())
            finally:
                proc.communicate(b"\n", timeout=10)
