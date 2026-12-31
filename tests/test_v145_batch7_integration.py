"""跨端恢复与 V1.5 继承接收样例。所有身份、会话和项目均为合成数据。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from threading import Event
from unittest.mock import patch

from memhub import archive_backup, cloud_history, external_agent as external, external_ideas as channel
from memhub import models, prompts, rules_writer as rules
from memhub.briefing import render_l0_pointer
from memhub.cloud import Cloud
from memhub.dreaming import Dreaming
from memhub.models import HubError
from memhub.service import Service
from tests.common import HubCase, fixture_header
from tests.test_v145_batch5_steward_ideas import QUESTION, extract, session
from tests.test_v145_batch6_web_ideas import RW, WEB, setup_channel, target


def _digest(row):
    return sha256(row["body"].encode("utf-8")).hexdigest()


def inheritance_manifest(hub, backfill_mid):
    """升级前后均从公开读口采集。只存身份、摘要、来源、状态与限制，不另存正文。"""
    result = {}
    grants = external.get_agent(hub, WEB)["idea_grants"]
    for state in (None, "archived"):
        for item in hub.idea_search(state=state)["items"]:
            mid = item["mid"]
            for version in hub.idea_detail(mid)["history"]:
                row = hub.idea_detail(mid, vuid=version["vuid"])
                fields = ("mid", "vuid", "current_vuid", "scope", "state", "archived", "visibility",
                          "source", "tool", "proposer", "confirmed_by", "evidence", "meta_revision", "tags")
                grant = grants.get(mid)
                result[row["vuid"]] = dict({k: row[k] for k in fields}, digest=_digest(row),
                                            grant=grant if grant and grant["vuid"] == row["vuid"] else None,
                                            reason=version["reason"], historical_state=version["state"])
    record, = hub.timeline(mid=backfill_mid)["items"]
    change, = record["changes"]
    result[record["vuid"]] = dict(mid=record["mid"], vuid=record["vuid"], digest=_digest(record),
                                  source=record["actor"], state=record["state"], visibility=record["visibility"],
                                  occurred_at=change["occurred_at"], backfilled=change["backfilled"])
    conflict, = Cloud(hub).conflicts()["items"]
    for key in ("local_json", "remote_json"):
        branch = json.loads(conflict[key])
        for version in branch["versions"]:
            vuid = version["vuid"]
            result[vuid] = dict(mid=version["mid"], vuid=vuid, digest=_digest(version),
                                source=version["actor"], state=branch["memory"]["state"],
                                visibility=branch["memory"]["visibility"],
                                conflict=conflict["fingerprint"] if version == branch["versions"][-1] else None)
    return result


def build_v15_sample(case):
    """只通过 V1.4.5 入口造样。返回可供候选版本复验的基准与纯身份引用。"""
    hub = case.hub
    local, remote = Cloud(hub), Cloud(Service(case.root / "乙机"))
    for device in (local, remote):
        device.config(case.root / "合成共享目录")
    fork = hub.record("合成分歧", "fact", "观测方向", "未确定方向", sync=False)
    remote.pull(local.push()["snapshot_id"])
    branches = [device.hub.supersede(fork["mid"], expected_vuid=fork["vuid"], body=body, sync=False)
                for device, body in ((local, "向东观测"), (remote, "向西观测"))]
    local.pull(remote.push()["snapshot_id"])

    # 两个同名无目录项目，连标题和标签也相同。用 scope 区分临时视图中的两个主题。
    left, right = [hub.create_project("潮汐")["scope"] for _ in range(2)]
    options = dict(title="潮汐", tags=["潮汐"])
    initial = hub.idea_save("退潮时测盐度", **options)
    a = hub.idea_save("甲只测风向", scope=left, **options)
    b = hub.idea_save("乙只测水温", scope=right, **options)
    rolling = (initial["mid"], None)
    fixed = (initial["mid"], initial["vuid"])
    links = {left: [rolling, (a["mid"], None)], right: [rolling, fixed, (b["mid"], None)]}
    revised = hub.idea_save("退潮时分层测盐度", **target(initial))
    gone = hub.idea_save("取消这次观测")
    undone = hub.idea_manage(action="undo", request_id="撤销", **target(gone))
    backfill = hub.record(left, "fact", "旧观测", "十一月观测一次", visibility="private",
                          occurred_at="2026-11", backfilled=True, sync=False)

    archive = hub.archive
    archive.authorize("codex", True)
    chat = session("合成建议", ("assistant", "建议同步测气压"), ("user", "同意，请记下同步测气压"))
    archive.sync("codex", rows=[chat], account_sig="合成")
    cid = archive.recent_chats()["items"][0]["cid"]
    page = archive.conversation_chapter(cid, 1)
    refs = [dict(kind="session", ref=cid, revision=page["conversation"]["revision"],
                 seq=t["seq"], role=t["role"], snippet_hash=t["snippet_hash"]) for t in page["turns"]]
    ai = hub.idea_save("同步测气压", evidence=refs)
    setup_channel(case)
    web = channel.external_idea_save(hub, WEB, body="网页先记下潮位", request_id="网页")
    return dict(links=links, manifest=inheritance_manifest(hub, backfill["mid"]),
                initial=initial, revised=revised, a=a, b=b, ai=ai, refs=refs, web=web,
                undone=undone, branches=branches, backfill=backfill)


class InheritanceTests(HubCase):
    def test_v15_readonly_rehearsal(self):
        sample = build_v15_sample(self)
        links, before = sample["links"], sample["manifest"]
        left, right = links
        grants = external.get_agents(self.hub)
        # 同一只读连接前后比较，连先写后删的提炼任务、认领或正文复制也会留下提交信号。
        watchers = [self.enterContext(closing(sqlite3.connect(path.as_uri() + "?mode=ro",
                                                             uri=True, autocommit=True)))
                    for path in (self.hub.db.path, self.hub.archive.path)]

        def commits():
            return [db.execute("PRAGMA data_version").fetchone()[0] for db in watchers]

        versions = commits()
        reader = Service(self.root, initialize=False, writable=False)
        backfill = sample["backfill"]
        self.assertEqual(inheritance_manifest(reader, backfill["mid"]), before)
        projects = {p["scope"]: p["paths"] for p in reader.meta()["scopes"] if p["display_name"] == "潮汐"}
        self.assertEqual(projects, {left: [], right: []})

        def resolve(scope):
            return [reader.idea_detail(mid, vuid=vuid) for mid, vuid in links[scope]]

        old, new = sample["initial"], sample["revised"]
        self.assertEqual(old["mid"], new["mid"])
        self.assertEqual(old["scope"], "domain:ideas")
        self.assertEqual(reader.idea_search(tags=["潮汐"])["total"], 3)
        for scope, name in ((left, "a"), (right, "b")):
            scoped, = reader.idea_search(scope=scope, tags=["潮汐"])["items"]
            self.assertEqual(scoped["mid"], sample[name]["mid"])
        current, a = resolve(left)
        other, pinned, b = resolve(right)
        self.assertEqual((a["mid"], b["mid"]), (sample["a"]["mid"], sample["b"]["mid"]))
        self.assertEqual([v["vuid"] for v in current["history"]], [new["vuid"], old["vuid"]])
        self.assertEqual(current, other)
        self.assertEqual((current["vuid"], current["body"]), (new["vuid"], "退潮时分层测盐度"))
        self.assertEqual((pinned["vuid"], pinned["body"]), (old["vuid"], "退潮时测盐度"))
        with self.assertRaises(HubError):
            reader.idea_detail(a["mid"], vuid=old["vuid"])
        links[left].remove((old["mid"], None))
        self.assertEqual(resolve(left), [a])
        self.assertEqual(resolve(right), [other, pinned, b])

        ai = reader.idea_detail(sample["ai"]["mid"], original=True)
        self.assertEqual((ai["proposer"], ai["confirmed_by"], ai["evidence"]), ("ai", "user", sample["refs"]))
        self.assertEqual([e["role"] for e in ai["evidence"]], ["assistant", "user"])
        self.assertEqual(ai["body"], "建议同步测气压")
        web = sample["web"]
        item, = channel.external_idea_search(reader, WEB)["items"]
        self.assertEqual((item["mid"], item["vuid"]), (web["mid"], web["vuid"]))
        self.assertEqual(set(grants[WEB]["idea_grants"]), {web["mid"]})
        self.assertEqual([v for v, record in before.items() if record.get("grant")], [web["vuid"]])
        for name in ("revised", "a", "b", "ai", "web"):
            record = before[sample[name]["vuid"]]
            self.assertEqual(record["state"], "considering")
            self.assertEqual(record["visibility"], "shareable" if name == "web" else "private")
        self.assertIsNone(before[web["vuid"]]["confirmed_by"])
        undo = before[sample["undone"]["vuid"]]
        self.assertEqual((undo["reason"], undo["archived"]), ("undo", True))
        self.assertNotIn(undo["mid"], {r["mid"] for r in reader.idea_search()["items"]})
        row = before[backfill["vuid"]]
        self.assertEqual((row["occurred_at"], row["backfilled"], row["visibility"]), ("2026-11", True, "private"))
        conflict, = Cloud(reader).conflicts()["items"]
        self.assertEqual(conflict["entity_type"], "version_fork")
        self.assertEqual({vuid for vuid, row in before.items() if row.get("conflict") == conflict["fingerprint"]},
                         {r["vuid"] for r in sample["branches"]})
        self.assertFalse(reader.recall("合成分歧")["items"])
        links.clear()
        self.assertEqual(inheritance_manifest(self.hub, backfill["mid"]), before)
        self.assertEqual(external.get_agents(self.hub), grants)
        self.assertEqual(commits(), versions)


class CrossDeviceRecovery(HubCase):
    password = "七号合成换机口令"

    def setUp(self):
        super().setUp()
        self.directory = self.root / "共享"
        self.disk = self.root / "换机盘"
        self.new_root = self.root / "换机"
        self.cloud = Cloud(self.hub)
        self.cloud.config(self.directory)
        self.hub.archive.authorize("codex", True)

    def assert_closed(self, hub):
        agent = external.get_agent(hub, WEB)
        self.assertFalse(agent["enabled"])
        self.assertEqual(agent["idea_grants"], {})
        with self.assertRaises(HubError):
            channel.external_idea_search(hub, WEB)

    def test_saved_online_rebound_project_offline_fork_and_restore(self):
        folder = self.root.parent / "复用目录"
        folder.mkdir()
        self.hub.create_project("甲", str(folder))
        setup_channel(self, project_policies={"甲": RW})
        request = dict(scope="甲", body="哪些支流值得单独建模？", request_id="web")
        web = channel.external_idea_save(self.hub, WEB, **request)
        self.assertEqual(channel.external_idea_save(self.hub, WEB, **request), web)
        self.assertEqual(self.hub.idea_detail(web["mid"])["body"], request["body"])
        self.assertEqual(channel.external_idea_search(self.hub, WEB)["total"], 1)

        # 网页写入无会话凭据。只按确切来源合并本机摘录和管家提炼，不按相似正文猜测。
        row = session("local", ("user", QUESTION), cwd=str(folder))
        archive = self.hub.archive
        archive.sync("codex", rows=[row], account_sig="a")
        before, = archive.recent_chats()["items"]
        page = archive.conversation_chapter(before["cid"], 1)
        turn, = page["turns"]
        ref = dict(kind="session", ref=before["cid"], role="user", seq=turn["seq"],
                   revision=page["conversation"]["revision"], snippet_hash=turn["snippet_hash"])
        local = self.hub.idea_save(QUESTION, evidence=[ref], scope="甲")
        sent = []

        def classify(payload):
            sent.append(payload["cid"])
            return extract(payload)

        Dreaming(self.hub, classify).backfill()
        self.assertEqual(sent, [before["cid"]])
        self.assertEqual({r["mid"] for r in self.hub.idea_search(scope="甲")["items"]},
                         {local["mid"], web["mid"]})
        other = Cloud(Service(self.root / "离线端"))
        other.config(self.directory)
        other.pull(self.cloud.push()["snapshot_id"])
        self.assert_closed(other.hub)
        self.hub.unbind_project("甲")
        self.hub.create_project("乙", str(folder))
        self.assertEqual(archive.sync("codex", rows=[row], account_sig="a")["binding_conflict"], 1)
        self.assertEqual(archive.recent_chats()["items"][0]["scope"], "甲")
        self.assertFalse(self.hub.idea_search(scope="乙")["items"])

        self.hub.idea_save("本机修订", **target(web))
        self.assertFalse(channel.external_idea_search(self.hub, WEB)["items"])
        offline = other.hub.idea_save("离线修订", **target(web))
        remote = other.push()["snapshot_id"]
        warning = self.cloud.pull(remote)
        self.assertTrue(warning["confirmation_required"])
        merged = self.cloud.pull(remote, confirm_checkpoint=warning["checkpoint_token"])
        self.assertTrue(merged["merged"] and merged["has_open_conflicts"])
        self.assertEqual([r["mid"] for r in self.hub.idea_search()["items"]], [local["mid"]])
        with self.assertRaisesRegex(HubError, "冲突"):
            self.hub.backup_machine(self.disk, self.password)
        conflict, = self.cloud.conflicts()["items"]
        self.cloud.resolve(conflict["id"], "keep_remote")
        self.assertFalse(channel.external_idea_search(self.hub, WEB)["items"])
        self.hub.backup_machine(self.disk, self.password)
        archive_backup.restore_machine(self.disk, self.password, target_root=self.new_root)
        restored = Service(self.new_root)
        self.assert_closed(restored)
        self.assertEqual({r["mid"]: r["vuid"] for r in restored.idea_search(scope="甲")["items"]},
                         {web["mid"]: offline["vuid"], local["mid"]: local["vuid"]})
        self.assertEqual(restored.idea_detail(web["mid"])["visibility"], "private")
        self.assertFalse(restored.idea_search(scope="乙")["items"])
        self.assertFalse(restored.idea_detail(local["mid"], original=True)["body"])
        external.save_agent(restored, WEB, dict(enabled=True, account_label="合成甲",
                                                ideas=RW, project_policies={"甲": RW}))
        self.assertFalse(channel.external_idea_search(restored, WEB)["items"])

    def test_old_manifest_newer_journal_and_rescan(self):
        keep = "能否让支流共享一张图？"
        rows = [session("drop", ("user", QUESTION)), session("keep", ("user", keep))]
        archive = self.hub.archive
        archive.sync("codex", rows=rows, account_sig="a")
        Dreaming(self.hub, extract).backfill()
        entries = {r["title"]: r["mid"] for r in self.hub.idea_search()["items"]}
        self.assertEqual(set(entries), {QUESTION, keep})
        old = self.hub.record("global", "fact", "旧结论", "失效样本")
        snapshot = self.cloud.push()["snapshot_id"]
        backup = self.hub.backup_machine(self.disk, self.password)
        self.hub.supersede(old["mid"], expected_vuid=old["vuid"], body="本机已纠正")
        archive.record_tombstone("retracted_belief", QUESTION)
        archive.sync("codex", rows=rows, account_sig="a")
        Dreaming(self.hub, extract).backfill()
        self.assertEqual([r["mid"] for r in self.hub.idea_search()["items"]], [entries[keep]])
        view = cloud_history.history(self.cloud, snapshot, mid=old["mid"])
        with self.assertRaisesRegex(HubError, "遗忘"):
            cloud_history.restore(self.cloud, snapshot, old["mid"], old["vuid"], confirm=True,
                                  expected_sha256=view["zip_sha256"], expected_meta=view["current_meta"],
                                  expected_vuid=view["current_vuid"])

        # 已提交新墓碑、尚未切换清单时中断，恢复仍须读取独立日志。
        publish = archive_backup._publish_bytes

        def interrupt(path, *args, **kwargs):
            if path.name == "manifest.enc":
                raise OSError("清单发布前断电")
            publish(path, *args, **kwargs)

        with patch.object(archive_backup, "_publish_bytes", interrupt):
            with self.assertRaisesRegex(OSError, "清单发布前断电"):
                self.hub.backup_machine(self.disk)
        result = archive_backup.restore_machine(self.disk, self.password, target_root=self.new_root)
        self.assertGreater(result["clock"], backup["clock"])
        self.assertEqual(result["suppressed"], 2)
        restored = Service(self.new_root)
        self.assertFalse(restored.recall("global")["items"])
        self.assertEqual(restored.idea_detail(entries[keep])["body"], keep)
        raw = restored.idea_detail(entries[keep], original=True)
        self.assertEqual((raw["body"], raw["evidence"]), ("", []))
        self.assertTrue(raw["unavailable_reason"])
        with self.assertRaises(HubError):
            restored.idea_detail(entries[QUESTION])
        restored.archive.authorize("codex", True)
        restored.archive.sync("codex", rows=rows, account_sig="a")
        sent = []

        def inspect(payload):
            sent.extend(t["text"] for t in payload["turns"])
            return extract(payload)

        dream = Dreaming(restored, inspect)
        dream.retry_failed(include_restored=True)
        dream.backfill()
        self.assertEqual(sent, [keep])
        self.assertEqual([r["mid"] for r in restored.idea_search()["items"]], [entries[keep]])
        self.assert_closed(restored)

    def test_missing_host_skipped_cache_and_interrupted_publication(self):
        source = self.root.parent / "旧宿主"
        source.mkdir()
        prompts.set_host_root(self.root, "codex", source)
        setup_channel(self)
        channel.external_idea_save(self.hub, WEB, body="网页留存", request_id="online")
        row = session("cached", ("user", QUESTION))
        self.hub.archive.sync("codex", rows=[row], account_sig="a")
        Dreaming(self.hub, extract).backfill()
        self.hub.record("global", "fact", "模拟敏感缺项", fixture_header())
        backup = self.hub.backup_machine(self.disk, self.password)
        self.assertEqual(backup["omitted_caches"], dict(dream_batch=1, dream_extract=1))
        self.assertTrue(backup["cache_reason"])
        self.assertEqual(backup["skipped"], ["memory"])
        self.assertFalse(self.hub.verify_recovery(self.disk, self.password)["verified_recovery"])
        source.rmdir()
        with patch.object(archive_backup, "_publish_bytes", side_effect=OSError("新根发布前断电")):
            with self.assertRaisesRegex(OSError, "新根发布前断电"):
                archive_backup.restore_machine(self.disk, self.password, target_root=self.new_root)
        self.assertFalse(list(self.new_root.iterdir()))
        result = archive_backup.restore_machine(self.disk, self.password, target_root=self.new_root)
        self.assertEqual(result["omitted_caches"], backup["omitted_caches"])
        self.assertEqual(result["skipped"], ["memory"])
        self.assertEqual(result["pending_rebind"]["status"], "pending_rebind")
        restored = Service(self.new_root)
        self.assertFalse(restored.local_state.read()["host_roots"])
        self.assertFalse(restored.archive.grants())
        self.assert_closed(restored)
        self.assertEqual(restored.idea_search()["total"], 2)
        with restored.archive._read() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM dream_extract").fetchone()[0], 0)
        restored.archive.authorize("codex", True)
        restored.archive.sync("codex", rows=[row], account_sig="a")
        dream = Dreaming(restored, lambda _: self.fail("恢复后自动重跑了旧会话"))
        self.assertEqual(dream.backfill()["earliest_gap"]["error_code"], "RESTORED")
        self.assert_closed(restored)

    def test_restored_root_interrupted_merge_resumes_without_regrant(self):
        setup_channel(self)
        web = channel.external_idea_save(self.hub, WEB, body="只授权原机", request_id="online")
        local = self.hub.idea_save("待核的本机灵感")
        self.hub.backup_machine(self.disk, self.password)
        archive_backup.restore_machine(self.disk, self.password, target_root=self.new_root)
        new = Cloud(Service(self.new_root))
        new.config(self.directory)
        self.assert_closed(new.hub)
        remote = self.hub.idea_save("原机新写的灵感")
        sid = self.cloud.push()["snapshot_id"]
        warning = new.pull(sid)
        self.assertEqual(warning["private_count"], 1)

        def interrupt(stage):
            if stage == "pull_db":
                raise RuntimeError("替换后断电")

        with patch.object(models, "fault_hook", interrupt), self.assertRaisesRegex(RuntimeError, "替换后断电"):
            new.pull(sid, confirm_checkpoint=warning["checkpoint_token"])
        reopened = Cloud(Service(self.new_root))
        self.assertTrue(reopened.status()["pending_pull"])
        self.assert_closed(reopened.hub)
        before = set(self.directory.rglob("*.zip"))
        self.assertTrue(reopened.pull(sid)["already_included"])
        self.assertEqual(set(self.directory.rglob("*.zip")), before)
        state = reopened.status()
        self.assertFalse(state["pending_pull"])
        self.assertEqual(set(state["pending_merge_parents"]), {sid, state["base_snapshot_id"]})
        self.assertEqual({r["vuid"] for r in reopened.hub.idea_search()["items"]},
                         {web["vuid"], local["vuid"], remote["vuid"]})
        self.assert_closed(reopened.hub)

    def test_inflight_model_reply_after_revocation_never_reaches_cache(self):
        archive = self.hub.archive
        archive.sync("codex", rows=[session("transit", ("user", QUESTION))], account_sig="a")
        sent, resume = Event(), Event()
        calls = []

        def delayed(payload):
            calls.append(payload["cid"])
            sent.set()
            self.assertTrue(resume.wait(15))
            return extract(payload)

        dream = Dreaming(self.hub, delayed)
        with ThreadPoolExecutor(max_workers=1) as pool:
            inflight = pool.submit(dream.backfill)
            try:
                self.assertTrue(sent.wait(15))
                with archive._read() as db:
                    self.assertEqual(db.execute("SELECT stage FROM dream_batch").fetchone()[0], "sent_unknown")
                archive.authorize("codex", False)
            finally:
                resume.set()
            inflight.result(timeout=15)
        dream.backfill()
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.hub.idea_search()["items"])
        self.assertFalse(archive.recent_chats()["items"])
        with archive._read() as db:
            for table in ("dream_extract", "dream_events", "dream_progress"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0, table)

    def test_concurrent_revocation_blocks_projection_replay_and_legacy_entry(self):
        self.hub.create_project("甲")
        setup_channel(self, allowed_scopes=["甲"], project_policies={"甲": RW})
        request = dict(scope="甲", body="仅授权特定版本的候选", request_id="retry")
        row = channel.external_idea_save(self.hub, WEB, **request)
        self.assertEqual(channel.external_idea_search(self.hub, WEB)["total"], 1)
        old = self.cloud.push()["snapshot_id"]
        self.assertFalse(cloud_history.history(self.cloud, old)["items"])
        with self.assertRaises(HubError):
            cloud_history.history(self.cloud, old, mid=row["mid"])
        entered, resume = Event(), Event()
        project = channel._project

        def delayed(item, clean):
            result = project(item, clean)
            entered.set()
            self.assertTrue(resume.wait(15))
            return result

        with patch.object(channel, "_project", delayed), ThreadPoolExecutor(max_workers=1) as pool:
            reading = pool.submit(channel.external_idea_search, self.hub, WEB)
            try:
                self.assertTrue(entered.wait(15))
                external.save_agent(self.hub, WEB, dict(enabled=False))
                self.assert_closed(self.hub)
                external.save_agent(self.hub, WEB, dict(enabled=True))
            finally:
                resume.set()
            with self.assertRaises(HubError) as denied:
                reading.result(timeout=15)
            self.assertEqual(denied.exception.code, "FORBIDDEN")
        self.assertEqual(channel.external_idea_search(self.hub, WEB)["total"], 0)
        with self.assertRaises(HubError):
            channel.external_idea_save(self.hub, WEB, **request)
        with self.assertRaises(HubError):
            external.external_timeline(self.hub, WEB, mid=row["mid"])
        self.assertFalse(external.external_recall(self.hub, WEB, scope="甲")["items"])
        self.assertEqual(self.hub.idea_detail(row["mid"])["body"], request["body"])

    def test_host_residue_preview_preserves_concurrent_edit(self):
        host = self.root.parent / "宿主"
        host.mkdir()
        prompts.set_host_root(self.root, "codex", host)
        self.hub.create_project("已撤项目")
        prior = render_l0_pointer(self.hub)
        self.assertIn("已撤项目", prior)
        path = host / "AGENTS.md"
        before = f"独立前言\n<!-- MEMOBRIDGE:L0:START -->\n{prior}\n<!-- MEMOBRIDGE:L0:END -->\n".encode()
        path.write_bytes(before)
        self.hub.archive_project("已撤项目")
        self.hub.idea_save("不能投递的候选内容")
        current = render_l0_pointer(self.hub)
        self.assertNotIn("已撤项目", current)
        self.assertNotIn("不能投递", current)
        rules.set_policy(self.hub, "strict")
        plan = rules.propose_or_apply(self.hub, host_id="codex", zone="l0", content=current,
                                      change="explicit", reason="核对旧托管区残留")
        self.assertEqual(plan["status"], "proposed")
        self.assertIn("已撤项目", str(plan["hunks"]))
        self.assertEqual(path.read_bytes(), before)
        edited = before.replace(prior.encode(), "用户刚保存的内容".encode())
        path.write_bytes(edited)
        with self.assertRaises(HubError) as conflict:
            rules.confirm(self.hub, plan["op_id"])
        self.assertEqual(conflict.exception.code, "RULE_CONFLICT")
        self.assertEqual(path.read_bytes(), edited)
