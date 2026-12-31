"""V1.3.1 批次 2 的离线供给、Windows 生命周期与管理台验收。"""
import base64
from dataclasses import replace
from email.message import Message
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import stat
import subprocess
import threading
from time import monotonic
from urllib.error import HTTPError
from unittest import TestCase
from unittest.mock import patch
import zipfile
import _winapi

from memhub import archive_backup, external_agent, tunnel_manager as tunnel, updates
from memhub.config import runtime
from memhub.models import HubError
from memhub.service import Service
from tests.common import FLAGS, HubCase, PYTHON, ROOT, environment
from tests.test_interfaces import request
from tests.test_wave6_cockpit import cockpit_script
from tests.test_web_and_platforms import WebCase


_CLIENT = "tunnel-client.exe"
_ID = "tunnel_test_" + "a1" * 16
_SECRET = "memo-test/" + "use-only-runtime-key"
_TUNNEL = "/api/platforms/tunnel"
_EXTERNAL = "/api/platforms/external"
_STARTUP = "/api/settings/tray-startup"


class _FakeJob:
    def __init__(self, exit_code=None):
        self.code = exit_code
        self.closed = self.terminated = False

    def poll(self):
        return self.code

    def wait(self, timeout):
        if self.code is None:
            raise subprocess.TimeoutExpired(_CLIENT, timeout)
        return self.code

    def terminate(self):
        self.terminated = True
        self.code = 1

    def close(self):
        self.closed = True


class _Registry:
    def __init__(self):
        self.value = None

    def read(self):
        return self.value

    def write(self, command):
        self.value = command


class ReleaseDownloadTests(HubCase):
    def fetch(self, folder, contents, *, corrupt=False, duplicate_digest=False, source=None):
        archive = "tunnel-client-v0.0.23-windows-amd64.zip"
        folder.mkdir()
        original = self.root / (folder.name + ".zip")
        with zipfile.ZipFile(original, "x") as bundle:
            for member, data in contents:
                bundle.writestr(member, data)
        released = original.read_bytes()
        urls = [tunnel._ASSETS + "v0.0.23/" + name for name in (archive, "SHA256SUMS.txt")]
        sums = (sha256(released).hexdigest() + " *" + archive + "\r\n").encode()
        def read(url, limit, *, asset=False):
            if asset:
                self.assertEqual(url, urls[1])
                return sums * (2 if duplicate_digest else 1)
            self.assertEqual(url, tunnel._RELEASE)
            return json.dumps(dict(tag_name="v0.0.23", draft=False, prerelease=False, assets=[
                dict(name=archive, browser_download_url=source or urls[0]),
                dict(name="SHA256SUMS.txt", browser_download_url=urls[1])])).encode()

        def download(url, dest, receipt, expected, loopback, progress, *, download_prefix):
            self.assertEqual((url, expected, loopback, download_prefix),
                             (urls[0], sha256(released).hexdigest(), None, tunnel._ASSETS))
            dest.write_bytes(released + (b"changed" if corrupt else b""))

        return tunnel.fetch_official(folder, read=read, download=download)

    def test_mandatory_hash_and_single_file_extraction(self):
        contents = [(_CLIENT, b"synthetic exe"), ("cloudflared.exe", b"must not extract"), ("NOTICE", b"notice")]
        target = self.fetch(self.root / "verified", contents)
        self.assertEqual(target.read_bytes(), b"synthetic exe")
        self.assertEqual([target], list(target.parent.glob("*.exe")))
        for name, options, code in (
            ("tampered", dict(corrupt=True), "UPDATE_CHECKSUM"),
            ("double", dict(duplicate_digest=True), "UPDATE_CHECKSUM"),
            ("foreign", dict(source="https://example.invalid/asset.zip"), "UPDATE_HTTP"),
        ):
            with self.subTest(name=name), self.assertRaises(HubError) as caught:
                self.fetch(self.root / name, contents, **options)
            self.assertEqual(caught.exception.code, code)
            self.assertFalse((self.root / name / _CLIENT).exists())

    def test_zip_slip_drive_names_and_links_are_rejected(self):
        link = zipfile.ZipInfo("linked.exe")
        link.create_system, link.external_attr = 3, (stat.S_IFLNK | 0o777) << 16
        for index, member in enumerate(("../outside", r"..\outside", "C:/outside", link)):
            folder = self.root / str(index)
            with self.subTest(member=member), self.assertRaises(HubError) as caught:
                self.fetch(folder, [(_CLIENT, b"binary"), (member, b"outside")])
            self.assertEqual(caught.exception.code, "UPDATE_EXTRACT")
            self.assertFalse((folder / _CLIENT).exists())
        self.assertFalse((self.root / "outside").exists())

    def test_redirect_checks_each_hop_before_opening(self):
        start = tunnel._ASSETS + "v0.0.23/SHA256SUMS.txt"
        release_cdn = "https://release-assets.githubusercontent.com/github-production-release-asset/fixture"
        bad = "https://example.invalid/SHA256SUMS.txt"

        def hop(_http, req):
            location = {start: release_cdn, release_cdn: bad}[req.full_url]
            headers = Message()
            headers["Location"] = location
            raise HTTPError(req.full_url, 302, "", headers, None)

        class Watch:
            open = staticmethod(hop)

        with self.assertRaisesRegex(HubError, "不允许"):
            updates._open_asset(None, start, {}, None, Watch(), tunnel._ASSETS)


class TunnelTests(HubCase):
    def test_control_plane_status_does_not_follow_non_loopback_urls(self):
        path = self.root / "health.url"
        with patch.object(tunnel, "HTTPConnection") as http:
            path.write_text("http://example.invalid:44001", "ascii")
            self.assertEqual(tunnel._child_health(path), "starting")
            http.assert_not_called()
            path.write_text("http://127.0.0.1:44001", "ascii")
            for status, fields, expected in (
                ("unknown", {}, "starting"),
                ("ok", {}, "running"),
                ("degraded", {"http_status": 403}, "denied"),
                ("degraded", {"http_status": 429}, "reconnecting"),
            ):
                payload = dict(schema_version=1, component="control-plane", status=status, details=fields)
                reply = BytesIO(json.dumps(payload).encode())
                reply.status = 200
                http.return_value.getresponse.return_value = reply
                self.assertEqual(tunnel._child_health(path), expected)
            http.assert_called_with("127.0.0.1", 44001, timeout=0.5)
            http.return_value.request.assert_called_with("GET", "/health/control-plane")

    def test_dpapi_roundtrip_local_only_and_legacy_clear(self):
        manager = tunnel.TunnelManager(self.hub)
        self.addCleanup(manager.close)
        with self.assertRaisesRegex(HubError, "隧道 ID"):
            manager.save_credentials(_ID.upper(), _SECRET)
        self.assertFalse(manager.credential.exists())
        self.assertTrue(manager.save_credentials("tunnel_" + "0" * 32, _SECRET)["has_credentials"])
        self.assertEqual(manager._decrypt()["runtime_key"], _SECRET)
        self.assertTrue(manager.save_credentials(_ID, _SECRET)["has_credentials"])
        self.assertEqual(manager._decrypt(), dict(tunnel_id=_ID, runtime_key=_SECRET))
        self.assertTrue(manager.credential.is_relative_to(manager.paths.sandbox))
        self.assertFalse(manager.credential.is_relative_to(self.root))
        for path in manager.home.rglob("*"):
            if path.is_file():
                raw = path.read_bytes()
                for text in (_ID, _SECRET):
                    self.assertNotIn(text.encode(), raw)
                    self.assertNotIn(text.encode("utf-16-le"), raw)
        self.assertNotIn(_SECRET, json.dumps(manager.status()))
        self.assertNotIn(_ID, json.dumps(manager.status()))
        self.assertNotIn(_SECRET, json.dumps(external_agent.build_access_prompt(self.hub, tunnel.AGENT)))

        # 即使旧凭据被误放进附件目录，换机备份也不应收录该文件。
        copied = self.root / "data" / "attachments" / manager.credential.name
        copied.parent.mkdir(exist_ok=True)
        copied.write_bytes(manager.credential.read_bytes())
        skipped = []
        self.assertFalse(any(name.endswith(copied.name) for _, name, _ in archive_backup._objects(self.hub, skipped)))
        self.assertIn("sensitive_file", skipped)
        manager.clear_credentials()
        legacy = manager.legacy[0]
        other_root = self.root.parent / "另一份资料"
        other_root.mkdir()
        other = tunnel.TunnelManager(Service(replace(self.hub.runtime, user_root=other_root)))
        self.addCleanup(other.close)
        self.assertEqual(other.legacy, manager.legacy)
        other.save_credentials(_ID, _SECRET)
        other_envelope = other.credential.read_bytes()
        for envelope in (
            dict(tunnel_id=_ID, api_key_dpapi=archive_backup._dpapi(_SECRET.encode("utf-16-le"), protect=True).hex()),
            dict(version=1, ciphertext=base64.b64encode(archive_backup._dpapi(
                json.dumps(dict(tunnel_id=_ID, runtime_key=_SECRET)).encode(), protect=True)).decode()),
        ):
            original = json.dumps(envelope).encode()
            legacy.write_bytes(original)
            self.assertTrue(manager.status()["legacy_credentials"])
            self.assertTrue(manager.import_credentials()["has_credentials"])
            self.assertEqual(manager._decrypt(), dict(tunnel_id=_ID, runtime_key=_SECRET))
            cleared = manager.clear_credentials()
            self.assertFalse(cleared["has_credentials"])
            self.assertTrue(cleared["legacy_credentials"])
            self.assertEqual(legacy.read_bytes(), original)
            self.assertEqual(other.credential.read_bytes(), other_envelope)
            manager.refresh()
            self.assertFalse(manager.credential.exists())

    def test_path_candidates_require_confirmation_and_digest_must_match(self):
        client = self.root.parent / _CLIENT
        client.write_bytes(b"initial")
        with patch("memhub.tunnel_manager.os.get_exec_path", return_value=[str(client.parent)]), \
                patch.object(tunnel.TunnelManager, "_prepare") as prepare:
            manager = tunnel.TunnelManager(self.hub, spawn=lambda *args, **kwargs: None)
            self.addCleanup(manager.close)
            manager.save_credentials(_ID, _SECRET)
            external_agent.save_agent(self.hub, tunnel.AGENT, {"enabled": True})
            manager.refresh()
            state = manager.status()
            self.assertIn(str(client), state["detected_clients"])
            self.assertIsNone(state["client_path"])
            with self.assertRaises(HubError):
                manager.doctor()
            prepare.assert_not_called()
            external_agent.save_agent(self.hub, tunnel.AGENT, {"enabled": False})
            manager.set_path(str(client))
        client.write_bytes(b"changed")
        external_agent.save_agent(self.hub, tunnel.AGENT, {"enabled": True})
        with patch.object(manager, "_spawn") as spawn:
            manager.refresh()
            self.assertEqual(manager.status()["status"], "error")
            with self.assertRaisesRegex(HubError, "重新确认"):
                manager.doctor()
            spawn.assert_not_called()

    def test_download_publishes_to_fixture_and_discovers_managed_binary(self):
        done = threading.Event()

        def fetch(work):
            self.assertTrue(work.is_relative_to(self.hub.runtime.sandbox))
            candidate = work / _CLIENT
            candidate.write_bytes(b"verified stand-in")
            return candidate

        manager = tunnel.TunnelManager(self.hub, fetch=fetch)
        self.addCleanup(manager.close)
        install = manager._install

        def finish():
            try:
                install()
            finally:
                done.set()

        with patch.object(manager, "_install", finish):
            manager.download()
            self.assertTrue(done.wait(5))
        self.assertEqual(manager.status()["download"]["state"], "ready")
        self.assertEqual(manager.managed.read_bytes(), b"verified stand-in")
        self.assertEqual(manager.managed.parts[-3:], ("tools", "tunnel-client", _CLIENT))
        manager.set_path("")
        self.assertEqual(manager.status()["client_path"], str(manager.managed))
        manager.managed_receipt.unlink()
        self.assertIsNone(manager.status()["client_path"])
        self.assertFalse(list(manager.managed.parent.glob(".download-*")))

    @patch.object(external_agent, "_verified_binding", lambda *_: True)
    def test_immediate_stop_exponential_backoff_and_restart_from_configuration(self):
        calls, children = [], []
        tick = 10.0
        connection = "starting"

        def spawn(args, *, env, cwd):
            calls.append((args, env, cwd))
            if len(calls) == 1:
                raise OSError(_SECRET)
            child = _FakeJob()
            children.append(child)
            return child, child

        manager = tunnel.TunnelManager(self.hub, spawn=spawn, clock=lambda: tick, health=lambda _: connection)
        self.addCleanup(manager.close)
        self.assertEqual(manager.status()["status"], "unconfigured")
        client = self.root.parent / "安装目录" / _CLIENT
        client.parent.mkdir()
        client.write_bytes(b"fake")
        manager.set_path(str(client))
        manager.save_credentials(_ID, _SECRET)
        self.assertEqual(manager.status()["status"], "stopped")
        self.assertFalse(calls)
        external_agent.save_agent(self.hub, tunnel.AGENT, {"enabled": True})
        manager.refresh()
        self.assertEqual(manager.status()["status"], "reconnecting")
        self.assertNotIn(_SECRET, json.dumps(manager.status()))
        manager.refresh()
        self.assertEqual(len(calls), 1)
        tick += 1
        manager.refresh()
        children[-1].code = 7
        manager.refresh()
        self.assertTrue(children[-1].terminated and children[-1].closed)
        tick += 1
        manager.refresh()
        self.assertEqual(len(calls), 2)
        tick += 1
        manager.refresh()
        self.assertEqual(len(calls), 3)
        command, env, work = calls[-1]
        self.assertEqual(command[:6], [str(client), "run", "--profile-file", manager.profile.as_posix(),
                                       "--control-plane.tunnel-id", _ID])
        self.assertNotIn(_SECRET, command)
        self.assertEqual(env[tunnel._KEY], _SECRET)
        self.assertEqual(Path(env["LOCALAPPDATA"]), manager.paths.control_root)
        self.assertEqual(work, manager.home)
        yaml = manager.profile.read_text("utf-8")
        for fragment in ("env:CONTROL_PLANE_API_KEY", "-Xutf8", "--propose-only", tunnel.AGENT, PYTHON.as_posix()):
            self.assertIn(fragment, yaml)
        self.assertNotIn(_SECRET, yaml)
        self.assertNotIn(_ID, yaml)
        connection = "running"
        manager._observe()
        self.assertEqual(manager.status()["status"], "running")
        connection = "reconnecting"
        manager._observe()
        self.assertEqual(manager.status()["status"], "reconnecting")

        competing = tunnel.TunnelManager(self.hub, spawn=spawn)
        self.addCleanup(competing.close)
        competing.refresh()
        self.assertEqual(len(calls), 3)
        self.assertIn("另一个忆桥服务", competing.status()["error"])
        competing.close()
        external_agent.save_agent(self.hub, tunnel.AGENT, {"enabled": False})
        manager.refresh()
        self.assertEqual(manager.status()["status"], "stopped")
        self.assertTrue(children[-1].terminated and children[-1].closed)
        external_agent.save_agent(self.hub, tunnel.AGENT, {"enabled": True})
        manager.refresh()
        self.assertEqual(len(calls), 4)
        manager.close()
        self.assertTrue(children[-1].terminated and children[-1].closed)

    def test_real_windows_job_reaps_child_tree(self):
        pid_file = self.root / "child.pid"
        script = ("import pathlib,subprocess,sys,threading\n"
                  "child=subprocess.Popen([sys.executable,*sys.argv[2:],'-c','import threading;threading.Event().wait(20)'])\n"
                  "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
                  "threading.Event().wait(20)\n")
        pair = tunnel.TunnelManager._start_job([PYTHON, *FLAGS, "-c", script, str(pid_file), *FLAGS],
                                               cwd=self.root, env=environment(self.root))
        self.addCleanup(pair[0].close)
        deadline = monotonic() + 5
        while (not pid_file.is_file() or not pid_file.stat().st_size) and monotonic() < deadline:
            threading.Event().wait(0.02)
        pid = int(pid_file.read_text())
        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
        self.addCleanup(_winapi.CloseHandle, handle)
        tunnel.TunnelManager._terminate(pair)
        self.assertIsNotNone(pair[1].poll())
        self.assertEqual(_winapi.WaitForSingleObject(handle, 2000), _winapi.WAIT_OBJECT_0)

    def test_tray_startup_injected_registry_and_custom_local_app_data(self):
        local = runtime(self.root).sandbox / "本机 数据"
        paths = runtime(self.root, isolated=True, local_app_data=local)
        registry = _Registry()
        # 模拟入口只参与命令行编码，不访问磁盘。避免深工作树路径在同一命令中重复三次。
        entry = ROOT / ".test-忆桥 A.exe"
        startup = tunnel.TrayStartup(paths, registry=registry, resolve_entry=lambda: entry)
        self.assertEqual(startup.status(), dict(enabled=False, available=True, current_profile=False))
        self.assertTrue(startup.set(True)["current_profile"])
        self.assertEqual(updates._command_args(registry.value),
                         [str(entry), "--tray", "--root", str(self.root), "--local-app-data", str(local)])
        self.assertFalse(startup.set(False)["enabled"])
        self.assertIsNone(registry.value)
        entry = self.root.parent / ("长" * 160) / "MemoBridge.exe"
        with self.assertRaisesRegex(HubError, "长度限制"):
            startup.set(True)
        self.assertIsNone(registry.value)
        with self.assertRaisesRegex(HubError, "不访问 Windows 注册表"):
            tunnel.TrayStartup(paths).set(True)


class BatchTwoWebTests(WebCase):
    @patch.object(external_agent, "_verified_binding", lambda *_: True)
    def test_authenticated_routes_reload_and_shutdown(self):
        registry, jobs = _Registry(), []
        client = self.root.parent / _CLIENT
        client.write_bytes(b"stand-in")

        def spawn(args, **_):
            pair = _FakeJob(exit_code=0 if args[1] == "doctor" else None)
            jobs.append(pair)
            return pair, pair

        self.start(tunnel_options={"spawn": spawn}, tray_startup_options={
            "registry": registry, "resolve_entry": lambda: self.root.parent / "MemoBridge.exe"})

        def configure(action, **fields):
            return self.api(_EXTERNAL, dict(action=action, confirm=True, agent_id=tunnel.AGENT) | fields)

        def manage(action, *, status=200, **fields):
            return self.api(_TUNNEL, dict(action=action, confirm=True) | fields, status=status)

        self.assertEqual(request(self.server.url, target=_TUNNEL)[0], 403)
        self.assertEqual(self.api(_TUNNEL)["status"], "unconfigured")
        self.assertEqual(manage("download", status=403)["code"], "FORBIDDEN")
        self.assertEqual(manage("doctor", status=409)["code"], "NOT_CONFIGURED")
        self.assertEqual(manage("path", path=str(client))["client_path"], str(client))
        stored = manage("save_credentials", tunnel_id=_ID, runtime_key=_SECRET)
        self.assertEqual(stored["status"], "stopped")
        self.assertNotIn(_SECRET, json.dumps(stored))
        self.assertNotIn(_ID, json.dumps(stored))
        self.assertTrue(manage("doctor")["passed"])
        self.assertTrue(jobs[-1].closed)
        configure("configure", enabled=True, allowed_scopes=["global"], approval_mode="manual_all")
        self.assertEqual(self.api(_TUNNEL)["status"], "starting")
        configure("configure", enabled=False)
        self.assertTrue(jobs[-1].closed)
        self.assertEqual(self.api(_TUNNEL)["status"], "stopped")
        configure("configure", enabled=True)
        self.assertFalse(manage("clear_credentials")["has_credentials"])
        self.assertTrue(jobs[-1].closed)
        legacy = self.server.tunnel.legacy[0]
        legacy.write_text(json.dumps(dict(tunnel_id=_ID,
            api_key_dpapi=archive_backup._dpapi(_SECRET.encode("utf-16-le"), protect=True).hex())), "utf-8")
        imported = manage("import_credentials")
        self.assertTrue(imported["has_credentials"])
        self.assertNotIn(_SECRET, json.dumps(imported))
        self.assertTrue(legacy.is_file())
        self.assertFalse(self.api(_STARTUP)["enabled"])
        self.assertTrue(self.api(_STARTUP, dict(action="set", confirm=True, enabled=True))["enabled"])
        self.assertFalse(self.api(_STARTUP, dict(action="set", confirm=True, enabled=False))["enabled"])
        wrapper = self.api(_EXTERNAL, dict(action="dot_wrapper", confirm=True, agent_id="dot"))
        self.assertEqual(Path(wrapper["path"]), self.root / "dot-memobridge.cmd")
        self.assertTrue(Path(wrapper["path"]).is_file())
        self.assertFalse(jobs[-1].closed)
        self.server.shutdown()
        self.assertTrue(jobs[-1].terminated and jobs[-1].closed)

    def test_steward_shows_high_risk_reason_and_auto_applied_undo(self):
        self.start()
        self.api(_EXTERNAL, dict(action="configure", agent_id="dot", confirm=True,
                                 enabled=True, allowed_scopes=["global"], approval_mode="auto_low_risk"))
        low = external_agent.submit_proposal(self.hub, "dot", request_id="batch-two-low", scope="global",
                                             operation="create", kind="fact", title="合成低风险", body="普通记录")
        protected = self.hub.record("global", "fact", "合成约束", "权限规则", constraint_level="core", sync=False)
        target = self.hub.timeline(mid=protected["mid"], limit=1)["items"][0]
        high = external_agent.submit_proposal(self.hub, "dot", request_id="batch-two-high", scope="global",
                                              operation="revise", body="更改权限规则", mid=target["mid"],
                                              expected_vuid=target["vuid"], expected_meta=target["meta_revision"])
        view = self.api("/api/steward")
        self.assertEqual(view["external_recent"][0]["id"], low["proposal_id"])
        self.assertTrue(view["external_recent"][0]["auto_applied"])
        self.assertEqual(view["external_proposals"][0]["id"], high["proposal_id"])
        self.assertIn("目标是核心、红线或置顶记忆", view["external_proposals"][0]["review_reasons"])
        self.assertTrue(self.api("/api/steward", dict(action="external_undo", confirm=True,
                                                     entry_id=low["proposal_id"]))["undone"])


class FrontendTests(TestCase):
    def test_late_poll_does_not_overwrite_clear_result(self):
        result = cockpit_script("""
          const result = {};
          state.page = 'external';
          tunnelPanel = buildTunnelPanel();
          let resolvePoll;
          api = (url, body) => body ? Promise.resolve({status:'unconfigured', has_credentials:false,
            download:{state:'idle'}}) : new Promise(resolve => { resolvePoll = resolve; });
          (async () => {
            const pending = refreshTunnel();
            await tunnelPanel.clear.onclick();
            resolvePoll({status:'running', has_credentials:true, download:{state:'idle'}});
            await pending;
            result.status = tunnelPanel.status.textContent;
          })();
        """)
        self.assertEqual(result["status"], "待配置")

    def test_static_controls_and_safe_dom_rendering(self):
        assets = ROOT / "memhub/web_assets"
        js = (assets / "app.js").read_text("utf-8")
        html = (assets / "index.html").read_text("utf-8")
        css = (assets / "app.css").read_text("utf-8")
        self.assertIn('id="trayStartup"', html)
        self.assertIn("开机静默启动到托盘", html)
        self.assertIn(".tunnel-controls", css)
        self.assertIn("生成本机一键入口（dot-memobridge.cmd）", js)
        self.assertIn("入库策略", js)
        self.assertIn("全部待确认", js)
        self.assertIn("自动入库", js)
        self.assertIn("拦截原因", js)
        self.assertNotIn("DSH 等不参与自动简报写入", js)
        self.assertNotIn("innerHTML", js.split("function buildTunnelPanel()", 1)[1].split("function renderExternalAgents", 1)[0])
        result = cockpit_script("""
          const result = {};
          tunnelPanel = buildTunnelPanel();
          tunnelSnapshot = {status:'reconnecting', error:'<img src=fixture>', has_credentials:true,
            client_path:'<svg onload=fixture>', download:{state:'idle'}};
          renderTunnelStatus();
          result.status = tunnelPanel.status.textContent;
          result.path = tunnelPanel.client.textContent;
          result.notice = nodeText(tunnelPanel.root);
          result.password = tunnelPanel.root.children.filter(n => n.tag === 'label')
            .map(n => n.querySelector('input').type).includes('password');
          renderTrayStartup({enabled:true, available:true, current_profile:true});
          result.tray = $('trayStartup').checked;
        """)
        self.assertIn("<img src=fixture>", result["status"])
        self.assertEqual(result["path"], "<svg onload=fixture>")
        self.assertIn("仅限个人 Plus", result["notice"])
        self.assertTrue(result["password"] and result["tray"])
