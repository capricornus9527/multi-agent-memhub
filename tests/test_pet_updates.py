"""仅模拟官方仓库的分页和资产响应。"""
from hashlib import sha256
from io import BytesIO
import json
import re
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from memhub import updates
from memhub.models import HubError


def row(tag, *assets):
    return dict(tag_name=tag, draft=False, prerelease=False, published_at="2026-12-29T00:00:00Z",
                assets=[dict(name=n, browser_download_url=updates._DOWNLOAD + tag + "/" + n) for n in assets])


class PetUpdates(unittest.TestCase):
    def setUp(self):
        self.rows = [row(updates.CURRENT, "MemoBridge-portable.zip", "MemoBridge-pet.zip")]
        self.bodies = {}
        self.calls = []

    def open(self, req, timeout):
        url = req.full_url
        self.calls.append(url)
        prefix = updates._API + "?per_page=100&page="
        if url.startswith(prefix):
            end = int(url.removeprefix(prefix)) * 100
            data = json.dumps(self.rows[end-100:end]).encode()
        else:
            data = self.bodies[url]
        response = BytesIO(data)
        response.status = 200
        return response

    def add(self, ver, *, api=1, low="v1.4.4", high="v1.99.99", **change):
        tag = "pet-" + ver
        self.rows.append(row(tag, "MemoBridge-pet.zip", "BUILD.json", "SHA256SUMS.txt"))
        prefix = updates._DOWNLOAD + tag + "/"
        digest = sha256(ver.encode()).hexdigest()
        build = dict(product="MemoBridge", component="pet", version=ver, release_tag=tag, channel="stable",
                     pet_component=dict(api_version=api, core_min=low, core_max=high),
                     outputs={"MemoBridge-pet.zip": digest, "MANIFEST.json": "b" * 64})
        raw = json.dumps(build | change).encode()
        self.bodies[prefix + "BUILD.json"] = raw
        self.bodies[prefix + "SHA256SUMS.txt"] = (
            f"{digest}  MemoBridge-pet.zip\n{sha256(raw).hexdigest()}  BUILD.json\n").encode()
        return prefix

    def latest(self):
        return updates.pet_release(SimpleNamespace(isolated=True), opener=self)

    def rejected(self, code):
        with self.assertRaises(HubError) as error:
            self.latest()
        self.assertEqual(error.exception.code, code)
        return error.exception.message

    def test_core_and_143_tag_filter_ignore_pets_across_pages(self):
        for ver in ("v1.0.0", "v1.0.1", "v9.9.9"):
            self.add(ver)
            self.rows[-1]["assets"].append(dict(name="MemoBridge-portable.zip"))
        self.rows.reverse()
        self.rows[3:3] = [row("pet-v0.0.1")] * 97
        legacy = r"v(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}"
        self.assertEqual([r["tag_name"] for r in self.rows if re.fullmatch(legacy, r["tag_name"])], [updates.CURRENT])
        self.rows.append(row("v9.9.9", "MemoBridge-pet.zip"))
        best, current = updates._latest(self.open)
        self.assertIsNone(best)
        self.assertEqual(current["version"], updates.CURRENT)
        self.assertEqual(len(self.calls), 2)

    @patch("memhub.updates.CURRENT", "v1.4.4")
    @patch("memhub.version.VERSION", "v1.4.4")
    def test_144_compatible_with_higher_api_and_core(self):
        self._compatible_with_higher_api_and_core()

    def test_latest_compatible_with_higher_api_and_core(self):
        self._compatible_with_higher_api_and_core()

    def _compatible_with_higher_api_and_core(self):
        self.add("v1.0.0")
        self.add("v2.0.0", low="v1.5.0")
        target = self.add("v1.0.1")
        self.add("v1.9.9", api=2)
        result = self.latest()
        self.assertEqual((result["version"], result["release_tag"]), ("v1.0.1", "pet-v1.0.1"))
        self.assertEqual(result["manifest_sha256"], "b" * 64)
        self.assertEqual(result["latest_incompatible"]["reason"], "core_too_old")
        self.assertEqual(result["asset_url"], target + "MemoBridge-pet.zip")
        self.assertEqual(result["release_url"], updates._PAGE + "pet-v1.0.1")
        self.assertEqual(result["latest_incompatible"]["version"], "v2.0.0")
        self.assertEqual(result["latest_incompatible"]["core_min"], "v1.5.0")
        self.assertEqual(len(self.calls), 7)
        self.add("v2.0.1")
        self.assertEqual(self.latest()["version"], "v2.0.1")

    def test_no_independent_release_or_invalid_tags(self):
        self.rejected("NOT_FOUND")
        for tag in ("pet-v01.2.3", "pet-v1.0", "Pet-v1.2.3", "pet-v2.3.0-beta", "pet-v1.0.2\n"):
            self.rows.append(row(tag, "MemoBridge-pet.zip"))
        self.rows.extend([dict(row("pet-v2.3.4"), draft=True), dict(row("pet-v2.3.5"), prerelease=True)])
        self.rejected("NOT_FOUND")

    def test_eleventh_candidate_is_compatible(self):
        self.add("v1.0.1")
        for i in range(10):
            self.add(f"v2.0.{i}", api=2)
        result = self.latest()
        self.assertEqual(result["version"], "v1.0.1")
        self.assertEqual(result["latest_incompatible"]["reason"], "api_mismatch")

    def test_incompatible_and_bounded(self):
        for i in range(30):
            self.add(f"v2.0.{i}", api=2)
        self.assertIn("接口", self.rejected("PET_INCOMPATIBLE"))
        self.calls.clear()
        self.add("v1.0.0")
        message = self.rejected("PET_SCAN_LIMIT")
        self.assertIn("最近 30 个", message)
        self.assertIn("未能检查更早版本", message)
        self.assertEqual(len(self.calls), 61)
        self.assertIn("pet-v2.0.29/", self.calls[1])

    def test_release_page_limit(self):
        self.rows.extend([row("other")] * 1000)
        self.assertIn("1000", self.rejected("UPDATE_PAGE_LIMIT"))
        self.assertEqual(len(self.calls), 10)

    @patch("memhub.version.VERSION", "v1.4.4")
    def test_144_incompatible_directions(self):
        self._incompatible_directions()

    def test_incompatible_directions(self):
        self._incompatible_directions()

    def _incompatible_directions(self):
        for bounds, reason, hint in [
                (dict(low="v1.5.0"), "core_too_old", "先更新核心"),
                (dict(low="v1.0.0", high="v1.4.3"), "core_too_new", "更早"),
                (dict(api=2), "api_mismatch", "接口")]:
            with self.subTest(reason=reason):
                self.rows.clear()
                self.add("v2.0.0", **bounds)
                message = self.rejected("PET_INCOMPATIBLE")
                self.assertIn(hint, message)
                if reason != "core_too_old":
                    self.assertNotIn("更新核心", message)
                self.add("v1.0.1")
                self.assertEqual(self.latest()["latest_incompatible"]["reason"], reason)

    def test_bad_provenance_never_falls_through_to_older(self):
        self.add("v1.0.0")
        for change in [dict(product="Other"), dict(outputs={"MemoBridge-pet.zip": sha256(b"v1.0.1").hexdigest()}),
                       dict(outputs={"MemoBridge-pet.zip": sha256(b"v1.0.1").hexdigest(), "MANIFEST.json": "z" * 64}),
                       dict(release_tag="v1.0.1"), dict(channel="preview"), dict(component="core"),
                       dict(version="v1.0.2"), dict(outputs={"MemoBridge-pet.zip": "0" * 64})]:
            with self.subTest(change=change):
                self.add("v1.0.1", **change)
                self.rejected("UPDATE_CHECKSUM")
                self.rows.pop()
        prefix = self.add("v1.0.1")
        assets = self.rows[-1]["assets"]
        assets.append(assets[0])
        self.rejected("UPDATE_CHECKSUM")
        assets.pop()
        assets[0]["browser_download_url"] = updates._DOWNLOAD + "v1.0.1/MemoBridge-pet.zip"
        self.rejected("UPDATE_CHECKSUM")
        del assets[0]["browser_download_url"]
        self.rejected("UPDATE_CHECKSUM")
        assets[0]["browser_download_url"] = prefix + "MemoBridge-pet.zip"
        self.bodies[prefix + "SHA256SUMS.txt"] = b"tampered"
        self.rejected("UPDATE_CHECKSUM")
        assets.pop()
        self.rejected("UPDATE_CHECKSUM")
