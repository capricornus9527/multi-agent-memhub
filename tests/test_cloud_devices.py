"""隔离模拟同步目录。参与确认不使用系统时钟或实际云盘。"""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch
import uuid

from memhub import cloud_devices as devices, models
from memhub.cloud import Cloud
from memhub.models import HubError
from tests.common import HubCase


class DeviceTests(HubCase):
    def setUp(self):
        super().setUp()
        self.directory = self.root / "模拟云盘"
        self.directory.mkdir()

    def test_acknowledgements_bind_members_dependencies_and_deadline(self):
        directory, batch = self.directory, "a" * 64
        a, b, c = [str(uuid.uuid4()) for _ in range(3)]
        sid = uuid.uuid4().hex
        self.assertEqual(devices.snapshot(directory), {})
        self.assertEqual(list(directory.iterdir()), [])
        devices.register(directory, a, [sid])
        devices.register(directory, b)
        roster = devices.participants(directory)
        devices.acknowledge(directory, a, batch, roster, at=100)
        self.assertFalse(devices.confirmed(directory, batch, roster, at=101))
        devices.acknowledge(directory, b, batch, roster, at=102)
        self.assertTrue(devices.confirmed(directory, batch, roster, not_before=100, at=102))
        self.assertFalse(devices.confirmed(directory, batch, roster, not_before=101, at=102))
        self.assertFalse(devices.confirmed(directory, batch, roster, at=99))
        devices.register(directory, a, [sid])
        self.assertTrue(devices.confirmed(directory, batch, roster, at=103))
        devices.register(directory, c)
        self.assertFalse(devices.confirmed(directory, batch, roster, at=103))
        with self.assertRaises(HubError):
            devices.acknowledge(directory, c, batch, roster, at=103)
        devices.retire(directory, c, confirm=True)
        self.assertFalse(devices.confirmed(directory, batch, roster, at=104))
        devices.register(directory, b, [sid], inflight=True)
        with self.assertRaises(HubError):
            devices.acknowledge(directory, b, batch, devices.participants(directory), at=104)
        devices.register(directory, b)
        self.assertNotEqual(devices.participants(directory)[b], roster[b])

    def test_retired_return_uses_new_identity_after_verified_backup(self):
        cloud = Cloud(self.hub)
        cloud.config(self.directory)
        old = self.hub.device_id
        self.hub.record("demo", "fact", "同步过", "原数据")
        base = cloud.push()["snapshot_id"]
        devices.register(self.directory, old, [base])
        head = self.directory / "heads" / (old + ".json")
        original = head.read_bytes()
        self.hub.record("demo", "fact", "离线", "保留增量", request_id="offline", sync=False)
        with self.assertRaises(HubError):
            devices.retire(self.directory, old)
        devices.retire(self.directory, old, confirm=True)
        for action in (cloud.push, cloud.pull, lambda: devices.ensure_active(self.directory, old),
                       lambda: devices.register(self.directory, old),
                       lambda: devices.rejoin(cloud)):
            with self.assertRaises(HubError):
                action()
        result = devices.rejoin(cloud, confirm=True)
        new = self.hub.device_id
        self.assertNotEqual(new, old)
        self.assertEqual(devices.snapshot(self.directory)[new]["dependencies"], [base])
        backup = Path(result["backup"])
        self.assertTrue(backup.is_relative_to(self.root / "data/backups"))
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM request_log WHERE request_id='offline'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM current_version WHERE body='保留增量'").fetchone()[0], 1)
        current = cloud.push()
        self.assertEqual((current["device_id"], current["parent_snapshot_ids"]), (new, [base]))
        self.assertEqual(devices.snapshot(self.directory)[new]["dependencies"], [current["snapshot_id"]])
        self.assertEqual(head.read_bytes(), original)

    def test_retired_pending_push_is_preserved_without_resuming_the_old_publication(self):
        cloud = Cloud(self.hub)
        cloud.config(self.directory)
        old = self.hub.device_id
        base = cloud.push()["snapshot_id"]
        cloud.manage_devices("register", confirm=True)
        self.hub.record("demo", "fact", "待发", "中断前", sync=False)

        def stop(point):
            if point == "push_zip":
                raise RuntimeError("中断")

        with patch.object(models, "fault_hook", stop), self.assertRaisesRegex(RuntimeError, "中断"):
            cloud.push()
        head = self.directory / "heads" / (old + ".json")
        original = head.read_bytes()
        pending = cloud._pending()
        manifest = pending["manifest"]
        remote = self.directory / "snapshots" / (manifest["snapshot_id"] + ".zip")
        self.hub.record("demo", "fact", "离线", "中断后", sync=False)
        devices.retire(self.directory, old, confirm=True)
        with self.assertRaises(HubError):
            cloud.push()
        backup = Path(cloud.manage_devices("rejoin", confirm=True)["backup"])
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            value = db.execute("SELECT text_val FROM hub_meta WHERE key='pending_push'").fetchone()[0]
            self.assertEqual(json.loads(value), pending)
            self.assertEqual(db.execute("SELECT count(*) FROM memory").fetchone()[0], 2)
        self.assertEqual(sha256((backup.parent / "pending_push.zip").read_bytes()).hexdigest(),
                         manifest["zip_sha256"])
        self.assertFalse(cloud.status()["pending_push"])
        published = cloud.push()
        self.assertNotEqual(published["device_id"], old)
        self.assertEqual((published["parent_snapshot_ids"], published["memory_count"]), ([base], 2))
        self.assertEqual(head.read_bytes(), original)
        self.assertEqual(sha256(remote.read_bytes()).hexdigest(), manifest["zip_sha256"])
        self.assertFalse(remote.with_suffix(".manifest.json").exists())
