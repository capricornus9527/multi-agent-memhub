"""V1.1 质量门禁。测试本机可交付的上下文，不调用模型或真实历史宿主。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from random import Random
from threading import Barrier
import unittest

from memhub.evidence import verify_evidence_json
from memhub.history import History
from memhub.models import compact
from memhub.service import Service
from memhub.steward import run as steward
from tests.common import HubCase, isolated


def project(hub, name):
    path = hub.root / name
    path.mkdir()
    scope = hub.create_project(name, str(path))["scope"]
    return scope, path


class DreamingTests(HubCase):
    def test_independent_filters_all_candidate_pools_before_ranking(self):
        for slot, fields in [("prompt.check", {}), ("profile.language", {}), ("user_card", {}),
                             ("profile.pinned", {"constraint_level": "redline"}),
                             ("legacy", {"pinned": True}), ("ordinary", {"constraint_level": "core"})]:
            self.hub.record("global", "fact", slot, "检查项目", slot=slot, importance=1, sync=False, **fields)
        self.hub.record("实验", "fact", "事实", "检查项目", importance=0.1, sync=False)
        self.hub.record("实验", "decision", "红线", "禁止上传", slot="privacy", constraint_level="redline", sync=False)
        for query in ("", "检查项目"):
            for limit in (2, 20):
                with self.subTest(query=query, limit=limit):
                    hits = self.hub.recall("实验", query=query, mode="independent",
                                           include_global=True, limit=limit)["items"]
                    self.assertCountEqual([r["title"] for r in hits], ["事实", "红线"])
        pack = self.hub.context_pack(scope="实验", preset="cold_review", include_global=True, include_user_card=True)
        self.assertCountEqual([r["title"] for r in pack["items"]], ["事实", "红线"])

    def test_continuity_across_sessions_and_assistants(self):
        scope, path = project(self.hub, "研究")
        direction = "研究图学习在多变量时序异常检测中的应用"
        rule = "禁止用测试集选择阈值"
        self.hub.record(scope, "fact", "研究方向", direction, actor="codex", sync=False)
        self.hub.record(scope, "decision", "评估约束", rule, actor="codex",
                        slot="evaluation", constraint_level="redline", sync=False)
        for hub, actor, session in [(self.hub, "codex", "一"), (self.hub, "codex", "二"),
                                    (Service(self.root), "antigravity", "三")]:
            with self.subTest(actor=actor, session=session):
                result = hub.recall(workspace_path=str(path), query="研究方向", mode="resume",
                                    actor_instance=actor, session_id=session)
                self.assertCountEqual([(r["body"], r["constraint_level"]) for r in result["items"]],
                                      [(direction, "none"), (rule, "redline")])

    def test_core_turn_change_and_one_off_exception(self):
        pref = self.hub.record("写作", "preference", "默认语言", "使用中文", slot="language",
                               constraint_level="core", importance=0.8, sync=False)
        turn = dict(scope="写作", actor_instance="codex", session_id="转向")
        before, = self.hub.recall(**turn)["items"]
        self.assertEqual(before["body"], "使用中文")
        change = self.hub.supersede(pref["mid"], expected_vuid=pref["vuid"], body="使用英文",
                                    reason="今后改用英文", sync=False)
        current, = self.hub.recall(**turn)["items"]
        self.assertEqual((current["vuid"], current["body"]), (change["vuid"], "使用英文"))
        # 仅本次任务破例，显式留在交接中，下一会话仍应拿到原有长期权重。
        self.hub.handoff("写作", "摘要", "单次例外", "仅本次摘要使用中文", sync=False)

        class Patrol:
            headless = True

            def health(self):
                return dict(remaining=90, idle_minutes=60)

            def execute(self, level, items):
                # 刻意让巡检模型把一次破例误判为应降权，检验真实采纳边界。
                if any(i["kind"] == "handoff" and "仅本次" in i["body"] for i in items):
                    return [dict(mid=i["mid"], action="level", constraint_level="none")
                            for i in items if i["kind"] == "preference"]
                return []

        steward(self.hub, "configure", scopes=["写作"], host="codex", confirm=True,
                policy=dict(enabled=True, models=True, cooldown_minutes=0))
        report = steward(self.hub, "patrol", host="codex", confirm=True, executor=Patrol())
        card, = report["proposals"]
        self.assertEqual((card["mid"], card["choice"]["constraint_level"]), (pref["mid"], "none"))
        self.assertFalse(report["recent"])
        later, = self.hub.recall("写作", kinds=["preference"], session_id="下一篇")["items"]
        for row in (current, later):
            self.assertEqual((row["vuid"], row["constraint_level"], row["importance"], row["score"]),
                             (change["vuid"], "core", 0.8, before["score"]))

    def test_rare_redline_survives_age_review_and_hot_competitor(self):
        self.hub.record("实验", "preference", "不上传样本", "只用本地数据", slot="privacy",
                        constraint_level="redline", importance=0.1, review_after="2040-01-01T00:00:00Z",
                        sync=False)
        self.hub.record("实验", "decision", "绘图", "绘制曲线", slot="plot",
                        constraint_level="core", importance=1.0, sync=False)
        for _ in range(5):
            hot, = self.hub.recall("实验", kinds=["decision"])["items"]
            self.assertEqual(hot["title"], "绘图")
        for year, due in [(2030, False), (2090, True)]:
            row, = self.hub.recall("实验", query="绘图", limit=1,
                                   reference_time=f"{year}-01-01T00:00:00Z")["items"]
            self.assertEqual((row["title"], row["score"], row["review_due"]), ("不上传样本", 0.1, due))

    def test_old_version_only_as_explicit_history(self):
        old = self.hub.record("实验", "fact", "数据窗口", "固定长度一百步", sync=False)
        new = self.hub.supersede(old["mid"], expected_vuid=old["vuid"], body="动态长度", sync=False)
        for mode in ("normal", "resume", "independent"):
            row, = self.hub.recall("实验", mode=mode)["items"]
            self.assertEqual((row["vuid"], row["body"], row["is_superseded"]),
                             (new["vuid"], "动态长度", False))
            self.assertEqual(self.hub.recall("实验", query="一百步", mode=mode)["items"], [])
        history, = self.hub.recall("实验", query="一百步", include_superseded=True)["items"]
        self.assertEqual((history["vuid"], history["is_superseded"], history["superseded_by_vid"]),
                         (old["vuid"], True, new["vid"]))

    def test_project_boundaries_even_for_private_redline_and_history(self):
        first, path = project(self.hub, "甲")
        second, other = project(self.hub, "乙")
        secret = "内部代号" + str(Random(42).getrandbits(48))
        self.hub.record(first, "fact", secret, "保密数据", visibility="private",
                        constraint_level="redline", sync=False)
        self.hub.handoff(first, "实验", "内部交接", secret, visibility="private", sync=False)
        self.hub.record(second, "fact", "乙方材料", "公开样例", sync=False)
        self.assertIn(secret, compact(self.hub.recall(workspace_path=str(path))))
        for mode in ("normal", "resume", "independent"):
            for query in ("", "内部代号"):
                result = self.hub.recall(workspace_path=str(other), query=query, mode=mode,
                                         include_global=True, include_superseded=True)
                self.assertNotIn(secret, compact(result))
                self.assertEqual([r["scope"] for r in result["items"]], [] if query else [second])
        self.assertNotIn(secret, compact(self.hub.meta(workspace_path=str(other))))

    def test_evidence_five_states_after_source_changes(self):
        scope, path = project(self.hub, "证据")
        source = path / "参数.txt"
        file = dict(kind="file", ref=source.name, digest=sha256(b"window=32").hexdigest())
        self.hub.record(scope, "fact", "窗口大小", "窗口为32",
                        evidence=[file, dict(kind="session", ref="首轮", revision="1"), dict(file, ref="../越界")],
                        sync=False)
        for content, status in [(b"window=32", "MATCH"), (b"window=64", "MISMATCH"), (None, "NOT_FOUND")]:
            if content is None:
                source.unlink()
            else:
                source.write_bytes(content)
            row, = self.hub.recall(scope)["items"]
            self.assertEqual(row["freshness"], "unchecked")
            self.assertEqual(verify_evidence_json(compact(row["evidence"]), path),
                             [status, "UNVERIFIABLE", "INVALID_REFERENCE"])

    def test_concurrent_assistants_deduplicate_same_fact(self):
        actors = ["codex", "antigravity", "work"]
        start = Barrier(len(actors))

        def write(actor):
            hub = Service(self.root)
            start.wait(timeout=10)
            return hub.record("实验", "fact", "采集周期", "采样间隔固定为十二秒", actor=actor, sync=False)

        with ThreadPoolExecutor(max_workers=len(actors)) as pool:
            results = list(pool.map(write, actors))
        winner, = [r for r in results if "mid" in r]
        for result in results:
            if result is not winner:
                self.assertEqual(result["status"], "near_duplicate")
                self.assertEqual([r["vuid"] for r in result["candidates"]], [winner["vuid"]])
        row, = self.hub.recall("实验", include_superseded=True)["items"]
        self.assertEqual(row["vuid"], winner["vuid"])


class SessionSource:
    """只替换来源宿主，历史正文仅在内存中，授权、绑定和接力均走 History。"""
    def __init__(self, hub, path, messages):
        self.path = path
        self.messages = messages
        self.history = History(hub, opener=self.open, profiles={"codex": hub.root},
                               executables={"codex": hub.root / "fixture.exe"})

    @contextmanager
    def open(self, source, profile, workspace, **kwargs):
        if source != "codex" or workspace != self.path or not kwargs["isolated"]:
            raise AssertionError("非预期的历史来源或工作区")
        yield self

    def identity(self):
        return "isolated-codex"

    def recent(self, limit):
        return [dict(id="first", title="实验安排", cwd=str(self.path), updated="1", revision="r1")]

    def read(self, candidate, limit, before_read):
        before_read()
        return dict(messages=[dict(m, text=m["text"][:limit]) for m in self.messages], truncated=False)


class SessionFlowTests(unittest.TestCase):
    def test_hidden_constraint_four_arms(self):
        hidden = "仅允许导出批次" + str(Random(42).getrandbits(48))
        visible = "整理实验报告"
        received = {}
        for group in "ABCD":
            with self.subTest(group=group), isolated() as root:
                hub = Service(Path(root))
                scope, path = project(hub, "协作")
                (path / "任务.txt").write_text(visible, encoding="utf-8")
                messages = [dict(role="user", text=hidden)]
                if group in "BD":
                    hub.record(scope, "fact", "任务", visible, sync=False)
                if group == "C":
                    hub.handoff(scope, "实验", "导出要求", messages[0]["text"], sync=False)
                reader = Service(Path(root))
                source = SessionSource(reader, path, messages)
                if group == "D":
                    source.history.refresh(scope=scope, force=True)

                args = dict(workspace_path=str(path))
                ordinary = reader.recall(**args, kinds=["fact", "decision", "preference"])
                self.assertEqual([r["body"] for r in ordinary["items"]], [visible] if group in "BD" else [])
                self.assertNotIn(hidden, compact(ordinary))
                disk = "".join(p.read_text("utf-8") for p in path.rglob("*") if p.is_file())
                self.assertEqual(disk, visible)
                resume = reader.recall(**args, mode="resume", _agent="antigravity")
                hint = dict(available=True, sources=["codex"]) if group == "D" else None
                self.assertEqual(resume.get("relay_hint"), hint)
                relay = source.history.relay(**args, agent="antigravity")
                self.assertEqual(relay["status"], "matched" if group == "D" else "unavailable")
                if group == "D":
                    self.assertEqual(relay["evidence"]["conversation"], "first")
                    self.assertEqual(relay["messages"], messages)
                    self.assertNotIn(hidden, compact(reader.recall(**args, include_superseded=True)))
                    _, other = project(hub, "旁支")
                    blocked = source.history.relay(workspace_path=str(other), agent="antigravity")
                    self.assertEqual(blocked["status"], "unavailable")
                    self.assertNotIn(hidden, compact(blocked))
                self.assertEqual([r["body"] for r in resume["items"] if r["kind"] == "handoff"],
                                 [hidden] if group == "C" else [])
                received[group] = hidden in compact([disk, resume, relay])
        self.assertEqual(received, dict(A=False, B=False, C=True, D=True))

    def test_relay_preserves_veto_and_never_promotes_rejected_plan(self):
        with isolated() as root:
            hub = Service(Path(root))
            scope, path = project(hub, "协作")
            old, current = "全量上传", "本地汇总"
            messages = [dict(role="assistant", text="建议" + old),
                        dict(role="user", text=f"否决{old}，改为{current}")]
            source = SessionSource(hub, path, messages)
            proposal = hub.record(scope, "decision", "上传方案", old, slot="upload", sync=False)
            rejected = hub.supersede(proposal["mid"], expected_vuid=proposal["vuid"],
                                     state="rejected", reason="用户否决", sync=False)
            hub.record(scope, "decision", "汇总方案", current, slot="summary", sync=False)
            source.history.refresh(scope=scope, force=True)
            relay = source.history.relay(workspace_path=str(path), agent="antigravity")
            self.assertEqual(relay["status"], "matched")
            self.assertEqual(relay["messages"], messages)
            self.assertEqual(relay["handoffs"], [])
            for mode in ("normal", "resume"):
                rows = hub.recall(scope, mode=mode)["items"]
                self.assertCountEqual([(r["body"], r["state"]) for r in rows],
                                      [(old, "rejected"), (current, "active")])
                hit, = hub.recall(scope, query=old, mode=mode)["items"]
                self.assertEqual((hit["vuid"], hit["state"]), (rejected["vuid"], "rejected"))
            self.assertEqual(hub.recall(scope, mode="independent", query=old,
                                        include_superseded=True)["items"], [])
