"""同一授权流程的合成第三来源。真实宿主只在单独的隔离演练中启用。"""
from contextlib import contextmanager

from memhub import platforms
from memhub.models import HubError
from tests.common import HubCase


class HistoryTests(HubCase):
    def setUp(self):
        super().setUp()
        from memhub.history import History
        self.project = self.root / "项目"
        self.profile = self.root / "模拟来源"
        self.profile.mkdir()
        self.project.mkdir()
        self.scope = self.hub.create_project("工作", str(self.project))["scope"]
        platforms.save_platform(dict(id="other", name="第三来源"), root=self.root)
        self.account = "first"
        self.sessions = [dict(id="a", title="甲", cwd=str(self.project), updated="now", revision="r1")]
        self.reads = 0
        self.after_read = None
        self.service = History(self.hub, opener=self.open, executables={"other": self.root / "other.exe"})
        self.args = dict(workspace_path=str(self.project), source="other", reader="codex")

    @contextmanager
    def open(self, platform, profile, workspace, **options):
        self.assertEqual((platform, profile, workspace), ("other", self.profile, self.project))
        yield self

    def identity(self):
        return self.account

    def recent(self, limit):
        return self.sessions[:limit]

    def read(self, candidate, limit, *, before_read=None):
        if before_read:
            before_read()
        self.reads += 1
        if self.after_read:
            self.after_read()
        return dict(messages=[dict(role="user", text="已确认 A，B 只是想法", position="1"),
                              dict(role="assistant", text="写完 A，未执行 B", position="2")], truncated=False)

    def test_desktop_reload_reselects_once_only_when_unpinned(self):
        from memhub.history import History
        @contextmanager
        def connect(*args, **kwargs):
            self.assertTrue(kwargs["desktop"])
            yield self
        source = History(self.hub, opener=connect, executables={"antigravity": self.root / "agy.exe"})
        args = dict(self.args, source="antigravity")
        self.sessions[0]["title_digest"] = "same-title"
        def changed(*values, **kwargs):
            kwargs["before_read"]()
            self.reads += 1
            if self.reads % 2:
                self.sessions[0] = dict(self.sessions[0], updated=str(self.reads), revision="r" + str(self.reads + 1))
                raise HubError("VERSION_CONFLICT", "加载后修订更新")
            return dict(messages=[dict(role="user",text="复验后")], truncated=False)
        self.read = changed
        source.grant(**args, desktop=True, confirm=True, profile=self.profile)
        self.assertEqual(self.reads, 2)
        result = source.relay(**args)
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["evidence"]["revision"], "r4")
        self.assertNotIn("messages", source.relay(**args, revision="r4"))
        self.assertEqual(self.reads, 5)

    def test_desktop_grant_rechecks_first_sample_and_keeps_choice(self):
        from memhub.history import History
        @contextmanager
        def connect(*args, **kwargs):
            yield self
        service = History(self.hub, opener=connect, executables={"antigravity": self.root / "agy.exe"})
        options = dict(self.args, source="antigravity")
        self.sessions[0]["title_digest"] = "title-a"
        self.sessions.append(dict(self.sessions[0], id="b", title="乙", title_digest="title-b"))
        for changed in (True, False):
            def sample(row, limit, before_read):
                before_read()
                self.assertEqual((row["id"], limit), ("a", 256))
                if row["revision"] == "r1":
                    self.sessions[0] = dict(row, revision="r2", updated="later")
                    if changed:
                        self.sessions[1] = dict(self.sessions[1], revision="new")
                    raise HubError("VERSION_CONFLICT", "时间变化")
                return dict(messages=[dict(role="user", text="合成样例")])
            self.read = sample
            self.sessions[0] = dict(self.sessions[0], revision="r1", updated="initial")
            if changed:
                with self.assertRaises(HubError):
                    service.grant(**options, desktop=True, confirm=True, profile=self.profile)
                self.assertFalse(service.enabled("codex"))
            else:
                result = service.grant(**options, desktop=True, confirm=True, profile=self.profile)
                self.assertTrue(result["fragments"])
                self.assertEqual(service.relay(**options)["status"], "choose")

    def test_desktop_mode_cannot_change_codex_source(self):
        with self.assertRaises(HubError) as conflict:
            self.service.grant(source="codex", reader="antigravity", workspace_path=str(self.project),
                               profile=self.profile, desktop=True, confirm=True)
        self.assertEqual(conflict.exception.code, "INVALID_ARGUMENT")
        self.assertFalse(self.service.enabled("antigravity"))

    def test_unbound_when_source_closes(self):
        self.service.grant(**self.args, profile=self.profile, confirm=True)
        before = self.reads
        @contextmanager
        def close(*args, **kwargs):
            with self.open(*args, **kwargs) as client:
                yield client
            if self.reads > before:
                self.hub.unbind_project(self.scope)
        self.service.opener = close
        self.assertNotIn("messages", self.service.relay(**self.args))

    def test_wave_a_binding_round_trip(self):
        self.service.grant(**self.args, profile=self.profile, confirm=True)
        before = self.reads
        self.hub.unbind_project(self.scope)
        other = self.hub.create_project("别的项目", str(self.project))["scope"]
        self.hub.unbind_project(other)
        self.hub.rebind_project(self.scope, None, str(self.project))
        self.assertEqual(self.service.relay(**self.args)["status"], "unavailable")
        self.assertEqual(before, self.reads)

    def test_wave_a_binding_changed_at_meta(self):
        self.service.grant(**self.args, profile=self.profile, confirm=True)
        original = self.hub.meta
        def change(**kwargs):
            self.hub.unbind_project(self.scope)
            return original(**kwargs)
        self.hub.meta = change
        result = self.service.relay(**self.args)
        self.assertNotIn("messages", result)
        self.assertEqual(result["status"], "unavailable")

    def test_ambiguous_choice_and_revocation_during_read(self):
        self.assertEqual(self.service.relay(**self.args)["status"], "unavailable")
        self.service.grant(**self.args, profile=self.profile, confirm=True)
        self.sessions.append(dict(self.sessions[0], id="b", title="乙"))
        before = self.reads
        self.assertEqual(self.service.relay(**self.args)["status"], "choose")
        self.assertEqual(self.reads, before)
        result = self.service.relay(**self.args, hint="甲")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["messages"][0]["role"], "user")
        self.assertEqual(self.hub.verify()["memories"], 0)
        self.after_read = lambda: self.service.revoke(**self.args)
        self.assertEqual(self.service.relay(**self.args, conversation="a")["status"], "unavailable")
        self.assertEqual(self.service.relay(**self.args)["status"], "unavailable")

    def test_account_and_project_conflicts_stop_before_raw_messages(self):
        self.service.grant(**self.args, profile=self.profile, confirm=True)
        before = self.reads
        self.account = "new"
        self.assertEqual(self.service.relay(**self.args)["status"], "unavailable")
        self.account = "first"
        (self.project / ".memhub.json").write_text('{"scope":"别的项目"}', encoding="utf-8")
        self.assertEqual(self.service.relay(**self.args)["status"], "project_conflict")
        self.assertEqual(self.reads, before)

    def test_first_grant_rechecks_project_between_listing_and_reading(self):
        def changed(limit):
            (self.project / ".memhub.json").write_text('{"scope":"另一个项目"}', encoding="utf-8")
            return self.sessions[:limit]

        self.recent = changed
        with self.assertRaises(HubError):
            self.service.grant(**self.args, profile=self.profile, confirm=True)
        self.assertEqual(self.reads, 0)
        self.assertFalse(self.service.enabled("codex"))

    def test_revoke_beats_older_grant_and_recreated_project_starts_closed(self):
        grant = dict(self.args, profile=self.profile, confirm=True)
        self.service.grant(**grant)
        self.after_read = lambda: self.service.revoke(**self.args)
        with self.assertRaises(HubError):
            self.service.grant(**grant)
        self.after_read = None
        self.assertEqual(self.service.relay(**self.args)["status"], "unavailable")
        self.service.grant(**grant)
        before = self.reads
        self.hub.remove_project(self.scope)
        self.hub.create_project(self.scope, str(self.project))
        self.assertEqual(self.service.relay(**self.args)["status"], "unavailable")
        self.assertEqual(self.reads, before)


class AutoRelayTests(HubCase):
    def setUp(self):
        super().setUp()
        from memhub.history import History
        self.workspace = self.root / "主目录"
        self.extra = self.root / "附加"
        self.workspace.mkdir()
        self.extra.mkdir()
        self.scope = self.hub.create_project("工程", str(self.workspace))["scope"]
        self.sessions = {"codex"}
        self.calls, self.samples = [], []
        self.instance = dict(codex="a", antigravity="b")
        self.history = History(self.hub, opener=self.open,
                               profiles={s: self.root for s in self.instance},
                               executables={s: self.root / (s + ".exe") for s in self.instance})

    @contextmanager
    def open(self, source, profile, workspace, **kwargs):
        self.assertEqual(workspace, self.workspace)
        self.calls.append(source)
        self.source = source
        yield self

    def recent(self, limit):
        return [dict(id="a", title="本次决定", cwd=str(self.workspace), updated="1", revision="a")
                ] if self.source in self.sessions else []

    def identity(self):
        return self.instance[self.source]

    def read(self, row, limit, before_read):
        before_read()
        self.samples.append((self.source, limit))
        if limit == 256:
            self.assertEqual(self.states()[self.source], "verifying")
        return dict(messages=[dict(role="user", text="测试")], truncated=False)

    def states(self):
        project, = self.history.status(scope=self.scope)["projects"]
        return {d["source"]: d["status"] for d in project["directions"]}

    def refresh(self, force=True):
        self.history.refresh(scope=self.scope, force=force)

    def test_console_refreshes_once_in_background_respecting_retry_and_revoke(self):
        import threading
        import time
        from unittest.mock import patch
        from memhub.web import make_server

        self.refresh()
        self.history.revoke(source="codex", reader="antigravity", workspace_path=str(self.workspace))
        self.sessions.add("antigravity")
        self.calls.clear()
        refresh = self.history.refresh
        owner = threading.get_ident()

        for delay, expected in [(0, []), (1800, ["antigravity"])]:
            done = threading.Event()
            runs = []

            def retry(*, scope, force=False):
                runs.append((scope, force, threading.get_ident() != owner))
                refresh(scope=scope, force=force)
                done.set()

            with patch("memhub.history.History", return_value=self.history), \
                    patch.object(self.history, "refresh", retry), \
                    patch("memhub.history.time", **{"time.return_value": time.time() + delay}), \
                    make_server(self.hub):
                self.assertTrue(done.wait(3))
            self.assertEqual(runs, [(self.scope, False, True)])
            self.assertEqual(self.calls, expected)
        self.assertEqual(self.states(), dict(codex="disabled", antigravity="enabled"))

    def test_primary_only_direction_backoff_identity_and_move(self):
        self.assertIs(self.history.status()["auto_grant"], True)
        self.hub.rebind_project(self.scope, None, str(self.extra))
        self.refresh()
        self.assertEqual(self.states(), dict(codex="enabled", antigravity="pending"))
        self.assertEqual(self.samples, [("codex", 256)])
        self.sessions.add("antigravity")
        self.refresh(False)
        self.assertEqual(self.calls.count("antigravity"), 1)
        self.refresh()
        self.assertEqual(self.states(), dict(codex="enabled", antigravity="enabled"))
        self.assertEqual(self.samples[-1], ("antigravity", 256))
        before = list(self.calls)
        self.assertEqual(self.history.relay(workspace_path=str(self.extra), agent="codex")["status"], "unavailable")
        self.assertEqual(self.calls, before)
        self.instance["codex"] = "new"
        args = dict(workspace_path=str(self.workspace), agent="antigravity")
        self.assertEqual(self.history.relay(**args)["status"], "unavailable")
        self.refresh(False)
        self.assertEqual(self.states(), dict(codex="suspended", antigravity="enabled"))
        moved = self.root / "新目录"
        moved.mkdir()
        self.hub.rebind_project(self.scope, str(self.workspace), str(moved))
        self.assertEqual(set(self.states().values()), {"suspended"})
        self.assertEqual(len(self.samples), 2)
        self.assertEqual(self.hub.meta(scope=self.scope)["kind_counts"]["fact"], 0)

    def test_explicit_off_survives_restart_and_project_denial_wins(self):
        from memhub.history import History
        self.history.configure(enabled=False)
        self.assertIs(History(self.hub).status()["auto_grant"], False)
        self.refresh()
        self.assertFalse(self.calls)
        self.history.configure(enabled=True)
        self.refresh()
        self.history.configure(scope=self.scope, enabled=False)
        self.history.configure(enabled=False)
        self.history.configure(enabled=True)
        self.calls.clear()
        self.refresh()
        self.assertFalse(self.calls)
        self.assertEqual(set(self.states().values()), {"disabled"})
        self.assertFalse(History(self.hub).enabled("antigravity"))
        self.assertEqual(self.history.relay(workspace_path=str(self.workspace), agent="antigravity")["status"],
                         "unavailable")

    def test_manual_revoke_and_concurrent_disable_beat_automatic_retry(self):
        self.refresh()
        self.history.revoke(source="codex", reader="antigravity", workspace_path=str(self.workspace))
        self.sessions.add("antigravity")
        def disable(limit):
            self.history.configure(scope=self.scope, enabled=False)
            return [dict(id="z", cwd=str(self.workspace))]
        self.recent = disable
        self.refresh()
        self.assertEqual(self.samples, [("codex", 256)])
        self.assertEqual(set(self.states().values()), {"disabled"})

    def test_isolated_cli_policy_and_probe(self):
        import json
        import subprocess
        from tests.common import ENTRY, FLAGS, PYTHON, ROOT, environment

        def run(*args):
            output = subprocess.check_output([PYTHON, *FLAGS, ENTRY, "--root", self.root, "--json", "history", *args],
                                             env=environment(self.root), cwd=ROOT)
            return json.loads(output)

        self.assertTrue(run("status")["auto_grant"])
        self.assertFalse(run("configure", "--no-enabled")["auto_grant"])
        self.assertTrue(run("configure", "--enabled")["auto_grant"])
        self.assertEqual(run("refresh", "--scope", self.scope)["projects"][0]["scope"], self.scope)
        self.assertEqual([s["status"] for s in run("probe").values()], ["missing", "missing"])

    def test_legacy_binding_never_becomes_primary(self):
        self.hub.local_state.update(primary_workspace={})
        self.hub.rebind_project(self.scope, None, str(self.extra))
        self.refresh()
        self.assertFalse(self.calls)
        self.assertIsNone(self.history.status()["projects"][0]["primary_workspace"])
        self.assertEqual(set(self.states().values()), {"disabled"})
