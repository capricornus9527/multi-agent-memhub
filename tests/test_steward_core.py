"""记忆维护与交接分栏。所有服务和子进程共用每例独立的项目根。"""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
import uuid

from memhub.mcp_server import _invoke, _tools
from memhub.models import HubError
from tests.common import HubCase
from tests.test_mcp import PipePeer, frame
from tests.test_web_and_platforms import WebCase


class StewardTests(HubCase):
    def reject(self, code, method, *args, **kwargs):
        with self.assertRaises(HubError) as caught:
            method(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def seed(self):
        return self.hub.record("global", "decision", "发布", "核对输出", slot="发布",
                               tags=["部署"], importance=0.8, expires_at="2099-01-01T00:00:00Z")

    def history(self, item):
        return self.hub.timeline(mid=item["mid"])["items"]

    def test_supersede_metadata_privacy_and_replay(self):
        first = self.seed()
        change = self.hub.supersede
        args = dict(mid=first["mid"], expected_vuid=first["vuid"], pinned=True, visibility="private",
                    actor="管家", reason="限本机", request_id="tighten")
        second = change(**args)
        self.assertEqual(set(second), set(first))
        self.assertEqual(change(**args), second)
        new, old = self.history(first)
        self.assertEqual((new["visibility"], new["pinned"], new["actor"], new["reason"]),
                         ("private", 1, "管家", "限本机 [高权重共识：置顶]"))
        self.assertEqual((new["parent_vuid"], new["meta_device"], new["meta_updated_at"]),
                         (old["vuid"], second["origin_device"], new["created_at"]))
        self.assertFalse(self.hub.context_pack(scope="global")["items"])
        self.reject("VERSION_CONFLICT", change, first["mid"], first["vid"], pinned=False)
        for options in (dict(pinned=1), dict(visibility="public"), dict(visibility="shareable", pinned=False),
                        dict(pinned=False, title="")):
            self.reject("INVALID_ARGUMENT", change, first["mid"], second["vid"], **options)
        self.assertEqual(self.history(first), [new, old])
        third = change(first["mid"], second["vid"], body="续写", request_id="plain")
        for options in (dict(pinned=False), dict(visibility="shareable")):
            self.reject("IDEMPOTENCY_CONFLICT", change, first["mid"], second["vid"], body="续写",
                        request_id="plain", **options)
        self.assertEqual(self.history(first)[0]["pinned"], 1)
        same = change(first["mid"], third["vid"], pinned=True, reason="沿用")
        change(first["mid"], same["vid"], pinned=False, visibility="private")
        self.assertEqual(self.history(first)[0]["pinned"], 0)
        self.assertEqual([v["reason"] for v in self.history(first)],
                         ["[高权重共识：取消置顶]", "沿用", "", "限本机 [高权重共识：置顶]", ""])

    def test_import_without_metadata_does_not_refresh_metadata_clock(self):
        first = self.seed()
        original, = self.history(first)
        result, = self.hub.apply_import([dict(action="supersede", mid=first["mid"],
                                              expected_vuid=first["vuid"], body="仅更新正文")])["results"]
        self.assertEqual(result["visibility"], "shareable")
        current = self.history(first)[0]
        self.assertEqual(current["body"], "仅更新正文")
        self.assertEqual(current["meta_updated_at"], original["meta_updated_at"])

    def test_competing_archive_and_pin_have_one_successor(self):
        first = self.seed()
        gate = Barrier(2, timeout=10)

        def write(archive):
            gate.wait()
            args = dict(mid=first["mid"], expected_vuid=first["vuid"], sync=False)
            try:
                if archive:
                    return self.hub.archive_memory(**args, archived=True, reason="收尾")
                return self.hub.supersede(**args, pinned=True)
            except HubError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(write, [True, False]))
        self.assertEqual(results.count("VERSION_CONFLICT"), 1)
        current, original = self.history(first)
        self.assertEqual(current["parent_vuid"], original["vuid"])
        self.assertNotEqual(bool(current["archived_at"]), bool(current["pinned"]))

    def test_archive_audit_noop_and_slot_conflict(self):
        first = self.seed()
        mid = first["mid"]
        original, = self.history(first)
        archive = self.hub.archive_memory
        saved = archive(mid, True, expected_vid=first["vid"], expected_vuid=first["vuid"],
                        actor="助手", reason="已完成", sync=False)
        current, old = self.history(first)
        self.assertEqual(saved["sync_status"], "pending")
        self.assertEqual(saved["archived_at"], current["meta_updated_at"])
        self.assertEqual(current["meta_device"], first["origin_device"])
        self.assertEqual((current["actor"], current["reason"], current["parent_vuid"]),
                         ("助手", "已完成", old["vuid"]))
        for field in ("title", "body", "tags", "importance", "expires_at"):
            self.assertEqual(current[field], original[field])
        self.assertFalse(self.hub.recall("global")["items"])
        self.assertEqual(self.hub.sync(mid=mid, check=True)["pending"], 1)
        self.assertEqual(self.hub.sync(mid=mid)["pending"], 0)
        self.reject("VERSION_CONFLICT", archive, mid, True, expected_vid=first["vid"],
                    expected_vuid=saved["vuid"])
        self.reject("VERSION_CONFLICT", archive, mid, False, expected_vid=saved["vid"],
                    expected_vuid=first["vuid"])
        again = archive(mid, True, expected_vuid=saved["vuid"], reason="重复")
        self.assertEqual(again["archived_at"], saved["archived_at"])
        other = self.seed()
        self.reject("SLOT_CONFLICT", archive, mid, False, expected_vid=saved["vid"], reason="撤销")
        self.assertEqual(self.history(first), [current, old])
        self.hub.set_archived(other["mid"], 1)
        restored = archive(mid, False, expected_vid=saved["vid"], reason="  ")
        self.assertIsNone(restored["archived_at"])
        self.assertEqual(restored["vuid"], saved["vuid"])
        self.assertEqual(restored["sync_status"], "synced")
        archive(mid, True, expected_vuid=saved["vuid"])
        last = archive(mid, False, expected_vuid=saved["vuid"], reason="继续")
        self.assertEqual((last["rev"], last["sync_status"]), (3, "synced"))
        self.assertEqual(self.hub.recall("global")["items"][0]["mid"], mid)

    def test_archive_replay_after_restore_without_version_change(self):
        first = self.seed()
        args = dict(mid=first["mid"], archived=True, expected_vuid=first["vuid"], request_id="archive-1")
        receipt = self.hub.archive_memory(**args)
        self.assertTrue(receipt["archived_at"])
        self.assertEqual(receipt["sync_status"], "synced")
        restored = self.hub.archive_memory(first["mid"], False, expected_vuid=first["vuid"])
        self.assertEqual(self.hub.archive_memory(**args), receipt)
        self.reject("IDEMPOTENCY_CONFLICT", self.hub.archive_memory, **dict(args, archived=False))
        current, = self.history(first)
        self.assertIsNone(current["archived_at"])
        self.assertEqual(current["meta_updated_at"], restored["meta_updated_at"])

    def test_archive_input_and_sync_failure(self):
        first = self.seed()
        archive = self.hub.archive_memory
        args = dict(mid=first["mid"], archived=True, expected_vid=first["vid"])
        for bad in (dict(mid="x"), dict(archived=1), dict(actor=" "), dict(reason=1),
                    dict(expected_vid=None), dict(expected_vid=True), dict(expected_vuid="bad")):
            self.reject("INVALID_ARGUMENT", archive, **(args | bad))
        self.reject("NOT_FOUND", archive, **(args | dict(mid="0" * 32)))
        with patch("memhub.sync.Sync.refresh_index", side_effect=OSError), self.assertLogs(level="ERROR"):
            result = archive(**args)
        self.assertEqual(result["sync_status"], "pending")
        self.assertTrue(self.history(first)[0]["archived_at"])
        with patch.object(self.hub, "sync", side_effect=OSError), self.assertLogs(level="ERROR"):
            result = archive(**(args | dict(archived=False, reason="重开")))
        self.assertEqual(result["sync_status"], "pending")
        self.assertIsNone(self.history(first)[0]["archived_at"])
        self.assertEqual(self.hub.sync(mid=first["mid"], check=True)["pending"], 1)
        retry = archive(first["mid"], False, expected_vid=result["vid"], reason="重开")
        self.assertEqual(retry["sync_status"], "synced")
        self.assertEqual(self.hub.sync(mid=first["mid"], check=True)["pending"], 0)

    def test_move_narrow_widen_and_replay(self):
        first = self.seed()
        self.hub.set_visibility(first["mid"], "private")
        self.hub.set_pinned(first["mid"], True)
        move = self.hub.move_scope
        args = first["mid"], first["vuid"], "项目甲"
        result = move(*args, request_id="narrow")
        self.assertEqual(result, move(*args, request_id="narrow"))
        self.reject("IDEMPOTENCY_CONFLICT", move, *args, request_id="narrow", archive_source=False)
        self.reject("NOT_FOUND", move, *args)
        old, = self.history(first)
        new, = self.history(result)
        self.assertTrue(old["archived_at"])
        self.assertNotEqual(result["mid"], first["mid"])
        self.assertEqual((result["visibility"], result["sync_status"]), ("private", "synced"))
        for key in ("kind", "slot", "title", "body", "tags", "importance", "expires_at", "pinned", "visibility"):
            self.assertEqual(new[key], old[key])
        self.assertEqual((new["scope"], new["actor"], new["reason"]),
                         ("项目甲", "human", f"调整范围自 global（{first['mid']}）"))
        self.assertFalse(self.hub.context_pack(scope="项目甲")["items"])
        copy = move(result["mid"], result["vuid"], "domain:测试", archive_source=False,
                    actor="管家", reason="复用", pinned=False, kind="fact", slot="流程",
                    title="说明", body="新版本", tags=["新"], importance=0.3)
        self.assertIsNone(self.history(result)[0]["archived_at"])
        row, = self.history(copy)
        self.assertEqual((row["visibility"], row["scope"], row["kind"], row["slot"], row["pinned"]),
                         ("private", "domain:测试", "fact", "流程", 0))
        self.assertEqual((row["actor"], row["reason"], row["title"], row["body"], row["importance"]),
                         ("管家", "复用", "说明", "新版本", 0.3))
        self.assertCountEqual(row["tags"], ["部署", "新"])
        back = move(copy["mid"], copy["vuid"], "global")
        self.assertEqual(self.history(back)[0]["visibility"], "private")

    def test_move_validation_and_rollback(self):
        first = self.seed()
        move = self.hub.move_scope
        args = first["mid"], first["vuid"]
        for scope in (" global ", "domain:  ", "", "a\nb", None, []):
            self.reject("INVALID_ARGUMENT", move, *args, scope)
        for bad in (dict(archive_source=1), dict(pinned=1), dict(slot=""), dict(reason=False)):
            self.reject("INVALID_ARGUMENT", move, *args, "项目", **bad)
        self.reject("INVALID_ARGUMENT", self.hub.promote_memory, *args, "项目")
        self.reject("INVALID_ARGUMENT", self.hub.apply_import,
                    [dict(action="move_scope", source_mid=args[0], expected_vuid=args[1], target_scope="项目")])
        self.reject("VERSION_CONFLICT", move, args[0], str(uuid.uuid4()), "项目")
        self.reject("INVALID_ARGUMENT", move, args[0], "bad", "项目")
        self.hub.record("项目", "decision", "占位", "占位", slot="发布")
        self.reject("SLOT_CONFLICT", move, *args, "项目")
        self.assertIsNone(self.history(first)[0]["archived_at"])
        self.assertEqual(self.hub.verify()["memories"], 2)
        fact = self.hub.record("项目", "fact", "无槽", "核对")
        self.reject("INVALID_ARGUMENT", move, fact["mid"], fact["vuid"], "项目乙", kind="decision")
        moved = move(fact["mid"], fact["vuid"], "项目乙")
        self.assertEqual(self.history(moved)[0]["scope"], "项目乙")


    def test_handoff_body_and_structured_updates(self):
        task = dict(scope="项目", task="交付", title="交接")
        body = "  原样保留\n\n## 必做事项\n- 旧任务\n\n## 附录\n保留资料\n"
        first = self.hub.handoff(**task, body=body)
        self.assertEqual(self.history(first)[0]["body"], body)
        second = self.hub.handoff(**task, expected_vid=first["vid"], body=body,
                                  must_do=["交付结果"], optional_suggestions=["考虑优化"])
        text = self.history(first)[0]["body"]
        self.assertIn("## 附录\n保留资料", text)
        self.assertNotIn("旧任务", text)
        self.assertIn("## 必做事项\n- 交付结果", text)
        self.assertIn("## 可选建议（非承诺）\n- 考虑优化", text)
        self.hub.handoff(**task, expected_vuid=second["vuid"], body=text, optional_suggestions=["阅读文档"])
        result = self.history(first)[0]["body"]
        for heading in ("## 必做事项", "## 可选建议（非承诺）"):
            self.assertEqual(result.count(heading), 1)
        self.assertIn("- 交付结果", result)
        self.assertNotIn("考虑优化", result)
        self.assertIn("- 阅读文档", result)
        quick = self.hub.context_pack(scope="项目", preset="quick_handoff")["markdown"]
        self.assertIn("用户确认", quick)
        self.assertIn("不因转述", quick)
        self.assertNotIn("不因转述", self.hub.context_pack(scope="项目")["markdown"])

    def test_partial_handoff_retains_body_and_omitted_column(self):
        task = dict(scope="项目", task="收尾", title="交接")
        main = "  原文  \n\n## 附录\n    保留资料  "
        required = "## 必做事项\n    缩进内容  "
        optional = "## 可选建议（非承诺）"
        first = self.hub.handoff(**task, body=f"{main}\n\n{required}\n\n{optional}\n- 旧建议")
        args = dict(task, expected_vuid=first["vuid"], body="", optional_suggestions=["新建议"],
                    request_id="partial")
        second = self.hub.handoff(**args)
        self.assertEqual(self.hub.handoff(**args), second)
        self.assertEqual(self.history(first)[0]["body"], f"{main}\n\n{required}\n\n{optional}\n- 新建议")
        self.hub.handoff(**task, expected_vid=second["vid"], body=None, must_do=[])
        self.assertEqual(self.history(first)[0]["body"], f"{main}\n\n## 必做事项\n\n{optional}\n- 新建议")

    def test_handoff_rejects_unclosed_fence_only_when_merging(self):
        task = dict(scope="项目", task="示例", title="交接")
        first = self.hub.handoff(**task, body="示例\n~~~md\n## 必做事项")
        for body in ("", "示例\n````md\n```"):
            with self.assertRaises(HubError) as error:
                self.hub.handoff(**task, body=body, expected_vid=first["vid"], must_do=["测试"])
            self.assertEqual((error.exception.code, error.exception.message),
                             ("INVALID_ARGUMENT", "正文存在未闭合代码块，无法自动拼接交接分栏"))
        self.assertEqual([v["vid"] for v in self.history(first)], [first["vid"]])

    def test_handoff_limits_and_empty_body(self):
        task = dict(scope="项目", task="联调", title="交接", body="")
        for key in ("must_do", "optional_suggestions"):
            for value in ("文字", [1], [" "], ["条目"] * 33):
                self.reject("INVALID_ARGUMENT", self.hub.handoff, **task, **{key: value})
        saved = self.hub.handoff(**task, must_do=[], optional_suggestions=[str(i) for i in range(32)])
        text = self.history(saved)[0]["body"]
        self.assertTrue(text.startswith("## 必做事项\n\n## 可选建议（非承诺）"))
        self.assertEqual(text.count("\n- "), 32)
        self.assertTrue(text.endswith("- 31"))

    def test_handoff_ignores_examples_and_replaces_repeated_sections(self):
        example = "示例\n```md\n## 必做事项\n- 占位\n```"
        body = example + "\n\n## 必做事项\n- A\n## 必做事项\n- B"
        saved = self.hub.handoff("项目", "核对", "记录", body, must_do=["检查\n详情"])
        self.assertEqual(self.history(saved)[0]["body"],
                         example + "\n\n## 必做事项\n- 检查\n    详情\n\n## 可选建议（非承诺）")

    def test_mcp_schema_and_errors(self):
        tools = _tools("codex")
        schema = tools["memory_archive"].input_schema
        self.assertEqual(schema["required"], ["mid", "archived"])
        self.assertEqual(schema["anyOf"], [{"required": ["expected_vid"]}, {"required": ["expected_vuid"]}])
        self.assertEqual(schema["properties"]["actor"]["default"], "agent")
        self.assertNotIn("memory_archive", _tools("codex", readonly=True))
        first = self.seed()
        ref = dict(mid=first["mid"], expected_vid=first["vid"])
        args = dict(ref, archived=True)
        for name, params, readonly in (
            ("archive", args, True), ("archive", ref, False),
            ("archive", dict(mid=first["mid"], archived=True), False),
            ("archive", dict(args, archived=1), False), ("archive", dict(args, actor=" "), False),
            ("archive", dict(args, reason=False), False), ("archive", dict(args, extra=True), False),
            ("supersede", dict(ref, pinned=1), False), ("supersede", dict(ref, visibility="public"), False),
            ("handoff", dict(scope="项目", task="a", title="a", body="", must_do=["x"] * 33), False),
            ("handoff", dict(scope="项目", task="a", title="a", body="", optional_suggestions=[1]), False),
        ):
            result = _invoke(self.hub, tools, SimpleNamespace(name="memory_" + name, arguments=params),
                             agent="codex", watcher=None, readonly=readonly)
            self.assertTrue(result.is_error)
            block, = result.content
            self.assertEqual(block.type, "text")
            self.assertEqual(json.loads(block.text)["error"]["code"],
                             "UNKNOWN_TOOL" if readonly else "INVALID_ARGUMENT")
        self.assertIsNone(self.history(first)[0]["archived_at"])

    def test_stdio_steward(self):
        peer = PipePeer(self, "steward", agent="codex")
        peer.send(frame("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                        clientInfo=dict(name="steward", version="1")))
        peer.receive(1)
        peer.send(frame("notifications/initialized") + frame("tools/list", 2))
        self.assertIn("memory_archive", [t["name"] for t in peer.receive(2)["tools"]])
        item = peer.call(3, "memory_handoff", scope="项目", task="交接", title="任务", body="",
                         must_do=["检查"], optional_suggestions=["润色"])
        mid = item["mid"]
        changed = peer.call(4, "memory_supersede", mid=mid, expected_vuid=item["vuid"],
                            pinned=True, visibility="private")
        peer.rejected(5, "memory_supersede", dict(mid=mid, expected_vid=changed["vid"], visibility="shareable"))
        peer.rejected(6, "memory_archive", dict(mid=mid, archived=True, expected_vid=item["vid"]),
                      "VERSION_CONFLICT")
        args = dict(mid=mid, archived=True, expected_vid=changed["vid"], request_id="finish",
                    workspace_path=str(self.root), reason="收尾")
        archived = peer.call(7, "memory_archive", **args)
        row = peer.call(8, "memory_timeline", mid=mid)["items"][0]
        self.assertEqual((row["actor"], row["reason"], row["visibility"], row["pinned"]),
                         ("agent", "收尾", "private", 1))
        self.assertIn("## 必做事项\n- 检查", row["body"])
        self.assertIn("## 可选建议（非承诺）\n- 润色", row["body"])
        restored = peer.call(9, "memory_archive", mid=mid, archived=False, expected_vuid=archived["vuid"])
        self.assertIsNone(restored["archived_at"])
        self.assertEqual(restored["rev"], 3)
        self.assertEqual(peer.call(10, "memory_archive", **args), archived)
        self.assertIsNone(peer.call(11, "memory_timeline", mid=mid)["items"][0]["archived_at"])


class StewardWebTests(WebCase):
    def test_recent_activity_includes_metadata_and_soft_archive(self):
        self.start()
        def at(day):
            return patch("memhub.service.now", return_value=f"2026-12-{day:02}T12:00:00.000000Z")

        with at(1):
            archived, pinned, edited, _ = [self.hub.record("global", "fact", title, "共同词", sync=False)
                                          for title in ("归档", "置顶", "续写", "无变化")]
        with at(8):
            self.hub.set_pinned(pinned["mid"], True)
        with at(10):
            self.hub.supersede(edited["mid"], edited["vid"], body="共同词 更新")
            self.hub.record("global", "fact", "新增", "共同词")
        with at(14):
            self.hub.archive_memory(archived["mid"], True, expected_vid=archived["vid"])
        with patch("memhub.search.now", return_value="2026-12-15T12:00:00.000000Z"):
            for suffix in ("", "&query=%E5%85%B1%E5%90%8C%E8%AF%8D"):
                data = self.api("/api/memories?status=recent_activity" + suffix)
                self.assertEqual([m["title"] for m in data["items"]], ["归档", "新增", "续写", "置顶"])
                self.assertTrue(data["items"][0]["archived_at"])
            legacy = self.api("/api/memories?status=recent_7d")
            self.assertEqual([m["title"] for m in legacy["items"]], ["新增", "续写"])

    def test_move_route_and_human_visibility(self):
        self.start()
        src = self.hub.record("global", "fact", "部署", "已确认", visibility="private", slot="流程")
        base = f"/api/memories/{src['mid']}"
        route = base + "/move-scope"
        args = dict(expected_vuid=src["vuid"], target_scope="项目")
        token = self.write_headers.pop("X-MemHub-CSRF")
        self.api(route, method="POST", status=403)
        self.write_headers["X-MemHub-CSRF"] = token
        self.api(route, status=405)
        for bad in (dict(target_scope="项目"), dict(expected_vuid=src["vuid"]),
                    args | dict(expected_vuid=src["vuid"].replace("-", "")),
                    args | dict(expected_vuid=str(uuid.UUID(int=0))), args | dict(visibility="shareable"),
                    args | dict(sync=False), args | dict(pinned=1), args | dict(archive_source="false")):
            self.assertEqual(self.api(route, bad, status=400)["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.api(route, args | dict(expected_vuid=str(uuid.uuid4())), status=409)["code"],
                         "VERSION_CONFLICT")
        self.api("/api/memories/" + "0" * 32 + "/move-scope", args, status=404)
        saved = self.api(route, args | dict(archive_source=False, request_id="web-move", reason="收窄"))
        self.assertEqual(saved["visibility"], "private")
        self.assertEqual(self.api(route, args, status=409)["code"], "SLOT_CONFLICT")
        route = base + "/visibility"
        self.api(route, dict(visibility="shareable"), status=400)
        def confirmed():
            row = next(i for i in self.api("/api/memories")["items"] if i["mid"] == src["mid"])
            return dict(visibility="shareable", expected_vuid=row["vuid"], expected_meta=row["meta_revision"])
        stale = confirmed()
        self.hub.set_pinned(src["mid"], True)
        self.api(route, stale, status=409)
        stale = confirmed()
        self.hub.supersede(src["mid"], src["vid"], body="确认之后又改了正文")
        self.api(route, stale, status=409)
        self.assertEqual(self.api(route, confirmed())["visibility"], "shareable")
