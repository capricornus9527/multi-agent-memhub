"""仅使用隔离程序目录、合成仓库和内存 HTTP 响应。"""
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
import json
import subprocess
from unittest.mock import patch

from memhub.coordination import schema_declaration
from memhub.db import SCHEMA_VERSION
from tests.common import environment
from tests.test_web_and_platforms import WebCase


class UpdateTests(WebCase):
    def setUp(self):
        super().setUp()
        self.paths = self.hub.runtime
        self.install = self.paths.install_root
        self.install.mkdir()
        self.at = datetime(2026, 12, 16, tzinfo=UTC)
        self.calls = []

    def test_semantic_manifest_is_offline_and_never_activates_by_itself(self):
        from memhub.installation import semantic_status
        from memhub.updates import CURRENT, semantic_manifest

        folder = self.root / "components/semantic"
        with (patch("socket.socket.connect") as connect, patch("socket.getaddrinfo") as resolve,
              patch("urllib.request.urlopen") as download, patch("subprocess.Popen") as launch):
            self.assertEqual(semantic_status(self.paths), dict(route="A", available=False, reason="not_installed"))
            self.assertFalse(folder.exists())
            version = "v1.0.0"
            doc = dict(component_version=version, backend="onnx_int8", model_id="fixture/small",
                       model_revision="a"*40, model_sha256="1"*64, tokenizer_sha256="2"*64,
                       runtime_sha256="3"*64, dimension=512, pooling="cls", normalization="l2",
                       distance_metric="cosine", projection_version="1", minimum_core_version=CURRENT,
                       license_manifest="LICENSES.json")
            target = folder / "versions" / version
            target.mkdir(parents=True)
            active = folder / "active.json"
            active.write_text(json.dumps(dict(component_version=version)), "utf8")
            manifest = target / "MANIFEST.json"
            manifest.write_text(json.dumps(doc), "utf8")
            self.assertEqual(semantic_status(self.paths)["reason"], "metadata_only")
            for bad in (dict(dimension=True), dict(model_revision="main"), dict(license_manifest="../x"),
                        dict(model_id="../small"), dict(model_id="fixture/.."), dict(model_id="./small"),
                        dict(model_id="CON"), dict(model_id="test/lpt1.model"), dict(backend="AUX"),
                        dict(license_manifest="NUL.json"), dict(license_manifest="com2.json"),
                        dict(model_revision="dev"), dict(model_revision="0123456"), dict(model_revision="v1.0"),
                        dict(minimum_core_version="v999.0.0"), dict(model_sha256="0"), dict(url="unknown")):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    semantic_manifest(doc | bad)
            manifest.write_text("{}", "utf8")
            self.assertEqual(semantic_status(self.paths)["reason"], "invalid_manifest")
            active.write_text('{"component_version":"../other"}', "utf8")
            self.assertEqual(semantic_status(self.paths)["reason"], "invalid_manifest")
            for reason in ("model_checksum", "index_missing", "timeout", "worker_crashed",
                           "dimension_mismatch", "source_changed", "authorization_changed"):
                self.assertEqual(semantic_status(self.paths, fault=reason),
                                 dict(route="A", available=False, reason=reason))
            for network in (connect, resolve, download, launch):
                network.assert_not_called()

    def http(self, req, *, timeout):
        self.calls.append(req.full_url)
        self.assertEqual(req.get_method(), "GET")
        self.assertIsNone(req.data)
        self.assertFalse(req.has_header("Authorization"))
        self.assertIn("https://api.github.com/repos/capricornus9527/multi-agent-memhub/releases?", req.full_url)
        release = dict(tag_name="v1.10.0", assets=[dict(name="MemoBridge-portable.zip")], draft=False, prerelease=False, published_at="2026-12-15T03:00:00Z",
                       body="跨版改进\n适用源版本：v1.0.0\n兼容风险：需核对本机改动")
        if hasattr(self, "manifest_digest"):
            release["assets"].append(dict(name="MANIFEST.json", digest="sha256:" + self.manifest_digest))
        rows = [dict(release, tag_name="v1.9.9"), dict(release, tag_name="v2.0.0", prerelease=True),
                dict(release, tag_name="v8.0.0", draft=True), dict(release, tag_name="v4.0.1-beta"),
                dict(release, tag_name="v7.0.0", published_at=None), release]
        response = BytesIO(json.dumps(rows).encode())
        response.status = 200
        return response

    def test_full_release_list_is_not_a_network_error(self):
        from memhub.updates import run

        def full(req, *, timeout):
            response = BytesIO(json.dumps([{"tag_name": "other"}] * 100).encode())
            response.status = 200
            response.headers = {"Link": link}
            return response

        link = '<https://api.github.com/>; rel="prev", <https://api.github.com/>; rel="next"'
        report = run(self.paths, "check", opener=full)
        self.assertEqual(report["status"], "unknown")
        error = report["check_error"]
        self.assertEqual(error["code"], "UPDATE_PAGE_LIMIT")
        self.assertIn("1000", error["message"])
        self.start()
        self.assertEqual(self.api("/api/updates")["check_error"], error)
        self.assertIsNone(run(self.paths, "check")["check_error"])
        link = '<https://api.github.com/>; rel="prev"'
        complete = run(self.paths, "check", opener=full)
        self.assertEqual(complete["status"], "current")
        self.assertIsNone(self.api("/api/updates")["check_error"])

    def test_only_public_stable_versions_are_announced_and_offline_is_unknown(self):
        from memhub.updates import run

        self.assertIsNone(run(self.paths)["published"])
        self.assertTrue(run(self.paths, at=self.at)["enabled"])
        self.assertEqual(self.calls, [])
        run(self.paths, "enable", confirm=True)
        report = run(self.paths, "auto", at=self.at, opener=self.http)
        self.assertTrue(report["notify"])
        self.assertFalse(report["published"])
        self.assertEqual(report["release"]["version"], "v1.10.0")
        self.assertEqual(report["release"]["body"], "跨版改进\n适用源版本：v1.0.0\n兼容风险：需核对本机改动")
        self.assertIn("v1.0.0", report["release"]["source_versions"])
        self.assertTrue(run(self.paths, "auto", at=self.at, opener=self.http)["notify"])
        run(self.paths, "shown", version="v1.10.0", at=self.at)
        self.assertFalse(run(self.paths, at=self.at)["notify"])
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(run(self.paths, "check", at=self.at, opener=self.http)["notify"])
        run(self.paths, "defer", version="v1.10.0", confirm=True, at=self.at)
        self.assertFalse(run(self.paths, "check", at=self.at, opener=self.http)["notify"])
        due = self.at + timedelta(days=8)
        self.assertTrue(run(self.paths, "auto", at=due, opener=self.http)["notify"])
        # 隔离模式下无注入传输等同于离线，绝不回退到真实网络。
        offline = run(self.paths, "check", at=due)
        self.assertEqual(offline["status"], "unknown")
        self.assertIsNone(offline["published"])
        self.assertIsNotNone(offline["last_success"])
        self.assertEqual(offline["release"]["version"], "v1.10.0")

    def test_current_notes_and_welcome_select_the_installed_version(self):
        from unittest.mock import patch
        from memhub.updates import run
        docs = self.install / "docs"
        docs.mkdir()
        notes = docs / "V1-NOTES.md"
        notes.write_text("# 发布说明\n\n## V1.2.3 更新亮点\n\n- **断点续传**\n\n## V1.2.1\n旧版\n", "utf-8")
        with patch("memhub.updates.CURRENT", "v1.2.2"):
            run(self.paths, "check", opener=self.http, at=self.at)
        with patch("memhub.updates.CURRENT", "v1.2.3"):
            report = run(self.paths, at=self.at)
            self.assertEqual(report["welcome"], "v1.2.3")
            self.assertEqual(report["current_notes"], "## V1.2.3 更新亮点\n\n- **断点续传**")
            self.assertEqual(report["welcome_notes"], report["current_notes"])
            self.assertEqual(run(self.paths, "welcome_seen")["welcome_notes"], report["current_notes"])
            self.assertEqual(run(self.paths, at=self.at)["welcome_notes"], "")

            notes.unlink()
            body = "# 正式版说明\n\n- 一\n- 二\n"
            def opener(req, *, timeout):
                response = BytesIO(json.dumps([dict(tag_name="v1.2.3", draft=False, prerelease=False,
                                      assets=[dict(name="MemoBridge-portable.zip")], published_at="2026-12-23T00:00:00Z", body=body)]).encode())
                response.status = 200
                return response
            self.assertEqual(run(self.paths, "check", at=self.at, opener=opener)["current_notes"], body)
            self.assertEqual(run(self.paths, at=self.at)["current_notes"], body)

    def test_144_to_current_welcome_uses_only_current_notes(self):
        from memhub.version import VERSION
        from memhub.updates import run
        from tests.common import ROOT
        notes = self.install / "docs/V1-NOTES.md"
        notes.parent.mkdir()
        notes.write_bytes((ROOT / "docs/V1-NOTES.md").read_bytes())
        with patch("memhub.updates.CURRENT", "v1.4.4"):
            old = run(self.paths, "check", opener=self.http, at=self.at)
            self.assertIn("官方可选组件", old["current_notes"])
        current = run(self.paths, at=self.at)
        self.assertEqual(current["welcome"], VERSION)
        self.assertIn(f"## {VERSION.upper()} 更新亮点", current["welcome_notes"])
        self.assertNotIn("官方可选组件", current["welcome_notes"])

    def test_skip_suppresses_one_version_without_blocking_manual_upgrade(self):
        from memhub.updates import run

        self.start()
        path = "/api/updates"
        run(self.paths, "check", at=self.at, opener=self.http)
        version = self.api(path)["release"]["version"]
        for body in (dict(action="skip", version=version), dict(action="skip", version="v1.9.9", confirm=True)):
            self.assertEqual(self.api(path, body, status=400)["code"], "INVALID_ARGUMENT")

        self.api(path, dict(action="defer", version=version, confirm=True))
        skipped = self.api(path, dict(action="skip", version=version, confirm=True))
        self.assertTrue(skipped["skipped"])
        self.assertIsNone(skipped["deferred_until"])
        later = self.at + timedelta(days=14)
        saved = run(self.paths, "check", at=later, opener=self.http)
        self.assertFalse(saved["notify"])
        self.assertEqual((saved["status"], saved["release"]["version"]), ("available", version))

        def next_release(req, *, timeout):
            rows = json.loads(self.http(req, timeout=timeout).read())
            rows[-1]["tag_name"] = "v1.11.0"
            response = BytesIO(json.dumps(rows).encode())
            response.status = 200
            return response

        report = run(self.paths, "check", at=later, opener=next_release)
        self.assertTrue(report["notify"])
        self.assertFalse(report["skipped"])
        self.assertEqual(report["release"]["version"], "v1.11.0")

    def test_daily_default_backoff_and_explicit_opt_out(self):
        from memhub.updates import run
        def check(hours, opener=None):
            return run(self.paths, "auto", at=self.at + timedelta(hours=hours), opener=opener or self.http)
        self.assertTrue(check(0)["enabled"])
        check(23.99)
        self.assertEqual(len(self.calls), 1)
        def offline(*args, **kwargs):
            self.calls.append("offline")
            raise OSError
        self.assertEqual(check(24, offline)["status"], "unknown")
        check(24.5)
        self.assertEqual(self.calls[-1], "offline")
        check(25, offline)
        check(26)
        self.assertEqual(self.calls.count("offline"), 2)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(check(27)["status"], "available")
        run(self.paths, "disable")
        self.assertFalse(check(200)["enabled"])
        self.assertEqual(len(self.calls), 4)

    def test_consent_upgrade_concurrent_connections_and_restart(self):
        from concurrent.futures import ThreadPoolExecutor
        from memhub.updates import run
        folder = self.root / "updates"
        folder.mkdir()
        (folder / "state.json").write_text('{"enabled": true}', encoding="utf8")
        self.assertFalse(run(self.paths, "auto", at=self.at, opener=self.http)["enabled"])
        run(self.paths, "mcp_enable", confirm=True)
        self.assertFalse(run(self.paths, "auto", at=self.at, opener=self.http)["enabled"])
        self.assertFalse(self.calls)
        run(self.paths, "enable", confirm=True)
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda a: run(self.paths, a, at=self.at, opener=self.http),
                                    ["auto", "mcp_auto"] * 2))
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(all(x["notify"] for x in results))
        run(self.paths, "disable")
        run(self.paths, "mcp_disable")
        self.assertTrue(run(self.paths, "auto", at=self.at + timedelta(days=8), opener=self.http)["notify"])
        self.assertEqual(len(self.calls), 1)

    def test_weekly_check_shared_by_desktop_and_mcp_processes(self):
        from concurrent.futures import ThreadPoolExecutor
        from tests.common import PYTHON, FLAGS, ROOT
        from memhub.updates import run
        run(self.paths, "enable", confirm=True)
        run(self.paths, "mcp_enable", confirm=True)
        script = """
import io, sys
from pathlib import Path
from memhub.updates import run
def opener(req, timeout):
    with (Path(sys.argv[1]) / "calls").open("ab") as f:
        f.write(b"x")
    response = io.BytesIO(b"[]")
    response.status = 200
    return response
print(run(sys.argv[1], sys.argv[2], opener=opener)["status"])
"""
        def check(action):
            return subprocess.run([PYTHON, *FLAGS, "-c", script, str(self.root), action],
                                  cwd=ROOT, env=environment(self.root), capture_output=True, timeout=30, check=True)
        with ThreadPoolExecutor(3) as pool:
            results = list(pool.map(check, ["auto", "mcp_auto", "auto"]))
        self.assertEqual((self.root / "calls").read_bytes(), b"x")
        self.assertTrue(all(r.stdout.strip() == b"current" for r in results))

    def test_wave_a_interrupted_and_failed_check(self):
        from memhub.updates import run
        run(self.paths, "enable", confirm=True)
        first = run(self.paths, "auto", at=self.at, opener=self.http)
        due = self.at + timedelta(days=7)
        def aborted(*args, **kwargs):
            raise SystemExit
        with self.assertRaises(SystemExit):
            run(self.paths, "auto", at=due, opener=aborted)
        self.assertEqual(run(self.paths, at=due)["status"], "unknown")
        retry = run(self.paths, "auto", at=due, opener=self.http)
        self.assertEqual(len(self.calls), 2)
        offline = run(self.paths, "check", at=due)
        self.assertTrue(offline["notify"])
        self.assertEqual(offline["release"], first["release"])
        self.assertEqual(offline["status"], "unknown")

    def test_wave_a_modal_hides_notice(self):
        from tests.test_wave6_cockpit import cockpit_script
        result = cockpit_script("""
            const result = {calls:[]}, frames = [];
            function requestAnimationFrame(fn) {frames.push(fn);}
            document.visibilityState = 'visible';
            confirmAction('核对', '暂时遮挡', async () => {});
            document.elementFromPoint = () => $('modal').open ? $('modal') : n;
            const n = $('stableNotice');
            n.getClientRects = () => [1];
            n.getBoundingClientRect = () => ({top:10,bottom:55,left:20,right:120});
            window.innerHeight = 600;
            api = async (path, body) => {result.calls.push(body);};
            renderUpdates({notify:true, release:{version:'v1.2.3'}});
            while (frames.length) frames.shift()();
            result.covered = result.calls.length;
            $('modalCancel').onclick();
            if ($('modal').onclose) $('modal').onclose();
            while (frames.length) frames.shift()();
        """)
        self.assertEqual(result["covered"], 0)
        self.assertEqual(result["calls"], [dict(action="shown", version="v1.2.3")])

    def test_wave_a_reject_preview_as_stable(self):
        from memhub.updates import run
        new = self.paths.sandbox / "preview"
        new.mkdir()
        from memhub.version import CHANNEL
        for folder, tag in ((self.install, "v1.0.0"), (new, "v1.10.0")):
            (folder / "hub.py").write_bytes(b"x")
            manifest = dict(version=tag, channel=CHANNEL if folder == self.install else "preview", files={"hub.py":sha256(b"x").hexdigest()})
            (folder / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.manifest_digest = sha256((new / "MANIFEST.json").read_bytes()).hexdigest()
        run(self.paths, "check", at=self.at, opener=self.http)
        self.assertEqual(run(self.paths, "preflight", version="v1.10.0", target=new)["status"], "blocked")

    def test_boundary_disable_during_network_and_late_result(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from memhub.updates import run
        started, finish = Event(), Event()
        def slow(req, timeout):
            started.set()
            finish.wait(6)
            return self.http(req, timeout=timeout)
        run(self.paths, "enable", confirm=True)
        with ThreadPoolExecutor(2) as pool:
            check = pool.submit(run, self.paths, "auto", opener=slow)
            self.assertTrue(started.wait(3))
            try:
                stopped = pool.submit(run, self.paths, "disable")
                self.assertFalse(stopped.result(timeout=2)["enabled"])
            finally:
                finish.set()
            self.assertFalse(check.result()["notify"])
        self.assertIsNone(run(self.paths)["release"])

    def test_boundary_channel_change_invalidates_cached_status(self):
        from unittest.mock import patch
        from memhub.updates import run
        with patch("memhub.updates.CHANNEL", "preview"):
            run(self.paths, "check", opener=self.http)
        with patch("memhub.updates.CHANNEL", "stable"):
            status = run(self.paths)
            self.assertEqual(status["status"], "unknown")
            self.assertIsNone(status["release"])

    def test_equal_stable_is_only_new_for_preview(self):
        from unittest.mock import patch
        from memhub.updates import run
        from memhub.version import VERSION
        def same(req, timeout):
            response = BytesIO(json.dumps([{"tag_name": VERSION, "draft": False, "prerelease": False,
                                            "assets": [{"name": "MemoBridge-portable.zip"}], "published_at": "2026-12-15T03:00:00Z"}]).encode())
            response.status = 200
            return response
        with patch("memhub.updates.CHANNEL", "preview"):
            self.assertTrue(run(self.paths, "check", opener=same)["notify"])
        with patch("memhub.updates.CHANNEL", "stable"):
            self.assertIsNone(run(self.paths)["release"])
            self.assertIsNone(run(self.paths)["published"])
            verified = run(self.paths, "check", opener=same)
            self.assertEqual(verified["status"], "current")
            self.assertTrue(verified["published"])

    def test_web_actions_require_consent_and_expose_no_update_execution(self):
        from memhub.updates import run

        self.start()
        path = "/api/updates"
        self.assertTrue(self.api(path)["enabled"])
        self.api(path, {"action": "disable"})
        self.assertFalse(self.api(path, {"action": "auto"})["enabled"])
        for body in (dict(action="enable"), dict(action="check"), dict(action="install", confirm=True),
                     dict(action="check", confirm=True, url="https://example.invalid")):
            self.assertEqual(self.api(path, body, status=400)["code"], "INVALID_ARGUMENT")
        self.assertIsNone(run(self.paths)["last_attempt"])
        self.assertTrue(self.api(path, dict(action="enable", confirm=True))["enabled"])
        self.assertEqual(self.api(path, dict(action="check", confirm=True))["status"], "unknown")
        run(self.paths, "check", opener=self.http)
        release = self.api(path)["release"]
        result = self.api(path, dict(action="defer", confirm=True, version=release["version"]))
        self.assertTrue(result["deferred_until"])
        self.assertFalse(self.api(path, dict(action="disable"))["enabled"])

    def test_startup_waits_for_overview_before_auto(self):
        from tests.test_wave6_cockpit import cockpit_script
        result = cockpit_script("""
            const result = {headers:[]};
            async function fetch(path, options) {
              if (options.method === 'POST') result.headers.push(options.headers['X-MemHub-CSRF']);
              return {ok:true, json:async () => ({ok:true,data:{enabled:true}})};
            }
            (async () => {
              await loadUpdates('status');
              state.overview.csrf_token = 'ready';
              await loadUpdates('status');
            })();
        """)
        self.assertEqual(result["headers"], ["ready"])

    def test_home_requires_visible_frame_before_ack(self):
        from tests.test_wave6_cockpit import cockpit_script
        result = cockpit_script("""
            const result = {calls:[]};
            function requestAnimationFrame(callback) { callback(); }
            const notice = $('stableNotice');
            notice.getClientRects = () => [1];
            notice.getBoundingClientRect = () => ({top:20, bottom:50});
            window.innerHeight = 600;
            api = async (path, body) => { result.calls.push(body); };
            document.visibilityState = 'hidden';
            renderUpdates({notify:true, release:{version:'v1.2.3'}});
            result.before = result.calls.length;
            document.visibilityState = 'visible';
            document.onvisibilitychange();
            result.title = notice.textContent;
        """)
        self.assertEqual(result["before"], 0)
        self.assertIn("v1.2.3", result["title"])
        self.assertEqual(result["calls"], [dict(action="shown", version="v1.2.3")])

    def test_settings_confirm_network_and_only_auto_check_once(self):
        from tests.test_wave6_cockpit import cockpit_script

        result = cockpit_script("""
            const result = {calls:[]}, report = {current:'v1.0.0', enabled:false};
            state.overview.csrf_token = 'ready';
            state.page = 'settings';
            api = async (path, body) => {
              result.calls.push(body || 'status');
              if (body && body.action === 'enable') report.enabled = true;
              if (body && body.action === 'disable') report.enabled = false;
              if (body && body.action === 'auto') {
                report.notify = true;
                report.release = {version:'v1.2.0', summary:'<b>纯文本</b>', risk:'核对', source_versions:'v1.0.0',
                  url:'https://github.com/capricornus9527/multi-agent-memhub/releases/tag/v1.2.0'};
              }
              if (body && body.action === 'defer') report.deferred_until = '2026-12-23T00:00:00Z';
              return Object.assign({}, report);
            };
            (async function () {
              await loadUpdates('status');
              $('checkUpdates').onclick();
              $('modalCancel').onclick();
              $('toggleUpdates').onclick();
              result.before = result.calls.length;
              await $('modalForm').onsubmit({preventDefault() {}});
              result.opened = $('updatePanel').open;
              result.text = nodeText($('releaseInfo'));
              await loadUpdates('status');
              await $('deferUpdates').onclick();
              result.hidden = $('deferUpdates').hidden;
              await $('toggleUpdates').onclick();
            })();
        """)
        self.assertEqual(result["before"], 1)
        self.assertTrue(result["opened"] and result["hidden"])
        self.assertIn("<b>纯文本</b>", result["text"])
        self.assertIn("复制 GitHub", result["text"])
        self.assertEqual(result["calls"], ["status", dict(action="enable", confirm=True), dict(action="auto"),
                                           "status", dict(action="defer", version="v1.2.0", confirm=True),
                                           dict(action="disable")])

    def test_git_fast_forward_ignored_collision_and_divergence_are_read_only(self):
        from memhub.updates import REPOSITORY, run

        def git(*args):
            return subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=dev@example.invalid",
                                   "-c", "core.autocrlf=false", *args], cwd=self.install,
                                  env=environment(self.root), check=True, capture_output=True, timeout=10).stdout

        git("init", "--initial-branch=main")
        git("remote", "add", "origin", f"https://github.com/{REPOSITORY}.git")
        app = self.install / "hub.py"
        app.write_bytes(b"initial")
        (self.install / ".gitignore").write_bytes(b"added.py\n")
        git("add", ".")
        git("commit", "-m", "base")
        base = git("rev-parse", "HEAD").decode().strip()
        git("switch", "-c", "candidate")
        added = self.install / "added.py"
        added.write_bytes(b"candidate")
        git("add", "-f", "added.py")
        git("commit", "-m", "release")
        git("tag", "v1.10.0")
        git("switch", "main")

        def report():
            return run(self.paths, "preflight", version="v1.10.0")

        clean = report()
        self.assertTrue(clean["fast_forward"])
        self.assertIn("快进", clean["guidance"])
        self.assertFalse(clean["source_verified"])  # 本地标签不能证明存在正式发布。
        added.write_bytes(b"private")
        git("update-index", "--assume-unchanged", "hub.py")
        app.write_bytes(b"modified")
        index = self.install / ".git/index"
        before = index.read_bytes()
        self.assertCountEqual(report()["conflicts"], ["added.py", "hub.py"])
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(added.read_bytes(), b"private")
        git("update-index", "--no-assume-unchanged", "hub.py")
        git("commit", "-am", "personal")
        diverged = report()
        self.assertFalse(diverged["fast_forward"])
        self.assertIn("分支", diverged["guidance"])
        self.assertEqual(diverged["base"], base)
        self.assertEqual(diverged["status"], "blocked")
        self.assertEqual(app.read_bytes(), b"modified")

    def test_candidate_inventory_must_be_complete(self):
        import os
        from unittest.mock import patch
        from memhub.updates import run
        new = self.paths.sandbox / "candidate"
        new.mkdir()
        from memhub.version import CHANNEL, VERSION
        for folder, tag, channel in ((new, "v1.10.0", "stable"), (self.install, VERSION, CHANNEL)):
            content = tag.encode()
            (folder / "hub.py").write_bytes(content)
            manifest = dict(version=tag, channel=channel, files={"hub.py": sha256(content).hexdigest()},
                            **schema_declaration())
            (folder / "MANIFEST.json").write_text(json.dumps(manifest))
        self.manifest_digest = sha256((new / "MANIFEST.json").read_bytes()).hexdigest()
        run(self.paths, "check", opener=self.http)
        def report():
            return run(self.paths, "preflight", version="v1.10.0", target=new)
        with self.subTest("local"):
            self.assertEqual(report()["status"], "review")
        hidden = new / "unreadable"
        hidden.mkdir()
        (hidden / "extra.py").write_bytes(b"x")
        scan = os.scandir
        def unavailable(path):
            if path == hidden:
                raise PermissionError
            return scan(path)
        with self.subTest("directory"), patch("os.scandir", unavailable):
            self.assertEqual(report()["status"], "blocked")
        with self.subTest("exclusive migration"):
            path = new / "MANIFEST.json"
            path.write_text(json.dumps(dict(json.loads(path.read_bytes()), schema_version=SCHEMA_VERSION + 1)))
            blocked = report()
            self.assertEqual(blocked["status"], "blocked")
            self.assertIn("schema_mismatch", blocked["blockers"])
            self.assertRegex(blocked["message"], f"主库 v{SCHEMA_VERSION + 1}.*独占.*Setup")
        with self.subTest("shape"):
            (new / "MANIFEST.json").write_text("[]")
            self.assertEqual(report()["status"], "blocked")

    def test_archive_protects_local_edits_and_checks_candidate_manifest(self):
        from memhub.updates import run

        new = self.paths.sandbox / "候选"
        new.mkdir()
        from memhub.version import CHANNEL, VERSION
        for folder, version, files in ((self.install, VERSION, ["hub.py", "old.py"]),
                                       (new, "v1.10.0", ["hub.py", "extra.py"])):
            data = version.encode()
            for name in files:
                (folder / name).write_bytes(data)
            manifest = dict(version=version, channel="stable" if folder == new else CHANNEL,
                            files={name: sha256(data).hexdigest() for name in files}, **schema_declaration())
            (folder / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")

        def report():
            return run(self.paths, "preflight", version="v1.10.0", target=new)

        clean = report()
        self.assertEqual(clean["status"], "review")
        self.assertEqual(clean["keep_local"], ["old.py"])
        self.manifest_digest = sha256((new / "MANIFEST.json").read_bytes()).hexdigest()
        run(self.paths, "check", at=self.at, opener=self.http)
        self.assertTrue(report()["source_verified"])
        self.assertEqual(report()["status"], "review")
        personal = self.install / "my-notes.txt"
        personal.write_bytes(b"mine")
        self.assertIn(personal.name, report()["conflicts"])
        self.assertEqual(personal.read_bytes(), b"mine")
        source = self.install / "MANIFEST.json"
        original = source.read_bytes()
        expanded = json.loads(original)
        expanded["files"][personal.name] = sha256(personal.read_bytes()).hexdigest()
        source.write_text(json.dumps(expanded), encoding="utf-8")
        untrusted = report()
        self.assertNotEqual(untrusted["status"], "checked")
        self.assertNotIn(personal.name, untrusted["remove"])
        self.assertIn(personal.name, untrusted["keep_local"])
        source.write_bytes(original)
        for name in ("hub.py", "old.py", "extra.py", "integrations/codex.toml"):
            path = self.install / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"local")
        changed = report()
        self.assertEqual(changed["status"], "blocked")
        self.assertEqual(changed["remove"], [])
        self.assertCountEqual(changed["conflicts"], ["my-notes.txt", "hub.py", "extra.py", "old.py", "integrations/codex.toml"])
        (new / "hub.py").write_bytes(b"modified")
        self.assertIn("checksum", report()["blockers"])
        self.assertEqual((self.install / "old.py").read_bytes(), b"local")


class DownloadTests(WebCase):
    def setUp(self):
        super().setUp()
        from dataclasses import replace
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        paths = self.hub.runtime
        from memhub.version import VERSION
        self.install = paths.install_root / "versions" / VERSION
        self.install.mkdir(parents=True)
        for name in ("MemoBridgeWindow.exe", "MANIFEST.json"):
            (self.install / name).touch()
        self.paths = replace(paths, install_root=self.install)
        self.tag = "v1.9.0"
        self.redirect = "/asset"
        self.calls = []
        case = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                case.calls.append(self.path)
                if self.path == "/asset":
                    if getattr(case, "serve_asset", None):
                        case.serve_asset(self)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(case.payload)))
                    self.end_headers()
                    self.wfile.write(case.payload)
                else:
                    self.send_response(302)
                    self.send_header("Location", case.redirect)
                    self.end_headers()

            def log_message(self, *args):
                pass

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        self.origin = "http://127.0.0.1:" + str(server.server_port)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)

    def prepare(self, *, extra=None, schema=SCHEMA_VERSION, exclusive=True, bad_member=False, inner=None, outer=None):
        import zipfile
        prefix = "versions/" + self.tag + "/"
        files = {prefix + name: name.encode() for name in ("hub.py", "runtime/python.exe", "MemoBridgeWindow.exe")}
        def encode(data, metadata):
            return json.dumps(dict(version=self.tag, channel="stable", schema_version=schema,
                                   archive_schema_version=1, data_schema_min=schema,
                                   data_schema_max=schema, requires_exclusive_upgrade=exclusive,
                                   files={k: sha256(v).hexdigest() for k, v in data.items()}) | (metadata or {})).encode()
        files[prefix + "MANIFEST.json"] = encode({k[len(prefix):]: v for k, v in files.items()}, inner)
        files.update({name: b"x" for name in ("MemoBridge.exe", "MemoBridgeMcp.exe", "MemoBridgeUpdater.exe")})
        files["active.json"] = json.dumps(dict(active=self.tag, previous=None)).encode()
        files.update(extra or {})
        self.manifest = encode(files, outer)
        if bad_member:
            files[prefix + "hub.py"] = b"damaged"
        with BytesIO() as stream:
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as z:
                for name, content in files.items():
                    z.writestr(name, content)
                z.writestr("MANIFEST.json", self.manifest)
            self.payload = stream.getvalue()
        self.metadata()

    def metadata(self):
        from memhub.updates import run
        def opener(req, *, timeout):
            assets = [dict(name=name, digest="sha256:" + sha256(content).hexdigest()) for name, content in (
                ("MANIFEST.json", self.manifest), ("MemoBridge-portable.zip", self.payload))]
            response = BytesIO(json.dumps([dict(tag_name=self.tag, draft=False, prerelease=False,
                                                 published_at="2026-12-20T00:00:00Z", assets=assets)]).encode())
            response.status = 200
            return response
        self.assertEqual(run(self.paths, "check", opener=opener)["mode"], "desktop")

    def stage(self):
        from memhub.updates import stage_update
        return stage_update(self.paths, self.tag, test_origin=self.origin)

    def test_302_and_digest_chain(self):
        from pathlib import Path
        from memhub.models import HubError
        self.prepare()
        result = self.stage()
        self.assertEqual(self.calls, ["/MemoBridge-portable.zip", "/asset"])
        folder = Path(result["stage"])
        self.assertEqual(result["digest"], sha256((folder / "MANIFEST.json").read_bytes()).hexdigest())
        self.assertEqual((folder / "hub.py").read_bytes(), b"hub.py")
        self.payload += b"intercepted"
        with self.assertRaises(HubError):
            self.stage()
        self.prepare()
        self.manifest += b"tampered"
        self.metadata()
        with self.assertRaises(HubError):
            self.stage()
        self.prepare(bad_member=True)
        with self.assertRaises(HubError):
            self.stage()

    def test_interrupted_response_resumes_from_written_bytes(self):
        from memhub.updates import stage_update
        self.prepare()
        requests, snapshots = [], []
        split = len(self.payload) // 2

        def serve(handler):
            requested = handler.headers.get("Range")
            requests.append((requested, handler.headers.get("If-Range")))
            start = split if requested else 0
            handler.send_response(206 if requested else 200)
            handler.send_header("ETag", '"package-v1"')
            handler.send_header("Content-Length", str(len(self.payload) - start))
            if requested:
                handler.send_header("Content-Range", f"bytes {start}-{len(self.payload)-1}/{len(self.payload)}")
            handler.end_headers()
            handler.wfile.write(self.payload[start:] if requested else self.payload[:split])

        self.serve_asset = serve
        stage_update(self.paths, self.tag, test_origin=self.origin, progress=snapshots.append)
        self.assertEqual(requests, [(None, None), (f"bytes={split}-", '"package-v1"')])
        self.assertEqual({item["stage"] for item in snapshots}, {"downloading", "verifying", "extracting"})
        self.assertEqual(snapshots[-1]["downloaded_bytes"], len(self.payload))

    def test_local_package_stages_without_release_check(self):
        from memhub.updates import run, stage_local_update
        self.prepare()
        (self.paths.user_root / "updates" / "state.json").unlink()
        source = self.paths.sandbox / "MemoBridge-portable.zip"
        source.write_bytes(self.payload)
        staged = stage_local_update(self.paths, str(source))
        self.assertEqual(staged["version"], self.tag)
        self.assertEqual(source.read_bytes(), self.payload)
        self.assertEqual(self.calls, [])
        pointer = self.install.parents[1] / "active.json"
        pointer.write_text(json.dumps(dict(active=self.install.name, previous="v1.0.0")), "utf-8")
        self.assertEqual(run(self.paths)["welcome"], self.install.name)
        self.assertEqual(run(self.paths, "welcome_seen")["welcomed"], self.install.name)
        self.assertIsNone(run(self.paths)["welcome"])

    def test_both_package_manifests_stop_before_exclusive_migration(self):
        from memhub.models import HubError
        from memhub.updates import stage_local_update
        source = self.paths.sandbox / "MemoBridge-portable.zip"
        for kwargs in (dict(inner=dict(schema_version=SCHEMA_VERSION + 1)), dict(outer=dict(exclusive_migration=True)),
                       dict(inner=dict(archive_schema_version=2)), dict(schema=SCHEMA_VERSION + 1, exclusive=True)):
            with self.subTest(kwargs=kwargs):
                self.prepare(**kwargs)
                source.write_bytes(self.payload)
                with self.assertRaisesRegex(HubError, "独占.*Setup.*恢复点") as error:
                    stage_local_update(self.paths, str(source))
                self.assertEqual(error.exception.code, "SCHEMA_MISMATCH")
                self.assertEqual(self.calls, [])
                self.assertFalse(list((self.install.parents[1] / "staging").iterdir()))
        for value in (0, "false", None):
            self.prepare(outer=dict(exclusive_migration=value))
            source.write_bytes(self.payload)
            with self.assertRaises(HubError) as error:
                stage_local_update(self.paths, str(source))
            self.assertEqual(error.exception.code, "SCHEMA_MISMATCH")

    def test_local_package_rejects_wrong_hash_bad_manifest_and_downgrade(self):
        from memhub.models import HubError
        from memhub.updates import stage_local_update
        source = self.paths.sandbox / "MemoBridge-portable.zip"
        self.prepare()
        source.write_bytes(self.payload)
        with self.assertRaises(HubError) as mismatch:
            stage_local_update(self.paths, str(source), sha256_digest="a" * 64)
        self.assertEqual(mismatch.exception.code, "UPDATE_CHECKSUM")

        self.prepare(bad_member=True)
        source.write_bytes(self.payload)
        with self.assertRaises(HubError) as invalid_file:
            stage_local_update(self.paths, str(source))
        self.assertEqual(invalid_file.exception.code, "UPDATE_CHECKSUM")

        self.tag = "v1.0.0"
        self.prepare()
        source.write_bytes(self.payload)
        with self.assertRaises(HubError) as old:
            stage_local_update(self.paths, str(source))
        self.assertEqual(old.exception.code, "VERSION_CONFLICT")
        self.assertFalse(list((self.install.parents[1] / "staging").iterdir()))

    def test_range_falls_back_on_200_or_inconsistent_partial_response(self):
        from unittest.mock import patch
        self.prepare()
        split = len(self.payload) // 2
        for kind in ("full", "etag", "range", "length", "416"):
            requests = []
            def serve(handler):
                requested = handler.headers.get("Range")
                requests.append(requested)
                partial = bool(requested) and kind not in ("full", "416")
                status = 206 if partial else (416 if requested and kind == "416" else 200)
                handler.send_response(status)
                handler.send_header("ETag", '"changed"' if requested and kind == "etag" else '"original"')
                start = split if partial else 0
                handler.send_header("Content-Length", str(len(self.payload) - start + (partial and kind == "length")))
                if partial:
                    header_start = start + (kind == "range")
                    handler.send_header("Content-Range", f"bytes {header_start}-{len(self.payload)-1}/{len(self.payload)}")
                handler.end_headers()
                handler.wfile.write(self.payload[:split] if len(requests) == 1 else self.payload[start:])

            self.serve_asset = serve
            with self.subTest(kind=kind), patch("memhub.updates.sleep"):
                self.assertEqual(self.stage()["version"], self.tag)
                self.assertEqual(requests, [None, f"bytes={split}-"] + ([] if kind == "full" else [None]))

    def test_total_deadline_interrupts_dripping_response_headers(self):
        from threading import Event
        from time import monotonic, sleep
        from unittest.mock import patch
        from memhub.models import HubError

        self.prepare()
        disconnected = Event()

        def drip(handler):
            try:
                handler.wfile.write(b"HTTP/1.1 200 OK\r\nX-Drip: ")
                for _ in range(30):
                    handler.wfile.write(b"a")
                    sleep(0.04)
                handler.wfile.write(b"\r\nContent-Length: 1\r\n\r\nx")
            except OSError:
                disconnected.set()

        self.serve_asset = drip
        with patch("memhub.updates._DOWNLOAD_LIMIT", 0.35):
            started = monotonic()
            with self.assertRaises(HubError) as failure:
                self.stage()
            elapsed = monotonic() - started
        self.assertEqual(failure.exception.code, "UPDATE_TIMEOUT")
        self.assertLess(elapsed, 0.9)
        self.assertTrue(disconnected.wait(0.4))

    def test_slow_active_transfer_and_timeout_receipt_across_requests(self):
        from email.message import Message
        from unittest.mock import Mock, patch
        from memhub.models import HubError
        from memhub.updates import stage_update
        self.prepare()
        self.seconds = 0
        split = len(self.payload) // 2
        attempts = []
        case = self

        class SlowResponse(BytesIO):
            def read1(self, count):
                case.seconds += 20
                if self.fail and self.tell() == split:
                    raise TimeoutError
                return super().read(min(count, max(1, split // 8), split - self.tell()) if self.fail else count)

        def open_response(req, timeout):
            attempts.append(req.get_header("Range"))
            self.assertEqual(timeout, 30)
            response = SlowResponse(self.payload)
            response.status = 200
            response.headers = Message()
            response.headers["ETag"] = '"fixed"'
            response.fail = len(attempts) == 1
            if len(attempts) == 2:
                raise TimeoutError
            if len(attempts) == 3:
                response = SlowResponse(self.payload[split:])
                response.fail, response.status = False, 206
                response.headers = Message()
                response.headers["ETag"] = '"fixed"'
                response.headers["Content-Range"] = f"bytes {split}-{len(self.payload)-1}/{len(self.payload)}"
            response.headers["Content-Length"] = str(len(response.getvalue()))
            return response

        with patch("memhub.updates.request.build_opener", return_value=Mock(open=open_response)), \
                patch("memhub.updates._ATTEMPTS", 2), patch("memhub.updates.sleep"), \
                patch("memhub.updates.monotonic", side_effect=lambda: self.seconds):
            with self.assertRaises(HubError) as timeout:
                self.stage()
            self.assertEqual(timeout.exception.code, "UPDATE_TIMEOUT")
            self.assertIn("MB", timeout.exception.message)
            self.assertIn("KB/s", timeout.exception.message)
            self.assertGreater(self.seconds, 120)
            snapshots = []
            self.assertEqual(stage_update(self.paths, self.tag, test_origin=self.origin,
                                          progress=snapshots.append)["version"], self.tag)
            self.assertEqual(attempts, [None, f"bytes={split}-", f"bytes={split}-"])
            self.assertEqual(snapshots[0]["downloaded_bytes"], split)

    def test_reject_external_redirect_zip_escape_bomb_and_incompatible_schema(self):
        from memhub.models import HubError
        self.prepare()
        self.redirect = "http://127.0.0.1:1/asset"
        with self.assertRaises(HubError):
            self.stage()
        self.assertEqual(self.calls, ["/MemoBridge-portable.zip"])
        self.redirect = "/asset"
        for extra in ({"../escape": b"x"}, {f"versions/{self.tag}/../outside": b"x"},
                      {f"versions/{self.tag}/CON.txt": b"x"}, {f"versions/{self.tag}/a": b"A" * 200000}):
            self.prepare(extra=extra)
            with self.subTest(member=next(iter(extra))), self.assertRaises(HubError):
                self.stage()
        for kwargs in ({"schema": 5, "exclusive": False}, {"schema": SCHEMA_VERSION + 1}, {"exclusive": False}):
            self.prepare(**kwargs)
            with self.assertRaises(HubError) as error:
                self.stage()
            self.assertEqual(error.exception.code, "SCHEMA_MISMATCH")
        self.assertFalse(list((self.install.parents[1] / "staging").iterdir()))
        self.assertFalse(list(self.paths.sandbox.rglob("escape")))

