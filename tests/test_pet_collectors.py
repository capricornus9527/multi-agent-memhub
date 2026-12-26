"""桌宠采集、遥测隐私与只读接入片段。遥测打开审计仅存在于独立子进程中。"""
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from addons.pet.collectors import _recent_lines, collect_snapshot, resolve_pack_id
from addons.pet.hooks import render_hooks
from addons.pet.protocol import append_event, set_enabled, update_config
from tests.common import ENTRY, FLAGS, PYTHON, ROOT, environment, isolated
from tests.pet_provider_codex_agy_cases import grant_sampling, normal_paths


NOW = 1_800_000_000


def telemetry(kind, when=NOW, **payload):
    return {"type": "event_msg", "timestamp": when, "payload": {"type": kind, **payload}}


def audited_sample(root, *allowed_sessions):
    """监视真实 open 事件，提前拒绝凭据、非指定会话或日常库的读写。"""
    home = root / "profile"
    os.environ.update(USERPROFILE=str(home), HOME=str(home), CODEX_HOME=str(home / "custom-codex"))
    assert Path.home() == home
    opened = []

    def audit(event, args):
        if event != "open" or not isinstance(args[0], (str, bytes)):
            return
        path = Path(os.fsdecode(args[0])).absolute()
        if path.is_relative_to(home):
            if path not in allowed_sessions or args[2] & (os.O_RDWR | os.O_WRONLY | os.O_CREAT | os.O_TRUNC):
                raise AssertionError(f"越界或非只读的会话文件访问：{path}")
            opened.append(str(path))
        elif ".codex" in path.parts or path.is_relative_to(ROOT / "data") or path.is_relative_to(ROOT / "integrations"):
            raise AssertionError(f"隔离根以外的数据访问：{path}")

    sys.addaudithook(audit)
    # 模拟正常双根，强制使用测试进程和离线额度，禁止启动其他宿主。
    with patch("addons.pet.collectors.probe_provider", side_effect=AssertionError("意外启动宿主探针")):
        snapshot = collect_snapshot(normal_paths(root), process_probe=lambda: ["codex.exe"], quota_probe=False, now=NOW)
    print(json.dumps({"snapshot": snapshot, "opened": opened}, ensure_ascii=False))


class PetCollectorTests(unittest.TestCase):
    def test_stop_during_session_iteration(self):
        from addons.pet import collectors, daemon
        root = Path(self.enterContext(isolated()))
        folder = root / "sessions"
        folder.mkdir()
        for i in range(3):
            (folder / f"rollout-{i}.jsonl").write_text("{}")
        set_enabled(root, True)
        update_config(root, {"permissions": {"sample": True, "sessions": True, "session_sources": ["codex"]}})
        original, opened, stopped = collectors._recent_sessions, [], []
        def stop(*args, **kwargs):
            rows = original(*args, **kwargs)
            yield next(rows)
            daemon.switch_pet(root, False)
            stopped.append(True)
            yield from rows
        real_open = Path.open
        def observe(path, *args, **kwargs):
            if path.parent == folder:
                opened.append(bool(stopped))
            return real_open(path, *args, **kwargs)
        with patch.object(collectors, "_recent_sessions", stop), patch.object(Path, "open", observe):
            result = collect_snapshot(root, sessions_dir=folder, cleanup_expired=False)
        self.assertEqual(stopped, [True])
        self.assertEqual(opened, [False])
        self.assertFalse(result["enabled"])

    def test_stop_before_process_probe(self):
        from addons.pet import collectors, daemon
        root = Path(self.enterContext(isolated()))
        set_enabled(root, True)
        update_config(root, {"permissions": {"sample": True}})
        discover = collectors.discover_packs
        def stop(*args):
            result = discover(*args)
            daemon.switch_pet(root, False)
            return result
        probe = Mock(return_value=[])
        with patch.object(collectors, "discover_packs", stop):
            result = collect_snapshot(root, process_probe=probe, desktop_fallback=True, cleanup_expired=False)
        probe.assert_not_called()
        self.assertFalse(result["enabled"])
        self.assertIsNone(result["sampling_revision"])


    def setUp(self):
        self.root = Path(self.enterContext(isolated()))

    def test_permissions_are_separate_and_missing_probes_stay_offline(self):
        set_enabled(self.root, True)
        process = Mock(return_value=["codex.exe"])
        sessions = self.root / "模拟会话"
        sessions.mkdir()
        (sessions / "rollout-demo.jsonl").write_text(json.dumps(telemetry("task_started")), encoding="utf-8")

        def sample(probe):
            result = collect_snapshot(self.root, process_probe=probe, sessions_dir=sessions, now=NOW)
            return next(p["state"] for p in result["platforms"] if p["id"] == "codex")

        with patch("addons.pet.collectors._local_processes", side_effect=AssertionError("不得运行真实进程探针")):
            self.assertEqual(sample(process), "offline")
            process.assert_not_called()
            update_config(self.root, {"permissions": {"sample": True}})
            self.assertEqual(sample(process), "idle")
            self.assertEqual(sample(None), "offline")
            update_config(self.root, {"permissions": {"sessions": True}})
            self.assertEqual(sample(process), "idle")
            update_config(self.root, {"permissions": {"session_sources": ["codex"]}})
            self.assertEqual(sample(process), "working")
            update_config(self.root, {"permissions": {"sessions": False}})
            self.assertEqual(sample(process), "idle")

    def sample(self, processes=(), *, sessions_dir=False, now=NOW):
        return collect_snapshot(self.root, process_probe=lambda: processes,
                                sessions_dir=sessions_dir, now=now)

    @unittest.skipUnless(os.name == "nt", "Windows 浮窗备用采样")
    def test_desktop_fallback_respects_codex_registry(self):
        from addons.pet.desktop import win32_pet

        grant_sampling(self.root)
        registry = self.root / "data/pet/providers.json"
        append_event(self.root, platform="workbuddy", state="working", model="deepseek-v4")
        with (patch("addons.pet.desktop.win32_api.process_names", return_value=[]),
              patch("addons.pet.collectors._codex_telemetry", return_value=(None, None, [])) as logs,
              patch("addons.pet.collectors.probe_provider", return_value=None) as probe):
            for settings in ({"enabled": False}, {"status_cmd": ["custom"]}, {"status_cmd": []}):
                with self.subTest(settings=settings):
                    registry.write_text(json.dumps({"codex": settings}), encoding="utf-8")
                    _, snapshot = win32_pet._sample(self.root)
                    self.assertEqual(snapshot["characters"][0]["id"], "deepseek")
                    logs.assert_not_called()
            registry.unlink()
            win32_pet._sample(self.root)
            probe.assert_not_called()
            logs.assert_called_once()

    def test_process_rules_reserved_platforms_and_registered_agent(self):
        registry = self.root / "integrations" / "platforms.json"
        registry.parent.mkdir()
        registry.write_text(json.dumps({"custom": [{"id": "studio", "name": "离线工作室",
                                                    "agent": "studio-client"}]}), encoding="utf-8")
        grant_sampling(self.root)
        update_config(self.root, {"custom_process_rules": {
            "studio": ["first.exe", "STUDIO-EDITOR.EXE"], "codex": "CodeHelper.exe",
        }})
        processes = [r"C:\Apps\ANTIGRAVITY.EXE", "codehelper", "DSH.EXE", "WorkBuddy",
                     "claude.exe", "studio-editor.exe"]
        cards = {p["id"]: p for p in self.sample(processes)["platforms"]}
        for family in ("gemini", "gpt", "deepseek"):
            card = cards.pop(family)
            self.assertEqual((card["pack_id"], card["state"]), (family, "offline"))
        self.assertEqual(set(cards), {"antigravity", "codex", "dsh", "workbuddy", "claude", "studio"})
        self.assertTrue(all(p["state"] == "idle" and p["quota"] is None for p in cards.values()))
        self.assertEqual((cards["studio"]["name"], cards["studio"]["pack_id"]), ("离线工作室", "generic"))
        self.assertTrue(append_event(self.root, platform="studio-client", state="working",
                                     created_at=NOW, tool_name="memory_meta"))
        cards = {p["id"]: p for p in self.sample(["CodeHelper-preview.exe"])["platforms"]}
        self.assertEqual(cards["codex"]["state"], "offline")
        self.assertEqual(cards["studio"]["last_activity"],
                         {"state": "working", "created_at": NOW, "tool_name": "memory_meta"})

    def test_platform_pack_priority(self):
        config = {"pack_bindings": {}}
        packs = {"generic", "gemini", "gpt", "deepseek"}
        for platform, family in (("antigravity", "gemini"), ("codex", "gpt"), ("dsh", "deepseek")):
            with self.subTest(platform=platform):
                self.assertEqual(resolve_pack_id(platform, packs, config), family)
                self.assertEqual(resolve_pack_id(platform, packs - {family}, config), "generic")
                self.assertEqual(resolve_pack_id(platform, packs | {platform}, config), platform)
                bound = {"pack_bindings": {platform: "studio"}}
                self.assertEqual(resolve_pack_id(platform, packs | {platform, "studio"}, bound), "studio")

    def test_bindings_follow_available_packs_and_keep_platform_activity(self):
        set_enabled(self.root, True)
        append_event(self.root, platform="dsh", state="working", tool_name="read_file", created_at=NOW)

        def cards():
            return {p["id"]: p for p in self.sample()["platforms"]}

        update_config(self.root, {"pack_bindings": {"dsh": "studio", "codex": "missing"}})
        initial = cards()
        self.assertEqual((initial["dsh"]["pack_id"], initial["codex"]["pack_id"]), ("deepseek", "gpt"))
        folder = self.root / "data" / "pet" / "custom_packs" / "studio"
        folder.mkdir(parents=True)
        (folder / "idle.gif").touch()
        bound = cards()["dsh"]
        self.assertEqual((bound["pack_id"], bound["last_activity"]["tool_name"]), ("studio", "read_file"))
        update_config(self.root, {"pack_bindings": {"dsh": "gemini"}})
        self.assertEqual(cards()["dsh"]["pack_id"], "gemini")
        update_config(self.root, {"pack_bindings": {"dsh": ""}})
        self.assertEqual(cards()["dsh"], initial["dsh"])

    def test_reserved_platform_override_and_registered_agent(self):
        registry = self.root / "integrations" / "platforms.json"
        registry.parent.mkdir()
        registry.write_text(json.dumps({
            "overrides": {"dsh": {"agent": "DSH-Agent"}},
            "custom": [{"id": "studio", "name": "Studio", "agent": "workbuddy"}],
        }), encoding="utf-8")
        grant_sampling(self.root)
        for agent in ("DSH-Agent", "workbuddy"):
            append_event(self.root, platform=agent, state="working", created_at=NOW)
        for source in (self.root, normal_paths(self.root)):
            with self.subTest(source=source), patch("addons.pet.collectors.probe_provider", side_effect=AssertionError):
                cards = {p["id"]: p for p in collect_snapshot(source, process_probe=tuple,
                                                              sessions_dir=False, now=NOW)["platforms"]}
                self.assertEqual((cards["dsh"]["name"], cards["dsh"]["state"]), ("DSH", "working"))
                self.assertEqual(cards["studio"]["state"], "working")
                self.assertNotIn("workbuddy", cards)

    def test_official_sessions_only_read_rollouts_and_project_quota(self):
        grant_sampling(self.root)
        home = self.root / "profile"
        sessions = home / "custom-codex" / "sessions"
        day = sessions / "2026" / "12" / "13"
        day.mkdir(parents=True)
        latest = day / "rollout-current.jsonl"
        private = "合成私密消息-COLLECTOR-42"
        primary = dict(used_percent=18.5, window_minutes=300, resets_at=NOW + 300)
        secondary = dict(used_percent=64, window_minutes=10080, resets_at=NOW + 604800)
        rows = [
            telemetry("task_started", NOW - 10),
            telemetry("token_count", NOW - 3, rate_limits={
                "primary": dict(primary, other=private), "secondary": secondary, "account": private}),
            telemetry("request_user_input", NOW - 1, question=private),
            {"type": "response_item", "payload": {"type": "message", "content": private,
                                                  "rate_limits": {"primary": {"used_percent": 99}}}},
        ]
        latest.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")
        os.utime(latest, (NOW, NOW))
        old = sessions / "rollout-old.jsonl"
        old.write_text(json.dumps(telemetry("error")), encoding="utf-8")
        os.utime(old, (NOW - 60, NOW - 60))
        (home / ".codex").mkdir()
        for path in (home / ".codex" / "auth.json", day / "auth.json", day / "rollout-cookie.jsonl",
                     day / "rollout-OAuth.jsonl", day / "rollout-token.jsonl", day / "other.jsonl"):
            path.write_text(private, encoding="utf-8")
            os.utime(path, (NOW + 60, NOW + 60))

        boot = ("from pathlib import Path; import sys; "
                "from tests.test_pet_collectors import audited_sample; "
                "audited_sample(*map(Path, sys.argv[1:]))")
        result = subprocess.run([PYTHON, *FLAGS, "-c", boot, self.root, latest, old], cwd=ROOT,
                                env=dict(environment(self.root), USERPROFILE=str(home), HOME=str(home),
                                         MEMHUB_PET_COCKPIT_DIR=str(home / "empty"),
                                         CODEX_HOME=str(sessions.parent)),
                                capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertNotIn(private, json.dumps(report["snapshot"], ensure_ascii=False))
        self.assertEqual(set(report["opened"]), {str(latest), str(old)})
        cards = {p["id"]: p for p in report["snapshot"]["platforms"]}
        self.assertEqual(cards["codex"]["quota"], {"primary": primary, "secondary": secondary})
        self.assertEqual(cards["codex"]["state"], "waiting_input")
        self.assertEqual(cards["codex"]["last_activity"], {"state": "waiting_input", "created_at": NOW - 1})
        self.assertTrue(all(p["quota"] is None for key, p in cards.items() if key != "codex"))

    def test_quota_uses_event_time_for_same_owner_and_codex_bucket(self):
        grant_sampling(self.root)
        def observation(when, used, *, bucket="codex", reset=NOW + 100):
            return telemetry("token_count", when, rate_limits={
                "limit_id": bucket, "primary": {"used_percent": used, "resets_at": reset}})

        def session(name, modified, account, *rows):
            path = self.root / f"rollout-{name}.jsonl"
            meta = {"type": "session_meta", "payload": {"creator_account_id": account, "creator_user_id": "u"}}
            path.write_text("\n".join(map(json.dumps, [meta, *rows])), encoding="utf8")
            os.utime(path, (modified, modified))

        session("active", NOW, "a", observation(NOW-60, 68), telemetry("task_started", NOW-15))
        session("other", NOW-1, "b", observation(NOW, 99))
        session("earlier-file", NOW-2, "a", observation(NOW-10, 69), observation(NOW-25, 65),
                observation(NOW-7, 93, bucket="other"), observation(NOW-4, 100, reset=NOW),
                telemetry("error", NOW-1))
        card = next(p for p in self.sample(sessions_dir=self.root)["platforms"] if p["id"] == "codex")
        self.assertEqual(card["quota"], {"primary": {"used_percent": 69, "resets_at": NOW + 100}})
        self.assertEqual(card["state"], "working")

    def test_empty_malformed_and_expired_quota_is_hidden(self):
        grant_sampling(self.root)
        sessions = self.root / "fixture-sessions"
        sessions.mkdir()
        log = sessions / "sample.jsonl"
        cases = [
            ("empty", ""),
            ("malformed", "{broken"),
            ("wrong_payload", json.dumps(telemetry("user_message", rate_limits={"primary": {"used_percent": 15}}))),
            ("invalid", json.dumps(telemetry("token_count", rate_limits={
                "primary": {"used_percent": False}, "secondary": {"used_percent": 101}}))),
            ("expired", json.dumps(telemetry("token_count", rate_limits={
                "primary": {"used_percent": 100, "resets_at": NOW}}))),
        ]
        for name, contents in cases:
            with self.subTest(name=name):
                log.write_text(contents, encoding="utf-8")
                cards = self.sample(["codex.exe"], sessions_dir=sessions)["platforms"]
                self.assertTrue(all(p["quota"] is None for p in cards))
        set_enabled(self.root, False)
        with patch.object(Path, "home", side_effect=AssertionError("未启用时不能扫描用户配置")):
            self.assertFalse(self.sample(sessions_dir=None)["enabled"])

    def test_cockpit_gemini_remaining_reset_and_degradation(self):
        grant_sampling(self.root)
        folder = self.root / "Cockpit #%"
        folder.mkdir()

        def cards():
            snapshot = collect_snapshot(self.root, process_probe=tuple, sessions_dir=False,
                                        cockpit_dir=folder, now=NOW)
            return {card["id"]: card["quota"] for card in snapshot["platforms"]}

        self.assertIsNone(cards()["antigravity"])
        self.assertEqual(list(folder.iterdir()), [])
        accounts = sqlite3.connect(folder / "antigravity_accounts.sqlite")
        try:
            accounts.executescript("CREATE TABLE account_index_state(singleton, state); "
                                   "CREATE TABLE summaries(source, account_id, created_at); "
                                   "INSERT INTO summaries VALUES (0,'active',123);")
            accounts.execute("INSERT INTO account_index_state VALUES (1,?)",
                             (json.dumps({"current_id": "active", "source": 0}),))
            accounts.commit()
        finally:
            accounts.close()
        self.assertIsNone(cards()["antigravity"])

        db_path = folder / "platform-quota-history-v1.sqlite"
        history = sqlite3.connect(db_path)
        try:
            history.execute("CREATE TABLE quota_observations(platform, account_id, account_created_at, "
                            "metric, observed_at, remaining, reset_at)")

            def insert(metric, remaining, *, account="active", created=123, age=1, reset=NOW+51):
                history.execute("INSERT INTO quota_observations VALUES ('antigravity',?,?,?,?,?,?)",
                                (account, created, metric, (NOW-age)*1000, remaining, reset*1000+789))
            insert("gemini-5h", 64)
            insert("gemini-5h", 5, age=20)
            insert("gemini-5h", 8, account="other", age=0)
            insert("gemini-5h", 9, created=122, age=0)
            insert("3p-weekly", 100, age=0)
            insert("gemini-weekly", 65)
            history.commit()
            primary = {"used_percent": 36, "window_minutes": 300, "resets_at": NOW+51}
            secondary = {"used_percent": 35, "window_minutes": 10080, "resets_at": NOW+51}
            quotas = cards()
            self.assertEqual(quotas.pop("antigravity"), {"primary": primary, "secondary": secondary})
            self.assertTrue(all(value is None for value in quotas.values()))
            history.execute("BEGIN EXCLUSIVE")
            self.assertIsNone(cards()["antigravity"])
            history.rollback()
            insert("gemini-5h", 0, age=0, reset=NOW-1)
            history.commit()
            self.assertEqual(cards()["antigravity"], {"secondary": secondary})
            insert("gemini-weekly", "invalid", age=0)
            history.commit()
            self.assertIsNone(cards()["antigravity"])
            self.assertEqual(history.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            history.execute("DELETE FROM quota_observations WHERE observed_at = ?", (NOW * 1000,))
            history.commit()
            # 最新两窗仍在 WAL 中，须通过普通只读连接看到提交。
            self.assertTrue(db_path.with_name(db_path.name + "-wal").is_file())
            self.assertEqual(cards()["antigravity"], {"primary": primary, "secondary": secondary})
        finally:
            history.close()
        # 最后一个写连接退出后只剩主库；只读采样也不应创建 WAL/SHM。
        files = {db_path, folder / "antigravity_accounts.sqlite"}
        self.assertEqual(set(folder.iterdir()), files)
        self.assertEqual(cards()["antigravity"], {"primary": primary, "secondary": secondary})
        if os.name == "nt":
            self.assertEqual(set(folder.iterdir()), files)
        db_path.write_bytes(b"broken sqlite")
        self.assertIsNone(cards()["antigravity"])

    def test_isolated_session_defaults_for_collector_web_and_cli(self):
        from addons.pet.web_api import overview

        grant_sampling(self.root)
        home = self.root / "profile"
        daily = home / ".codex" / "sessions"
        local = self.root / "data" / "pet" / "codex_sessions"

        def seed(folder, percent):
            folder.mkdir(parents=True)
            # overview 和独立 CLI 使用实时时钟；同一事件也须早于测试采样时钟 NOW。
            row = telemetry("token_count", when=1_700_000_000, rate_limits={"primary": {"used_percent": percent}})
            (folder / "rollout-fixture.jsonl").write_text(json.dumps(row), encoding="utf-8")

        def quota(snapshot):
            return next(card["quota"] for card in snapshot["platforms"] if card["id"] == "codex")

        seed(daily, 91)
        with (patch.dict(os.environ, CODEX_HOME=str(daily.parent)),
              patch.object(Path, "home", side_effect=AssertionError("隔离根不得查找用户主目录"))):
            self.assertIsNone(quota(self.sample(sessions_dir=None)))
            self.assertFalse(local.exists())
            seed(local, 17)
            self.assertEqual(quota(self.sample(sessions_dir=None)), {"primary": {"used_percent": 17}})
            self.assertEqual(quota(self.sample(sessions_dir=daily)), {"primary": {"used_percent": 91}})
            self.assertIsNone(quota(self.sample(sessions_dir=False)))
            self.assertEqual(quota(overview(self.root)["snapshot"]), {"primary": {"used_percent": 17}})
        result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, "pet", "status", "--json"],
                                cwd=self.root, env=dict(environment(self.root), USERPROFILE=str(home), HOME=str(home),
                                                        CODEX_HOME=str(daily.parent)),
                                capture_output=True, encoding="utf-8", timeout=15, check=True)
        self.assertEqual(quota(json.loads(result.stdout)), {"primary": {"used_percent": 17}})

    def test_reverse_scan_budget_omits_partial_first_line(self):
        grant_sampling(self.root)
        class CountingStream(io.BytesIO):
            bytes_read = 0

            def read(self, size=-1):
                data = super().read(size)
                self.bytes_read += len(data)
                return data

        limit = 256 * 1024
        for tail in (b"", b"\n"):
            stream = CountingStream(b"old\n" + b"x" * (limit * 3) + b"\nnewest" + tail)
            lines = [line for line in _recent_lines(stream) if line]
            self.assertLessEqual(stream.bytes_read, limit)
            self.assertEqual(lines, [b"newest"])
        across_blocks = b"y" * (64 * 1024 + 3)
        self.assertEqual(list(_recent_lines(io.BytesIO(b"older\n" + across_blocks))), [across_blocks, b"older"])

        log = self.root / "rollout-large.jsonl"
        old = telemetry("token_count", rate_limits={"primary": {"used_percent": 42}})
        log.write_bytes(json.dumps(old).encode() + b"\n" + b"x" * limit + b"\n" +
                        json.dumps(telemetry("task_complete")).encode())
        codex = next(p for p in self.sample(sessions_dir=self.root)["platforms"] if p["id"] == "codex")
        self.assertIsNone(codex["quota"])
        self.assertEqual(codex["state"], "done")

    def test_redirected_isolated_session_directory_is_ignored(self):
        grant_sampling(self.root)
        daily = self.root / "profile" / ".codex" / "sessions"
        daily.mkdir(parents=True)
        (daily / "rollout-other.jsonl").write_text(json.dumps(telemetry("error")), encoding="utf-8")
        link = self.root / "data" / "pet" / "codex_sessions"
        try:
            link.symlink_to(daily, target_is_directory=True)
        except OSError as exc:
            if os.name != "nt" or exc.winerror != 1314:
                raise
            import _winapi
            _winapi.CreateJunction(str(daily), str(link))
            self.addCleanup(link.rmdir)
        else:
            self.addCleanup(link.unlink)
        with patch("addons.pet.collectors._read_session", side_effect=AssertionError("不能读取重定向的会话")):
            codex = next(p for p in self.sample(sessions_dir=None)["platforms"] if p["id"] == "codex")
        self.assertIsNone(codex["quota"])
        self.assertIsNone(codex["last_activity"])

    def test_delegate_is_stable_and_explicit_event_replaces_inference(self):
        grant_sampling(self.root)
        append_event(self.root, platform="codex", state="working", created_at=NOW, ttl_sec=30)
        self.assertEqual(self.sample()["interactions"], [])
        inferred, = self.sample(["antigravity"])["interactions"]
        self.assertEqual((inferred["script"], inferred["from_platform"], inferred["to_platform"]),
                         ("delegate_supervise", "antigravity", "codex"))
        self.assertEqual(self.sample(["antigravity"], now=NOW + 1)["interactions"], [inferred])
        append_event(self.root, type="interaction", script="delegate_supervise", label="派单已签收",
                     from_platform="antigravity", to_platform="codex", created_at=NOW + 2, ttl_sec=60)
        explicit, = self.sample(["antigravity"], now=NOW + 3)["interactions"]
        self.assertNotEqual(explicit["id"], inferred["id"])
        self.assertEqual(explicit["label"], "派单已签收")
        self.assertEqual(self.sample(now=NOW + 31)["interactions"], [explicit])
        self.assertEqual(self.sample(now=NOW + 62)["interactions"], [])

    def test_hook_snippets_use_top_level_entry_and_given_root(self):
        snippets = render_hooks(self.root)
        base = [str(PYTHON), *FLAGS, str(ENTRY), "--root", str(self.root), "--isolated", "pet"]
        states = {"UserPromptSubmit": "working", "PreToolUse": "working", "PostToolUse": "working",
                  "Stop": "done", "Notification": "waiting_input"}
        hooks = snippets["claude"]["hooks"]
        self.assertEqual(hooks.keys(), states.keys())
        for name, state in states.items():
            handler, = hooks[name][0]["hooks"]
            self.assertEqual(handler["type"], "command")
            flags = ["--stdin-hook"] if name in ("PreToolUse", "PostToolUse") else []
            self.assertEqual([handler["command"], *handler["args"]],
                             [*base, "emit", "--platform", "claude", "--state", state, *flags, "--quiet"])
        self.assertEqual(tomllib.loads(snippets["codex"])["notify"],
                         [*base, "emit", "--platform", "codex", "--state", "done", "--quiet", "--notify"])
        examples = snippets["cli"].splitlines()
        self.assertEqual(len(examples), 7)
        for line in examples:
            for value in (str(PYTHON), str(ENTRY), str(self.root), "--root"):
                self.assertIn(value, line)
        self.assertIn("emit", examples[0])
        self.assertIn("dsh", examples[1])
        self.assertIn("custom_ai", examples[2])
        self.assertIn("delegate_supervise", examples[3])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_desktop_renderer_contract_and_lazy_qt_probe(self):
        original_import = __import__
        qt = Mock(side_effect=ImportError("测试环境缺少 Qt"))

        def import_module(name, *args, **kwargs):
            if name == "PySide6" or name.startswith("PySide6."):
                return qt(name, *args, **kwargs)
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=import_module):
            interface = runpy.run_path(str(ROOT / "addons" / "pet" / "desktop" / "interface.py"))
            qt.assert_not_called()
            renderer = interface["DesktopRenderer"]
            self.assertEqual(renderer.__abstractmethods__, {"consume_snapshot", "close"})
            with self.assertRaises(TypeError):
                renderer()
            missing = interface["probe_pyside6"]()
            self.assertIs(missing["available"], False)
            self.assertIn("PySide6", missing["install_hint"])
            qt.side_effect = None
            qt.return_value = SimpleNamespace(QtWidgets=SimpleNamespace(QWidget=object))
            self.assertIs(interface["probe_pyside6"]()["available"], True)
