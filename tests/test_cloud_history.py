"""只使用隔离用户根和合成同步目录。"""
from memhub.cloud import Cloud
from memhub.cloud_history import history, restore
from memhub.models import HubError
from tests.test_web_and_platforms import WebCase


class CloudHistoryTests(WebCase):
    def test_view_old_snapshot_then_restore_once_as_new_private_version(self):
        cloud = Cloud(self.hub)
        folder = self.root / "模拟云盘"
        cloud.config(folder)
        first = self.hub.record("项目", "fact", "第一版", "原文", visibility="private")
        mid = first["mid"]
        second = self.hub.supersede(mid, first["vid"], title="第二版", body="修改")
        old = cloud.push()["snapshot_id"]
        third = self.hub.supersede(mid, second["vid"], body="新进展")
        self.hub.set_visibility(mid, "shareable", expected_vuid=third["vuid"],
                                expected_meta=self.hub.timeline(mid=mid)["items"][0]["meta_revision"])
        newest = cloud.push()["snapshot_id"]
        before = cloud.state.read_readonly()
        self.start()
        browse = "/api/cloud/history"
        recover = browse + "/restore"
        index = self.api(browse, {})
        self.assertEqual(index["total_matched"], 2)
        self.assertCountEqual([item["snapshot_id"] for item in index["items"]], [old, newest])
        self.assertFalse(any(item["reclaimed"] for item in index["items"]))
        self.assertNotIn("原文", str(index))
        self.assertEqual(self.api(browse, dict(snapshot_id=old))["items"][0]["title"], "第二版")
        selected = self.api(browse, dict(snapshot_id=old, mid=mid))
        self.assertEqual([v["body"] for v in selected["items"]], ["修改", "原文"])
        self.assertEqual(selected["current_vuid"], third["vuid"])
        self.assertEqual((selected["visibility"], selected["current_visibility"]), ("private", "shareable"))
        self.assertTrue(selected["can_restore"])
        self.assertFalse(list((self.root / "data").glob("memhub-*")))
        self.assertEqual(cloud.state.read_readonly(), before)
        self.assertEqual(len(self.hub.timeline(mid=mid)["items"]), 3)
        args = dict(expected_vuid=third["vuid"], expected_meta=selected["current_meta"],
                    expected_sha256=selected["zip_sha256"])
        chosen = dict(snapshot_id=old, mid=mid, vuid=first["vuid"])
        self.api(recover, dict(chosen, **args), status=400)

        def apply(**opts):
            return restore(cloud, old, mid, first["vuid"], confirm=True, **opts)

        with self.assertRaises(HubError):
            restore(cloud, old, mid, first["vuid"], **args)

        with self.assertRaises(HubError):
            apply(**dict(args, expected_sha256="0" * 64))
        with self.assertRaises(HubError) as stale:
            apply(**dict(args, expected_vuid=second["vuid"]))
        self.assertEqual(stale.exception.code, "VERSION_CONFLICT")
        self.hub.set_pinned(mid, True)
        changed = self.api(recover, dict(chosen, confirm=True, **args), status=409)
        self.assertEqual(changed["code"], "VERSION_CONFLICT")
        args["expected_meta"] = history(cloud, old, mid=mid)["current_meta"]
        restored = self.api(recover, dict(chosen, confirm=True, **args))
        self.assertEqual(apply(**args)["vuid"], restored["vuid"])
        latest, *earlier = self.hub.timeline(mid=mid)["items"]
        self.assertEqual(len(earlier), 3)
        self.assertEqual((latest["title"], latest["body"], latest["visibility"], latest["pinned"]),
                         ("第一版", "原文", "private", 1))
        self.assertEqual(latest["parent_vuid"], third["vuid"])
        self.assertIn(first["vuid"], latest["reason"])
        self.assertIn(old, latest["reason"])
        self.assertEqual(cloud.state.read_readonly()["base_snapshot_id"], before["base_snapshot_id"])
