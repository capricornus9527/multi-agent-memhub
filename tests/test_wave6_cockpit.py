"""Wave 6 驾驶舱管理台新增接口（ui-prefs、安全打开白名单资料）与前端安全契约测试。"""
import io
import json
from pathlib import Path
import re

from tests.test_interfaces import request
from tests.test_wave3_web import run_dialog_script
from tests.test_web_and_platforms import WebCase


class Wave6CockpitTests(WebCase):
    def test_ui_prefs_readonly_zero_write_and_validation(self):
        self.start()
        prefs_file = self.root / "data" / "ui_prefs.json"
        prefs_lock = self.root / "data" / "ui_prefs.lock"
        self.assertFalse(prefs_file.exists())
        self.assertFalse(prefs_lock.exists())

        initial = self.api("/api/ui-prefs")
        self.assertEqual(initial, dict(theme="auto", custom_prompts=[], prompt_usage={}, hidden_prompts=[]))
        self.assertFalse(prefs_file.exists())
        self.assertFalse(prefs_lock.exists())

        payload = dict(
            theme="dark",
            custom_prompts=[dict(
                id="weekly_retro",
                title="每周五复盘",
                desc="生成周报",
                template="今天是 {日期}，帮我复盘 {项目}",
                category="日常"
            )],
            prompt_usage={"init_interview": dict(count=2, last_used_at="2026-12-13T10:00:00Z")},
            hidden_prompts=[],
        )
        saved = self.api("/api/ui-prefs", payload)
        self.assertEqual(saved["theme"], "dark")
        self.assertEqual(len(saved["custom_prompts"]), 1)
        self.assertEqual(self.api("/api/ui-prefs"), saved)
        self.assertTrue(prefs_file.is_file())

        for bad in (
            dict(theme="neon"),
            dict(theme="light", unknown_key=1),
            dict(theme="light", custom_prompts=[dict(id="bad id!", title="x", template="y")]),
            dict(theme="light", prompt_usage={"ok": dict(count=-1, last_used_at="")}),
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.api("/api/ui-prefs", bad, status=400)["code"], "INVALID_ARGUMENT")

    def test_catalog_open_whitelist_and_security_boundaries(self):
        opened = []

        def offline_zotero(url, *, timeout):
            return io.BytesIO(b'[{"key":"Z1","data":{"title":"PaperA"}}]')

        self.start(md_opener=opened.append, catalog_http_opener=offline_zotero)
        proj = self.root / "demo_proj"
        proj.mkdir()
        readme = proj / "README.md"
        readme.write_text("# Demo\nhello", encoding="utf-8")

        doc_src = self.api("/api/catalog/sources", dict(source_type="project_docs", path=str(proj), label="示例项目"))
        self.api("/api/catalog/sources", dict(
            source_type="zotero", api_url="http://127.0.0.1:23119/api/users/0/items/top?limit=100", label="Zotero"
        ))
        self.api("/api/catalog/scan", {})
        items = self.api("/api/catalog/search")["items"]
        file_item = next(i for i in items if i["source_type"] == "project_docs")
        api_item = next(i for i in items if i["source_type"] == "zotero")

        res_file = self.api("/api/catalog/open", dict(id=file_item["id"], mode="file"))
        self.assertTrue(res_file["opened"])
        self.assertEqual(Path(opened[-1]), readme.resolve())

        res_dir = self.api("/api/catalog/open", dict(id=file_item["id"], mode="folder"))
        self.assertTrue(res_dir["opened"])
        self.assertEqual(Path(opened[-1]), proj.resolve())

        # Zotero API 条目不可当作本地文件打开
        self.assertEqual(self.api("/api/catalog/open", dict(id=api_item["id"]), status=400)["code"], "INVALID_ARGUMENT")
        # 非法参数拒绝
        self.assertEqual(self.api("/api/catalog/open", dict(id=file_item["id"], mode="exec"), status=400)["code"],
                         "INVALID_ARGUMENT")
        self.assertEqual(self.api("/api/catalog/open", dict(id=999999), status=404)["code"], "NOT_FOUND")

        # 移出白名单后不能再打开
        self.api("/api/catalog/sources/" + doc_src["id"], {}, method="DELETE")
        self.assertEqual(self.api("/api/catalog/open", dict(id=file_item["id"]), status=404)["code"], "NOT_FOUND")

    def test_cockpit_assets_safe_dom_and_jsrt_syntax(self):
        self.start()
        html, js, css = (request(self.server.url, target=u, headers=self.auth)[2].decode("utf-8")
                         for u in ("/", "/assets/app.js", "/assets/app.css"))
        nav, = re.findall(r"<nav\b[^>]*>(.*?)</nav>", html, re.S)
        self.assertEqual(re.findall(r'data-page="([^"]+)"', nav), ["command", "profile", "tools", "settings"])
        for label in ("发给 AI", "我的画像", "小工具库", "设置与同步"):
            self.assertIn(label, nav)
        ids = re.findall(r'\bid="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)), "DOM id 不能重复")
        self.assertNotRegex(html, r'(?i)<script(?![^>]*\bsrc=)|\son\w+\s*=|<style\b|(?:href|src)="https?://')
        self.assertNotRegex(css, r"@import|https?://")
        self.assertNotRegex(html + js + css, r"(?i)innerHTML|outerHTML|insertAdjacentHTML|document\.write")
        for url in ("/api/ui-prefs", "/api/catalog/open", "/api/context-pack", "/api/import/apply",
                    "/api/inbox/apply", "/api/cloud/status", "/api/platforms", "/api/lifecycle"):
            self.assertIn(url, js)
        self.assertTrue(run_dialog_script("const result = !!new Function(" + json.dumps(js) + ");"))
