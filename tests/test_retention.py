"""仅在同一项目隔离夹具内演练快照分级、撤销与到期回收。"""
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from memhub import models
from memhub.cloud import Cloud
from memhub.models import HubError
from memhub.service import Service
from tests.common import HubCase


class RetentionTests(HubCase):
    def setUp(self):
        super().setUp()
        self.directory = self.root / "模拟云盘"
        self.a = Cloud(self.hub)
        self.a.config(self.directory)
        self.at = datetime.now(UTC) + timedelta(minutes=1)

    def test_preview_tiers_are_per_device_and_write_nothing(self):
        from memhub.retention import run

        # 第一份、首周和上月代表、最近 7 份均需留存；重叠项只占一份。
        start = datetime(2026, 12, 15, 12, tzinfo=UTC)
        ids = []
        for days in (50, 32, 9, 8, 7, 6, 5, 4, 3, 2, 1, 0):
            stamp = (start - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            with patch("memhub.cloud.now", return_value=stamp):
                ids.append(self.a.push()["snapshot_id"])
        before = set(self.directory.rglob("*"))
        preview = run(self.a, at=start)
        self.assertEqual(before, set(self.directory.rglob("*")))
        self.assertIn(ids[3], preview["candidates"])
        for index in (0, 1, 2, -1, -7):
            self.assertIn(ids[index], preview["protected"])

    def prepare(self):
        from memhub import cloud_devices, retention

        self.b = Cloud(Service(self.root / "另一台"))
        self.b.config(self.directory)
        self.hub.record("global", "fact", "隔离样例", "不进整理记录")
        self.ids = [self.a.push()["snapshot_id"] for _ in range(10)]
        self.b.pull()
        for device in (self.a, self.b):
            state = device.state.read_readonly()
            cloud_devices.register(self.directory, state["device_id"], cloud_devices.dependencies(state))
        retention.run(self.a, "configure", confirm=True, at=self.at)
        batch = retention.run(self.a, "scan", confirm=True, at=self.at)
        self.assertEqual(set(batch["marks"]), set(self.ids[1:3]))
        self.due = self.at + timedelta(days=31)
        return batch

    def test_grace_undo_offline_ack_and_interrupted_delete(self):
        from memhub.cloud_history import history
        from memhub.retention import reclaimed, run

        batch = self.prepare()
        first, second = self.ids[1:3]
        tomorrow = self.at + timedelta(days=1)
        same = run(self.a, "scan", confirm=True, at=tomorrow)
        self.assertEqual(same["marks"], batch["marks"])
        self.assertEqual(same["batch_id"], batch["batch_id"])
        run(self.a, "undo", snapshot_id=first, confirm=True, at=tomorrow)
        scan = run(self.a, "scan", confirm=True, at=tomorrow)
        self.assertEqual(scan["marks"][second], batch["marks"][second])
        self.assertIn(first, scan["protected"])
        due = self.due

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return due

        with patch("memhub.retention.datetime", Clock):
            idle = self.a.auto_push(idle_seconds=700)
        self.assertFalse(idle["pushed"])
        self.assertEqual(idle["retention"]["due"], [second])
        key = scan["batch_id"]
        opts = dict(confirm=True, batch_id=key, at=self.due)
        packages = self.directory / "snapshots"
        run(self.a, "ack", **opts)
        with self.assertRaises(HubError):
            run(self.a, "collect", **opts)
        self.assertTrue((packages / (second + ".zip")).is_file())
        run(self.b, "ack", **opts)

        def stop(point):
            if point == "retention_deleted":
                raise RuntimeError("包体回收后中断")

        with patch.object(models, "fault_hook", stop), self.assertRaisesRegex(RuntimeError, "中断"):
            run(self.a, "collect", **opts)
        run(self.a, "collect", **opts)
        self.assertEqual(set(reclaimed(self.directory)), {second})
        self.assertEqual([row["snapshot_id"] for row in history(self.a)["items"] if row["reclaimed"]], [second])
        self.assertFalse((packages / (second + ".zip")).exists())
        self.assertTrue((packages / (first + ".zip")).exists())
        self.assertEqual(len(list(packages.glob("*.manifest.json"))), len(self.ids))
        self.assertEqual(self.hub.verify()["versions"], 1)
        self.assertNotIn("不进整理记录", (self.directory / "retention/state.json").read_text("utf-8"))

    def test_new_dependency_and_damaged_recovery_point_block_deletion(self):
        from memhub import cloud_devices, retention

        batch = self.prepare()
        opts = dict(confirm=True, batch_id=batch["batch_id"], at=self.due)
        first, second = sorted(batch["marks"])
        for device in (self.a, self.b):
            retention.run(device, "ack", **opts)

        def new_reference(point):
            if point == "retention_prepared":
                cloud_devices.register(self.directory, self.b.hub.device_id, [first])

        with patch.object(models, "fault_hook", new_reference), self.assertRaises(HubError):
            retention.run(self.a, "collect", **opts)
        self.assertFalse(retention.reclaimed(self.directory))
        self.b.state.update(base_snapshot_id=first)
        current = retention.run(self.a, "scan", confirm=True, at=self.due)
        self.assertIn(first, current["protected"])
        self.assertNotEqual(current["batch_id"], batch["batch_id"])
        opts["batch_id"] = current["batch_id"]
        for device in (self.a, self.b):
            retention.run(device, "ack", **opts)
        folder = self.directory / "snapshots"
        (folder / (self.ids[-1] + ".zip")).write_bytes(b"incomplete")
        with self.assertRaises(HubError):
            retention.run(self.a, "collect", **opts)
        for key in (first, second):
            self.assertTrue((folder / (key + ".zip")).is_file())

    def test_normal_mode_collect_can_only_preview(self):
        from memhub.config import Runtime
        from memhub.retention import run

        batch = self.prepare()
        other = Cloud(Service(Runtime(self.root / "模拟安装", self.root / "独立用户")))
        other.config(self.directory)
        before = {p: p.stat().st_mtime_ns for p in self.directory.rglob("*")}
        report = run(other, "collect", confirm=True, batch_id=batch["batch_id"])
        self.assertEqual(report["status"], "preview")
        self.assertFalse(report["deletion_enabled"])
        self.assertEqual({p: p.stat().st_mtime_ns for p in self.directory.rglob("*")}, before)
