from memhub import patrols
from memhub.models import HubError
from tests.common import HubCase
from tests.test_archive_m1 import chat


class PatrolTests(HubCase):
    def test_cancelled_patrol_remains_due_on_next_tick(self):
        archive = self.hub.archive
        archive.authorize("workbuddy", True)
        archive.sync("workbuddy", rows=[chat("c")], account_sig="test")
        task = patrols.upsert_task(self.hub, name="取消重试", prompt="查错", enabled=True,
                                   action="readonly_alert")["task"]

        def cancel(*args, **kwargs):
            raise HubError("CANCELLED", "退出")

        patrols.manage(self.hub, "tick", executor=cancel)
        current = next(t for t in patrols.manage(self.hub, "list")["tasks"] if t["task_id"] == task["task_id"])
        self.assertEqual(current["last_run"], task["last_run"])
        self.assertEqual(len(patrols.manage(self.hub, "tick", executor=lambda *a, **k: "NONE")["logs"]), 1)
    def test_recheck_grant_and_quota_failure(self):
        archive = self.hub.archive
        archive.authorize("workbuddy", True)
        archive.sync("workbuddy", rows=[chat("c")], account_sig="test")
        task = patrols.upsert_task(self.hub, name="测试", prompt="查错", enabled=True,
                                   action="readonly_alert")["task"]

        def failed(*args, **options):
            raise HubError("QUOTA_ERROR", "探针失败 token=synthetic-private")

        patrols.manage(self.hub, "tick", executor=failed)
        current = patrols.manage(self.hub, "list")["tasks"][-1]
        self.assertEqual(current["runtime_state"], "quota_error")
        self.assertEqual(current["reason"], "探针失败 [已脱敏:密钥]")
        self.assertTrue(current["enabled"])
        self.assertIsNone(current["last_success"])

        def revoke(*args, **options):
            archive.authorize("workbuddy", False)
            return "已失效"

        result = patrols.manage(self.hub, "run", task_id=task["task_id"], executor=revoke)
        self.assertEqual(result["logs"][0]["reason"], "档案已变化")
        self.assertEqual(patrols.manage(self.hub, "list")["proposals"], [])

    def test_control_boundary(self):
        fields = dict(name="提醒", action="readonly_alert", prompt="找待办")
        for change in (dict(action="shell"), dict(command="x"), dict(interval_minutes=True),
                       dict(enabled=1), dict(platform="other"), dict(model="--shell")):
            with self.assertRaises(HubError):
                patrols.upsert_task(self.hub, **{**fields, **change})
        task = patrols.upsert_task(self.hub, **fields)["task"]
        key = task["task_id"]
        for change in (dict(prompt="覆盖"), dict(action="title_normalize"), dict(interval_minutes=0)):
            with self.assertRaises(HubError):
                patrols.manage(self.hub, "configure", task_id=key, changes=change)
        result = patrols.manage(self.hub, "configure", task_id=key,
                                changes=dict(enabled=True, platform="codex", interval_minutes=2))
        self.assertEqual(result["tasks"][1]["prompt"], "找待办")
        self.assertTrue((self.hub.root / "data/steward/custom_patrols.json").exists())
        patrols.manage(self.hub, "delete", task_id=key)
        self.assertEqual([t["action"] for t in patrols.manage(self.hub, "list")["tasks"]], ["title_normalize"])

    def test_actions(self):
        archive = self.hub.archive
        archive.authorize("workbuddy", True)
        archive.sync("workbuddy", rows=[chat("c", "测试")], account_sig="test")
        args = []

        def execute(hub, prompt, **options):
            args.append((prompt, options))
            return "待确认"

        for action in ("readonly_alert", "tag_or_summary"):
            patrols.upsert_task(self.hub, action=action, name="测试", prompt="检查待办", enabled=True)
        logs = patrols.manage(self.hub, "tick", executor=execute)["logs"]
        self.assertEqual([r["status"] for r in logs], ["ok", "ok"], logs)
        self.assertEqual(patrols.manage(self.hub, "tick", executor=execute)["logs"], [])
        self.assertEqual(len(args), 2)
        self.assertIsNone(args[0][1]["platform"])
        self.assertIn("检查待办", args[0][0])
        self.assertEqual(patrols.manage(self.hub, "list")["proposals"][0]["text"], "待确认")
        with archive._read() as db:
            self.assertEqual(db.execute("SELECT summary FROM patrol_summaries").fetchone()[0], "待确认")
        patrols.manage(self.hub, "run", task_id="title_default", executor=execute)
        self.assertRegex(archive.recent_chats()["items"][0]["title"], r"^\d{4}\.")
        self.assertEqual(len(patrols.manage(self.hub, "logs")["logs"]), 3)

    def test_dismiss_one_readonly_alert_preserves_task_logs_and_seen(self):
        archive = self.hub.archive
        archive.authorize("workbuddy", True)
        archive.sync("workbuddy", rows=[chat("c", "巡查对象")], account_sig="test")
        for name in ("任务甲", "任务乙"):
            patrols.upsert_task(self.hub, action="readonly_alert", name=name, prompt="发现问题时提醒", enabled=True)
        execute = lambda *args, **kwargs: "核查未完成事项"
        patrols.manage(self.hub, "tick", executor=execute)
        first, second = patrols.manage(self.hub, "list")["proposals"]
        self.assertEqual((first["title"], first["task_name"], first["text"]), ("巡查对象", "任务甲", "核查未完成事项"))
        receipt = patrols.manage(self.hub, "dismiss", entry_id=first["entry_id"])
        self.assertEqual(receipt, dict(dismissed=True, proposals=[second]))
        self.assertEqual(patrols.manage(self.hub, "dismiss", entry_id=first["entry_id"]),
                         dict(dismissed=False, proposals=[second]))
        self.assertEqual(patrols.manage(self.hub, "list")["proposals"], [second])
        self.assertEqual(len(patrols.manage(self.hub, "logs")["logs"]), 2)
