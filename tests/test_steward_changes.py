"""手动整理。所有配置和受检内容均为本次独立用户根中的样例。"""
from contextlib import closing
import json
import sqlite3
import subprocess
from unittest.mock import patch

from memhub import models
from memhub.models import HubError
from memhub.service import Service
from tests.common import ENTRY, FLAGS, PYTHON, HubCase, environment


class StewardChanges(HubCase):
    def test_save_state_retries_windows_sharing_violations_with_same_temp(self):
        from memhub import coordination

        path = self.root / "groups.json"
        coordination.save_state(path, {"previous": True})
        replace = coordination.os.replace
        transient = [PermissionError(13, "access denied", str(path), 5),
                     PermissionError(13, "sharing violation", str(path), 32)]
        attempts = []

        def replace_when_available(temp, target):
            attempts.append(temp)
            self.assertEqual(coordination.read_state(path), {"previous": True})
            if transient:
                raise transient.pop(0)
            replace(temp, target)

        with patch.object(coordination.os, "replace", side_effect=replace_when_available):
            coordination.save_state(path, {"updated": True})
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(set(attempts)), 1)
        self.assertEqual(coordination.read_state(path), {"updated": True})
        self.assertFalse(list(self.root.glob(".*.tmp")))

    def test_save_state_exhausts_backoff_and_preserves_old_state(self):
        from memhub import coordination

        path = self.root / "groups.json"
        coordination.save_state(path, {"previous": True})
        for error, count in ((PermissionError(13, "sharing violation", str(path), 32), 6),
                             (PermissionError(13, "other OS error"), 1)):
            with self.subTest(error=error), patch.object(coordination.os, "replace", side_effect=error) as replace, \
                    patch.object(coordination.time, "sleep") as pause:
                with self.assertRaises(PermissionError) as raised:
                    coordination.save_state(path, {"updated": True})
                self.assertIs(raised.exception, error)
                self.assertEqual(replace.call_count, count)
                self.assertEqual(pause.call_count, count - 1)
                self.assertEqual(coordination.read_state(path), {"previous": True})
                self.assertFalse(list(self.root.glob(".*.tmp")))

    def run_as(self, action, *, host="codex", **options):
        from memhub.steward import run

        return run(self.hub, action, host=host, **options)

    def configure(self):
        self.run_as("configure", scopes=["项目", "global"], confirm=True)

    def test_project_ideas_are_not_regular_patrol_items(self):
        scope = self.hub.create_project("潮汐")["scope"]
        self.hub.idea_save("能否用潮位变化预测盐度？", scope=scope)
        self.run_as("configure", scopes=[scope], confirm=True)
        self.assertEqual(self.run_as("check")["items"], [])
        patrol = self.run_as("patrol", confirm=True)
        self.assertEqual(patrol["checks"], {})
        self.assertEqual(patrol["recent"], [])

    def keep(self, page):
        choices = [dict(mid=item["mid"], action="keep") for item in page["items"]]
        return self.run_as("apply", review_id=page["review_id"], items=choices, confirm=True)

    def test_device_scopes_metadata_and_no_change(self):
        self.assertEqual(self.run_as("check")["status"], "disabled")
        self.hub.record("其他", "fact", "范围外", "无权")
        item = self.hub.record("项目", "decision", "结论", "模拟证据", slot="结论")
        self.configure()
        page = self.run_as("check")
        self.assertEqual([r["mid"] for r in page["items"]], [item["mid"]])
        with self.assertRaises(HubError):
            self.run_as("check", host="antigravity")
        self.keep(page)
        self.assertEqual(self.run_as("check")["status"], "unchanged")
        self.hub.set_visibility(item["mid"], "private")
        page = self.run_as("check")
        self.assertIn("metadata", page["items"][0]["changes"])
        self.assertNotIn("模拟证据", json.dumps(page, ensure_ascii=False))
        self.keep(page)
        self.hub.set_archived(item["mid"], True)
        self.assertIn("archived", self.run_as("check")["items"][0]["changes"])

    def test_stale_metadata_blocks_both_writes_without_a_new_revision(self):
        task = self.hub.handoff("项目", "探索", "方向", "待验证")
        expected = self.hub.timeline(mid=task["mid"])["items"][0]["meta_revision"]
        self.hub.set_pinned(task["mid"], True)
        for method, args in ((self.hub.supersede, dict(body="更新")), (self.hub.archive_memory, dict(archived=True))):
            with self.assertRaises(HubError) as err:
                method(task["mid"], expected_vuid=task["vuid"], expected_meta=expected, **args)
            self.assertEqual(err.exception.code, "VERSION_CONFLICT")
        self.assertEqual(self.hub.verify()["versions"], 1)

    def test_scope_round_trip_keeps_manual_review_progress_and_rejects_old_token(self):
        self.run_as("configure", scopes=["A", "B"], confirm=True)
        a = self.hub.record("A", "fact", "甲", "初始")
        self.hub.record("B", "fact", "乙", "初始")
        self.keep(self.run_as("check"))
        a = self.hub.supersede(a["mid"], body="甲已更新", expected_vuid=a["vuid"], reason="测试")
        old = self.run_as("check")
        c = self.hub.record("C", "fact", "丙", "初始")
        self.run_as("configure", scopes=["B", "C"], confirm=True)
        with self.assertRaises(HubError) as stale:
            self.keep(old)
        self.assertEqual(stale.exception.code, "VERSION_CONFLICT")
        page = self.run_as("check")
        self.assertEqual([r["mid"] for r in page["items"]], [c["mid"]])
        self.keep(page)
        self.run_as("configure", scopes=["A", "B"], confirm=True)
        page = self.run_as("check")
        self.assertEqual([(r["mid"], r["changes"]) for r in page["items"]], [(a["mid"], ["version"])])
        self.keep(page)
        self.run_as("disable", confirm=True)
        self.assertEqual(self.run_as("status")["scopes"], ["A", "B"])
        self.run_as("configure", scopes=["A", "B"], confirm=True)
        self.assertEqual(self.run_as("check")["status"], "unchanged")

    def test_interrupted_correction_and_archive_resume_without_rewriting_or_reminders(self):
        fact = self.hub.record("项目", "fact", "假设", "未核实")
        task = self.hub.handoff("项目", "试验", "验证结论", "停点")
        self.configure()
        page = self.run_as("check")
        options = dict(review_id=page["review_id"], items=[
            dict(mid=fact["mid"], action="correct", body="实测反例，结论仅适用于单一格式", reason="记录第 2 行"),
            dict(mid=task["mid"], action="archive", reason="用户确认完成")])
        with self.assertRaises(HubError):
            self.run_as("apply", **options)
        self.assertEqual(self.hub.verify()["versions"], 2)

        def stop(point):
            if point == "committed":
                raise RuntimeError("提交后未收到回执")

        with patch.object(models, "fault_hook", stop), self.assertRaisesRegex(RuntimeError, "未收到回执"):
            self.run_as("apply", confirm=True, **options)
        self.hub = Service(self.root)
        resumed = self.run_as("check")
        self.assertEqual((resumed["status"], len(resumed["items"])), ("pending", 1))
        self.run_as("apply", confirm=True, **options)
        self.run_as("apply", confirm=True, **options)
        self.assertEqual(self.run_as("check")["status"], "unchanged")
        self.assertEqual(self.hub.verify()["versions"], 4)
        self.assertTrue(self.hub.timeline(mid=task["mid"])["items"][0]["archived_at"])
        rows = self.hub.timeline(mid=fact["mid"])["items"]
        self.assertEqual([r["body"] for r in rows], [options["items"][0]["body"], "未核实"])
        self.assertNotIn("实测反例", (self.root / "data/steward.json").read_text("utf-8"))

    def test_cli_rechecks_scope_and_registration_before_applying(self):
        from memhub import platforms

        def cli(*args):
            result = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, "--json", "steward", *args,
                                     "--host", "codex"], cwd=self.root, env=environment(self.root), timeout=20,
                                    capture_output=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        entry = self.hub.record("项目", "fact", "讨论", "暂搁，不催办")
        cli("configure", "--scope", "项目", "--confirm")
        hourly = cli("policy", "--interval-hours", "6", "--confirm")
        self.assertEqual(hourly["policy"]["interval_hours"], 6)
        legacy = cli("policy", "--interval-days", "5", "--confirm")
        self.assertEqual(legacy["policy"]["interval_hours"], 120)
        page = cli("check", "--limit", "1")
        cli("apply", "--items", json.dumps([dict(mid=entry["mid"], action="keep")]),
            "--review-id", page["review_id"], "--confirm")
        self.hub.merge_scope("项目", "其他")
        item, = cli("check")["items"]
        self.assertEqual(item["changes"], ["removed"])
        self.assertNotIn("excerpt", item)
        platforms.save_platform(dict(id="codex", agent="another"), root=self.root)
        with self.assertRaises(HubError):
            self.run_as("check")
        cli("disable", "--confirm")
        self.assertEqual(cli("check")["status"], "disabled")
        self.assertEqual(self.hub.verify()["versions"], 1)

class FakePatrol:
    headless = True

    def __init__(self, quota=90):
        self.quota = quota
        self.calls = []
        self.actions = {}

    def health(self):
        return {"remaining": self.quota, "idle_minutes": 60}

    def execute(self, level, items):
        self.calls.append((level, items))
        return [dict(mid=i["mid"], **self.actions[i["mid"]]) for i in items if i["mid"] in self.actions]


class PatrolTests(HubCase):
    def setUp(self):
        super().setUp()
        self.fake = FakePatrol()
        self.op("configure", scopes=["项目"], policy=dict(enabled=True, models=True, cooldown_minutes=0))

    def op(self, action="patrol", **kw):
        from memhub.steward import run
        return run(self.hub, action, host="codex", confirm=True, executor=self.fake, **kw)

    def test_scope_round_trip_keeps_patrol_progress_and_blocks_outbound_proposal(self):
        from memhub.coordination import save_state
        from memhub.steward import _hash, _rows, _stamp, configure_groups

        configure_groups(self.hub, models={"L3": {"enabled": True}})
        self.op("configure", scopes=["C"])
        old_c = self.hub.record("C", "fact", "丙原有", "以前已巡检")
        self.op()
        self.op("configure", scopes=["A", "B"])
        a = self.hub.record("A", "preference", "甲可编辑", "初始", slot="甲")
        still = self.hub.record("A", "fact", "甲保留", "无需重复")
        b = self.hub.record("B", "fact", "乙原有", "只处理一次")
        expired = self.hub.record("B", "fact", "乙到期", "本机归档", expires_at="2020-01-01T00:00:00Z")
        self.fake.actions[a["mid"]] = dict(action="level", constraint_level="core")
        first = self.op()
        card, = first["proposals"]
        self.assertEqual(first["recent"][0]["mid"], expired["mid"])
        self.fake.calls.clear()
        self.fake.actions.clear()
        path = self.root / "data/steward.json"
        state = json.loads(path.read_text("utf-8"))
        before = state["patrol"]
        # 老版本即使按分组发送了 B，也可能用旧策略中的 False 保存指纹。
        before["seen"][b["mid"]] = _hash([_stamp(_rows(self.hub, state)[b["mid"]]),
                                          before["checks"][b["mid"]], False])
        save_state(path, state)

        self.op("configure", scopes=["B", "C"])
        next_state = json.loads(path.read_text("utf-8"))["patrol"]
        for key in ("seen", "checks", "recent"):
            self.assertEqual(next_state[key], before[key])
        self.assertEqual(next_state["proposals"][0]["id"], card["id"])
        for action in ("accept", "refine"):
            with self.assertRaises(HubError) as error:
                self.op(action, entry_id=card["id"], proposal_rev=card["proposal_rev"])
            self.assertEqual(error.exception.code, "VERSION_CONFLICT")
        self.assertEqual(self.fake.calls, [])

        self.hub.supersede(a["mid"], body="移出期间更新", reason="测试", expected_vuid=a["vuid"])
        c = self.hub.record("C", "fact", "丙新增", "刚加入")
        self.assertEqual(self.op()["proposals"], [])
        self.op("configure", scopes=["A", "B"])
        with self.assertRaises(HubError):
            self.op("refine", entry_id=card["id"])
        self.op()
        self.assertEqual([(level, [item["mid"] for item in items]) for level, items in self.fake.calls],
                         [("L2", [c["mid"]]), ("L2", [a["mid"]])])
        stored = json.loads(path.read_text("utf-8"))["patrol"]
        self.assertTrue({a["mid"], still["mid"], b["mid"], old_c["mid"], c["mid"]} <= stored["seen"].keys())
        self.assertEqual(stored["recent"], first["recent"])

    def test_l1_expiry_evidence_and_undo(self):
        past = "2020-01-01T00:00:00Z"
        old = self.hub.record("项目", "fact", "临时", "到时归档", expires_at=past)
        due = self.hub.record("项目", "fact", "核对", "本机", review_after=past,
                              visibility="private", evidence=[dict(kind="file", ref="missing")])
        report = self.op()
        self.assertFalse(self.fake.calls)
        self.assertEqual(report["checks"][due["mid"]]["evidence"], ["UNVERIFIABLE"])
        self.assertTrue(report["checks"][due["mid"]]["due"])
        entry = report["recent"][0]
        self.assertEqual(entry["mid"], old["mid"])
        self.op("undo", entry_id=entry["id"])
        self.op()
        self.assertFalse(self.hub.browse(scope="项目", status="archived")["items"])

    def test_cli_rechecks_batch_after_queue_and_probes(self):
        from memhub.steward import _Codex
        self.fake = _Codex(self.hub, dict(light_model="", strong_model=""))
        self.hub.record("项目", "fact", "保留", "第一项")
        for change in ("private", "archive", "edit", "project"):
            item = self.hub.record("项目", "fact", change, "本次变更 " + change)

            def probe(*args):
                if change == "private":
                    self.hub.set_visibility(item["mid"], "private")
                elif change == "archive":
                    self.hub.archive_memory(item["mid"], True, expected_vuid=item["vuid"])
                elif change == "edit":
                    self.hub.supersede(item["mid"], body="已修改", expected_vuid=item["vuid"])
                else:
                    self.hub.archive_project("项目")
                return []

            with (self.subTest(change=change),
                  patch.object(self.fake, "health", return_value=dict(remaining=80, idle_minutes=60)),
                  patch.object(self.fake.adapter, "discover_binary", return_value="mock"),
                  patch.object(self.fake.adapter, "_probe", return_value=dict(ok=True)),
                  patch("memhub.roundtable.adapters._mcp_overrides", side_effect=probe) as checked,
                  patch("memhub.roundtable.adapters._execute", return_value=(1, "", "")) as send):
                with self.assertRaises(HubError) as error:
                    self.op()
                checked.assert_called_once()
                self.assertFalse(send.called)
                self.assertEqual(error.exception.code, "VERSION_CONFLICT")

    def test_l2_merge_draft_and_proposal(self):
        a = self.hub.record("项目", "fact", "原件", "完全相同")
        b = self.hub.record("项目", "fact", "原件", "完全相同", force=True)
        c = self.hub.record("项目", "decision", "选择", "旧路线", slot="路线", constraint_level="redline")
        self.fake.actions = {a["mid"]: dict(action="draft", body="导航草稿"),
                             b["mid"]: dict(action="merge", target=a["mid"]),
                             c["mid"]: dict(action="correct", body="新路线")}
        result = self.op()
        delivered = {i["mid"]: i for i in self.fake.calls[0][1]}
        self.assertEqual(delivered[b["mid"]]["duplicate_of"], a["mid"])
        self.assertEqual({i["action"] for i in result["recent"]}, {"merge", "draft"})
        draft = next(i for i in result["recent"] if i["action"] == "draft")
        saved = self.hub.timeline(mid=draft["mid"])["items"][0]
        self.assertEqual((saved["body"], saved["visibility"]), ("导航草稿", "private"))
        self.assertEqual(len(result["proposals"]), 1)
        self.op()
        self.assertEqual(len(self.fake.calls), 1)
        proposal = result["proposals"][0]
        accepted = self.op("accept", entry_id=proposal["id"], proposal_rev=proposal["proposal_rev"])
        self.assertEqual(accepted["recent"][0]["mid"], c["mid"])
        self.op("undo", entry_id=accepted["recent"][0]["id"])
        self.op("undo", entry_id=draft["id"])
        self.assertTrue(self.hub.timeline(mid=draft["mid"])["items"][0]["archived_at"])
        with self.hub.db.read_strict() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT body FROM version WHERE mid=? ORDER BY rev",
                                                       (c["mid"],))], ["旧路线", "新路线", "旧路线"])

    def test_quota_cycle_and_subjective_guard(self):
        self.op("policy", policy=dict(auto_upgrade=True))
        for idx in range(2):
            item = self.hub.record("项目", "preference", "偏好", str(idx), slot=str(idx))
            self.fake.actions[item["mid"]] = dict(action="level", constraint_level="core")
            self.fake.quota = 5
            self.assertEqual(self.op()["status"], "backoff")
            self.fake.quota = 80
            report = self.op()
        self.assertEqual([x[0] for x in self.fake.calls], ["L2", "L3", "L2"])
        self.assertEqual(len(report["proposals"]), 2)
        self.assertFalse(report["recent"])
        self.op("ignore", entry_id=report["proposals"][0]["id"])
        self.assertEqual(len(self.op("status")["proposals"]), 1)


    def test_health_rechecked_and_stale_card_cannot_write(self):
        self.op("policy", policy=dict(auto_upgrade=True))
        a = self.hub.record("项目", "fact", "复查", "尚有效")
        self.fake.actions[a["mid"]] = dict(action="correct", body="建议")
        with patch.object(self.fake, "health", side_effect=[dict(remaining=80, idle_minutes=60),
                                                           dict(remaining=None, idle_minutes=60)]):
            card, = self.op()["proposals"]
        self.assertEqual([x[0] for x in self.fake.calls], ["L2"])
        self.hub.supersede(a["mid"], expected_vuid=a["vuid"], body="手动修复")
        for action in ("accept", "refine"):
            with self.assertRaises(HubError) as caught:
                self.op(action, entry_id=card["id"], proposal_rev=card["proposal_rev"])
            self.assertEqual(caught.exception.code, "VERSION_CONFLICT")

    def test_missing_idle_signal_backs_off_but_l1_still_runs(self):
        old = self.hub.record("项目", "fact", "到期", "本地处理", expires_at="2020-01-01T00:00:00Z")
        self.hub.record("项目", "fact", "本次模型候选", "暂缓发送")
        with patch.object(self.fake, "health", return_value=dict(remaining=90)):
            report = self.op("idle")
        self.assertEqual(report["recent"][0]["mid"], old["mid"])
        self.assertEqual(report["status"], "backoff")
        self.assertFalse(self.fake.calls)
        self.assertEqual(self.op()["status"], "processed")

    def test_codex_health_reads_only_verified_host_turn_times(self):
        from memhub.steward import _Codex
        runner = _Codex(self.hub, dict(light_model="", strong_model=""))
        path = self.root / "thread_history_1.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE thread_turns(status TEXT, started_at INTEGER, completed_at INTEGER)")
            db.execute("INSERT INTO thread_turns VALUES('completed', 100, 400)")
        with (patch.object(runner.adapter, "discover_binary", return_value="mock"),
              patch("memhub.model_catalog.codex_quota", return_value=dict(remaining=90)),
              patch("memhub.steward.now", return_value="1970-01-01T00:16:40Z")):
            self.assertIsNone(runner.health().get("idle_minutes"))
            with patch("memhub.history_sources.default_profile", return_value=self.root):
                self.assertEqual(runner.health().get("idle_minutes"), 10)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("INSERT INTO thread_turns VALUES('inProgress', 500, NULL)")
                self.assertEqual(runner.health()["idle_minutes"], 0.0)
                with patch("memhub.steward.now", return_value="1970-01-01T03:00:00Z"):
                    self.assertAlmostEqual(runner.health()["idle_minutes"], (10800 - 400) / 60)
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute("DELETE FROM thread_turns WHERE status='completed'")
                    self.assertGreaterEqual(runner.health()["idle_minutes"], 1440)

    def test_idle_respects_recent_host_turn(self):
        self.hub.record("项目", "fact", "巡检", "内容")
        self.op("policy", policy=dict(cooldown_minutes=30))
        with patch("memhub.steward.now", return_value="2099-01-01T00:00:00Z"), \
                patch.object(self.fake, "health", return_value=dict(remaining=28, idle_minutes=1)):
            self.assertIn("29", self.op("idle")["reason"])
        self.assertFalse(self.fake.calls)

    def test_patrol_quota(self):
        self.hub.record("项目", "fact", "巡检", "内容")
        self.op("policy", policy=dict(cooldown_minutes=30, min_remaining=10))
        with patch.object(self.fake, "health", return_value=dict(remaining=5, idle_minutes=1)):
            report = self.op()
            self.assertIn("5%", report["reason"])
            self.assertIn("10%", report["reason"])
        with patch.object(self.fake, "health", return_value=dict(remaining=None)):
            self.assertIn("额度查询失败", self.op()["reason"])
        self.assertFalse(self.fake.calls)
        with patch.object(self.fake, "health", return_value=dict(remaining=28, idle_minutes=1)):
            self.assertEqual(self.op()["status"], "processed")
        self.assertEqual(len(self.fake.calls), 1)

    def test_hourly_policy_legacy_conversion_and_idle_deadline(self):
        path = self.root / "data/steward.json"
        saved = json.loads(path.read_text("utf-8"))
        saved["policy"] = dict(enabled=True, interval_days=5)
        path.write_text(json.dumps(saved), encoding="utf-8")
        self.assertEqual(self.op("status")["policy"]["interval_hours"], 120)
        self.assertEqual(self.op("policy", policy=dict(interval_days=3))["policy"]["interval_hours"], 72)
        for value in (0, -1, 169, True, 1.5, "6", None):
            with self.subTest(value=value), self.assertRaises(HubError) as caught:
                self.op("policy", policy=dict(interval_hours=value))
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(self.op("policy", policy=dict(interval_hours=168))["policy"]["interval_days"], 7)
        self.op("policy", policy=dict(interval_hours=1))
        with patch("memhub.steward.now", return_value="2026-12-20T00:00:00Z") as clock:
            self.assertEqual(self.op("idle")["status"], "unchanged")
            clock.return_value = "2026-12-20T00:59:59Z"
            self.assertEqual(self.op("idle")["status"], "waiting")
            clock.return_value = "2026-12-20T01:00:00Z"
            self.assertEqual(self.op("idle")["status"], "unchanged")
        self.assertFalse(self.fake.calls)

    def test_period_limit_cooldown_and_review_undo(self):
        for days in (2, 8, True):
            with self.assertRaises(HubError):
                self.op("policy", policy=dict(interval_days=days))
        self.op("policy", policy=dict(interval_days=3, cooldown_minutes=5))
        for i in range(21):
            a = self.hub.record("项目", "fact", "记录", f"实际内容 {i}", force=True, sync=False)
            self.fake.actions[a["mid"]] = dict(action="review")
        self.assertEqual(self.op("idle")["status"], "cooldown")
        self.assertFalse(self.fake.calls)
        batch = self.op()
        self.assertEqual(len(batch["recent"]), 20)
        self.op()
        self.assertEqual([len(items) for _, items in self.fake.calls], [20, 1])
        marked = batch["recent"][0]
        self.assertTrue(self.op("undo", entry_id=marked["id"])["recent"][1]["undone"])
        with self.hub.db.read_strict() as db:
            self.assertIsNone(db.execute("SELECT review_after FROM current_version WHERE mid=?",
                                         (marked["mid"],)).fetchone()[0])

    def test_independent_head_verification_and_rollback(self):
        workspace = self.root / "repo"
        workspace.mkdir()
        def git(*args):
            return subprocess.run(["git", *args], cwd=workspace, env=environment(self.root),
                                  check=True, capture_output=True, text=True).stdout.strip()
        git("init")
        def commit():
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "test")
            return git("rev-parse", "HEAD")
        old = commit()
        self.hub.local_state.record_scope_binding(str(workspace), "项目")
        item = self.hub.record("项目", "fact", "HEAD", old, evidence=[dict(kind="git", ref="HEAD", digest=old)])
        self.op("policy", policy=dict(auto_upgrade=True))
        new = commit()
        self.fake.actions[item["mid"]] = dict(action="git")
        report = self.op()
        self.assertEqual(report["proposals"], [])
        entry = report["recent"][0]
        self.assertEqual(entry["level"], "L3")
        self.assertEqual(self.hub.timeline(mid=item["mid"])["items"][0]["body"], new)
        self.op("undo", entry_id=entry["id"])
        self.assertEqual(self.hub.timeline(mid=item["mid"])["items"][0]["body"], old)


    def test_lost_reply_recovers_recent_and_cli_status(self):
        old = self.hub.record("项目", "fact", "暂存", "样本", expires_at="2020-01-01T00:00:00Z")
        def stop(point):
            if point == "committed":
                raise RuntimeError("lost reply")
        with patch.object(models, "fault_hook", stop), self.assertRaisesRegex(RuntimeError, "lost reply"):
            self.op()
        self.hub = Service(self.root)
        entry, = self.op()["recent"]
        self.assertEqual(entry["mid"], old["mid"])
        self.op("undo", entry_id=entry["id"])
        self.assertEqual(self.hub.verify()["versions"], 3)
        cli = subprocess.run([PYTHON, *FLAGS, ENTRY, "--root", self.root, "--json", "steward", "status",
                              "--host", "codex"], cwd=self.root, env=environment(self.root), timeout=20,
                             capture_output=True, encoding="utf-8")
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertTrue(json.loads(cli.stdout)["recent"][0]["undone"])


    def test_headless_quota_windows_and_untrusted_runner(self):
        from memhub.steward import _Codex
        runner = _Codex(self.hub, dict(light_model="lite", strong_model="strong"))
        windows = dict(primary=dict(usedPercent=10), secondary=dict(usedPercent=95))
        with (patch.object(runner.adapter, "discover_binary", return_value="mock"),
              patch("memhub.history_sources.default_profile", return_value=self.root),
              patch("memhub.history_sources.open_source") as source):
            source.return_value.__enter__.return_value.rate_limits.return_value = dict(rateLimits=windows)
            self.assertEqual(runner.health()["remaining"], 5)
            windows["rateLimitReachedType"] = "blocked"
            self.assertTrue(runner.health()["limited"])
            windows.pop("rateLimitReachedType")
            windows["secondary"]["usedPercent"] = "95"
            self.assertIn("余额字段无效", runner.health()["reason"])
        self.hub.record("项目", "fact", "临时数据", "不发出")
        self.fake.headless = False
        self.assertIn("无头执行器", self.op()["reason"])
        self.assertFalse(self.fake.calls)
