"""本机两阶段回顾。executor(payload) 返回结构化字典，调用期间不持数据库锁。

模型协议 v2 优先按回合号定位，兼容唯一匹配的旧式原话。正文、角色和时间取自原始证据。
action=fade 表示停止沿用这个槽。
普通回顾仅派生本机线索。灵感经原话核验后走独立私有保存路径。
"""
import json
import re

from . import dream_ideas, dream_reference, dream_store, dream_writeback
from .archive_index import rebuild_conversation_indexes
from .archive import TombstoneFilter, _hash, binding_status, _SOURCE_OK
from .consolidation import (FORMAT, CANDIDATES, bind, claims, clean_turns, novelty, ordinary_quote,
                            needs_review, select_slots, superseded)
from .evidence import MATCH, verify_evidence
from .search import LOCAL_RECALL_SQL, OUTBOUND_SQL, _filters
from .config import data_path
from .coordination import read_state, save_state
from .db import file_lock
from .local_state import unique_keys
from .models import HubError, compact, diagnostic_error, invalid, normalize_runtime_errors, now


_NOISE = re.compile(
    r"(?ms)^```(?:log|console|stdout|stderr)\b.*?^```|"
    r"^(?:\[tool\]|<tool_result>|Command: |Exit code: |Wall time: |"
    r'\{"(?:jsonrpc|tool_call_id|receipt_id)":)[^\n]*')


_JSON_FENCE = re.compile(r"^[ \t]*```(?:json)?[ \t]*\r?\n(.*?)^[ \t]*```[ \t]*\r?$",
                         re.IGNORECASE | re.MULTILINE | re.DOTALL)
_JSON_BOUNDARY = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\]]', re.DOTALL)


def _clean(turns, revision=None):
    yield from clean_turns(turns, _NOISE, revision)


def _decode_response(text, container=dict):
    if isinstance(text, str):
        fences = [m.group(1) for m in _JSON_FENCE.finditer(text)]
        for source in (*fences, text):
            stack = []
            for match in _JSON_BOUNDARY.finditer(source):
                token = match.group()
                if token in ("{", "["):
                    if not stack:
                        start = match.start()
                    stack.append("}" if token == "{" else "]")
                elif token in ("}", "]") and stack:
                    if token != stack.pop():
                        stack.clear()
                    elif not stack:
                        try:
                            value = json.loads(source[start:match.end()], object_pairs_hook=unique_keys)
                            compact(value).encode("utf-8")
                        except (ValueError, RecursionError):
                            continue
                        if isinstance(value, container):
                            return value
    raise HubError("CLI_ERROR", "回顾执行器返回无效 JSON")


class Extraction(dict):
    """本机校验完成的结果，禁止将 JSON 中的 verified 当作复核回执。"""


class DreamBatch(dict):
    """路由由本轮调用方实时提供，本地复核状态不进入模型输入。"""

    def __init__(self, dream, previous, *, resume=None, **fields):
        super().__init__(fields)
        self.dream = dream
        self.previous = previous
        self.resume = resume
        self.context = []
        self.references = []


def _extract(response, turns, *, strict=False):
    if isinstance(response, str):
        response = _decode_response(response)
    if not isinstance(response, dict):
        invalid("回顾执行器须返回对象")
    if strict or "format_version" in response:
        if type(response.get("format_version")) is not int or response["format_version"] != FORMAT:
            invalid("回顾格式版本无效")
        strict = True
    end = max(t["event_time"] for t in turns)
    raw = Extraction(format_version=FORMAT, event_time=end)
    words = response.get("keywords", [])
    if isinstance(words, str):
        words = re.split(r"[,，、]", words)
    if not isinstance(words, list):
        invalid("关键词格式错误")
    cleaned = []
    for word in words:
        if isinstance(word, dict):
            word = next((v for key in ("text", "keyword", "name", "value")
                         if isinstance(v := word.get(key), str) and v.strip()), "")
        if isinstance(word, str) and word.strip():
            cleaned.append(word.strip())
    raw["keywords"] = list(dict.fromkeys(cleaned))[:6]
    if len(raw["keywords"]) < 3:
        invalid("回顾需提供 3–6 个概念关键词")
    by_slot = {}
    for kind in CANDIDATES:
        values = response.get(kind, [])
        raw[kind] = []
        if strict and not isinstance(values, list):
            invalid("回顾条目须为数组")
        if values is None:
            continue
        for obj in values if isinstance(values, list) else [values]:
            obj = {"text": obj} if isinstance(obj, str) else obj
            if (not isinstance(obj, dict)
                    or any(obj.get(key) is not None and not isinstance(obj[key], str)
                           for key in ("action", "condition", "slot", "target_scope"))):
                invalid("回顾条目字段无效")
            if obj.get("review") is not None and type(obj["review"]) is not bool:
                invalid("回顾条目内容或复核标记无效")
            turn = bind(obj, turns, kind, strict=strict)
            if not turn:
                continue
            text = turn["text"]
            action = (obj.get("action") or "merge").strip().lower()
            if action not in ("merge", "fade"):
                invalid("回顾操作无效")
            slot = obj.get("slot") or _hash(text)
            review = (bool(obj.get("review")) or kind == "dormant_candidates"
                      or action == "fade" or kind not in ("tentative_idea", "ai_suggestion")
                      and (novelty(turn) == "REVIEW" or superseded(turn, turns)))
            source = {k: turn[k] for k in ("cid", "seq", "role", "revision", "snippet_hash")}
            item = dict(text=text, slot=slot, event_time=turn["event_time"], source=source,
                        action=action, review=review, verified=not review)
            if kind == "dormant_candidates":
                tags = obj.get("tags")
                if tags is None:
                    tags = raw["keywords"]
                if isinstance(tags, str):
                    tags = [tags]
                if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
                    invalid("触发标签格式错误")
                condition = obj.get("condition") or ""
                if condition and condition not in text:
                    continue
                item.update(tags=tags, condition=condition, target_scope=obj.get("target_scope"))
            raw[kind].append(item)
            if kind in ("fact", "decision", "experience", "dormant_candidates"):
                by_slot.setdefault(slot, []).append(item)
    # 同一回合不得由模型重复申报为工作依据，也不为已识别的灵感另起事实复核。
    isolated = {item["source"]["seq"] for item in raw["tentative_idea"]}
    isolated.update(t["seq"] for t in turns if t["role"] == "user" and
                    dream_reference.confirmation(t["text"]) and
                    (raw["ai_suggestion"] or "第" in t["text"]))
    for kind in ("fact", "decision", "experience", "dormant_candidates"):
        raw[kind] = [i for i in raw[kind] if i["source"]["seq"] not in isolated]
    for items in by_slot.values():
        if len({(i["text"], i["action"]) for i in items}) > 1:
            for item in items:
                item.update(review=True, verified=False)
    return raw


def _chapter_failure(exc):
    return (not getattr(exc, "runtime_state", None) and not getattr(exc, "before_dispatch", False)
            and (isinstance(exc, TimeoutError)
                 or isinstance(exc, HubError)
                 and exc.code in ("CLI_ERROR", "INVALID_ARGUMENT", "INPUT_TOO_LARGE", *dream_store.UNKNOWN_RESULTS)))


def _index_keywords(db, cid, chapter, words):
    # 模型运行期间可能发生改名。索引使用当前事务中的标题和原话，不复用旧快照。
    db.execute("UPDATE chapters SET keywords_json=?, generated_by='dreaming' WHERE cid=? AND seq=?",
               (compact(words), cid, chapter))
    rebuild_conversation_indexes(db, cid, chapter)


class Dreaming:
    def __init__(self, hub, executor=None, *, shared_routes=()):
        self.hub = hub
        self.archive = hub.archive
        self.executor = executor
        self.shared_routes = frozenset(shared_routes)
        self.path = data_path(hub.root, "data", "steward", "backfill.json")

    def _access(self):
        return self.archive.grants(), self.hub.local_state.project_snapshot()

    def _targets(self, scope, projects):
        return sorted(dst for src, dst in self.shared_routes if scope and src == scope and dst != scope
                      and dst not in projects["archived_scopes"]
                      and projects["primary_workspace"].get(dst)
                      and projects["path_to_scope"].get(projects["primary_workspace"][dst]) == dst)

    def _binding(self, row, access=None):
        grants, projects = access or self._access()
        scope, cwd = row["scope"], row["cwd"]
        if (scope in projects["archived_scopes"]
                or binding_status(projects, cwd, scope, row["created_at"], row["meta_json"]) == "historical"):
            return None
        paths = projects["primary_workspace"]
        revisions = projects["binding_revisions"]
        identity = [FORMAT, row["cid"], scope, cwd, revisions.get(cwd), row["platform"],
                    row["surface"], row["account_sig"], grants.get(row["platform"])]
        if owner := json.loads(row["meta_json"]).get("owner_hash"):
            identity.append(owner)
        source = _hash(identity)
        routes = [(dst, paths[dst], revisions.get(paths[dst])) for dst in self._targets(scope, projects)]
        return source + ":" + _hash(routes)

    def _revision(self, row, access=None):
        binding = row["binding"] if "binding" in row.keys() else self._binding(row, access)
        if binding:
            source, routes = binding.split(":")
            return _hash([source, row["content_hash"], dream_store.POLICY]) + ":" + routes

    def _eligible(self):
        where, args = self.archive._filter(None, None)
        # 撤权后重新绑定账号，旧账号的内容不能进入新执行器。
        args.append(compact(self.archive.grants()))
        return where + f""" AND c.status!='source_unavailable' AND {_SOURCE_OK}
            AND NOT EXISTS(SELECT 1 FROM tombstones
            WHERE target_key IN (c.cid,c.content_hash) OR fingerprint=c.content_hash)""", args

    def progress(self):
        state = read_state(self.path) or {}
        if self.archive.path.exists():
            with self.archive._read() as db:
                state.update(dream_store.summary(db))
        return normalize_runtime_errors({"paused": False, "failed": 0, "last_failure": None} | state)

    def _state(self, **updates):
        from .steward import _group_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.path.with_suffix(".lock")):
            data = self.progress()
            data.setdefault("cursor", None)
            data.update(updates)
            model_revision = (read_state(_group_path(self.hub)) or {}).get("model_revision")
            if data.get("error_revision") != model_revision or not data.get("current_error"):
                data.update(error=None, current_error=None)
            data = normalize_runtime_errors(data)
            save_state(self.path, data)
            return data

    def invalidate_error(self):
        if self.path.exists():
            self._state()

    def pause(self):
        return self._state(paused=True)

    def resume(self):
        return self._state(paused=False)

    def preserve(self, cid, seq):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.path.with_name("dreaming.lock")):
            return dream_writeback.preserve(self, cid, seq)

    def retry_failed(self, *, include_restored=False):
        if type(include_restored) is not bool:
            invalid("是否复核换机恢复的原话必须明确指定")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.path.with_name("dreaming.lock")):
            with self.archive._write() as db:
                if include_restored:
                    db.execute("""DELETE FROM dream_progress WHERE cid IN (
                               SELECT cid FROM dream_batch WHERE error_code='RESTORED')""")
                db.execute("""UPDATE dream_batch SET stage='pending',error_code=NULL
                           WHERE stage='failed' OR (? AND error_code='RESTORED')""",
                           (include_restored,))
            return self._queue(retry_failed=True)[1]

    def _queue(self, *, retry_failed=False, resume=False):
        from .steward import _settings
        strong = _settings(self.hub)[1]["L3"]
        where, args = self._eligible()
        with self.archive._read() as db:
            active = {r[0] for r in db.execute("""SELECT cid FROM dream_batch
                      WHERE stage IN ('archived','pending') OR (? AND error_code='REVIEW_DISABLED')""",
                      (strong["enabled"],))}
            failures = db.execute("""SELECT b.cid,b.chapter,b.stage,b.error_code,
                       b.binding,b.attempted_at,b.result_ref,x.raw_extract
                       FROM dream_batch b JOIN conversations c USING(cid)
                       LEFT JOIN dream_extract x ON b.stage='sent_unknown' AND b.cid=x.cid
                       AND b.start_seq=x.seq AND b.fingerprint=x.content_hash
                       WHERE b.stage IN ('failed','sent_unknown') AND b.input_revision=c.content_hash
                       ORDER BY b.start_seq DESC""").fetchall()
            gaps = {r["cid"]: r for r in failures}
            retry = {r["cid"] for r in failures if resume and dream_store.retryable(r)}
            active.update(r["cid"] for r in failures if dream_store.received(r))
            holds = {r[0] for r in db.execute("""SELECT cid FROM dream_batch b JOIN conversations c USING(cid)
                     WHERE stage='needs_review' AND b.input_revision=c.content_hash""")}
            restored = {r[0] for r in db.execute("""SELECT cid FROM dream_batch b JOIN conversations c USING(cid)
                        WHERE error_code='RESTORED' AND b.input_revision=c.content_hash""")}
            rows = db.execute(f"""SELECT c.*,d.revision FROM conversations c
                LEFT JOIN dream_progress d USING(cid) WHERE {where}
                ORDER BY c.updated_at DESC,c.cid""", args).fetchall()
            # 缺页可在内容版本不变时补齐。仅复查已知缺口，避免全库重复扫描原文。
            missing_pages = {r["cid"] for r in rows if (r["revision"] or "").startswith("gap:")
                             and dream_store.coverage_gap(db, r["cid"])}
        failed = {} if retry_failed else self.progress().get("failed_sessions", {})
        access = self._access()
        rows = [dict(r, binding=b) for r in rows if (b := self._binding(r, access))]
        waiting = holds | {r["cid"] for r in rows if r["revision"] == "review:" + self._revision(r)}
        for row in rows:
            cid = row["cid"]
            gap = gaps.get(cid)
            if (gap and gap["binding"] == row["binding"]
                    and failed.get(cid, {}).get("revision") != self._revision(row)):
                failed[cid] = dict(cid=cid, revision=self._revision(row), chapter=gap["chapter"],
                                   at=gap["attempted_at"], code=gap["error_code"], stage="extract")

        # V1 的原文指纹只证明已处理，不升级为可供 _merged 发布的 V2 证据。
        uncovered = [r for r in rows if (r["cid"] not in restored or r["cid"] in active)
                     and not (r["cid"] in missing_pages and r["revision"] == "gap:" + self._revision(r))
                     and r["revision"] != r["content_hash"]
                     and r["revision"] != self._revision(r)
                     and (strong["enabled"] or r["revision"] != "review:" + self._revision(r))]
        # 旧单文件只能表示最后一次复核，不能证明新版区间覆盖。
        if (legacy := self.path.with_name("review_pending.json")).exists():
            legacy.unlink()
        skipped = {r["cid"]: f for r in uncovered if r["cid"] not in retry and (f := failed.get(r["cid"]))
                   and f.get("revision") == self._revision(r)
                   and (f.get("stage") != "review" or f.get("review_policy") == _hash(strong))}
        self._retry_review = {r["cid"] for r in uncovered if r["cid"] not in skipped
                              and failed.get(r["cid"], {}).get("stage") == "review"}
        pending = [r for r in uncovered if r["cid"] not in skipped or r["cid"] in active]
        # 先处理尚未尝试的会话，避免反复失败的来源独占本轮名额。
        pending.sort(key=lambda r: r["cid"] in retry)
        unresolved = {r["cid"] for r in uncovered}
        uncovered_ids = restored | unresolved | missing_pages
        incomplete = waiting | unresolved
        fully_covered = sum(r["cid"] not in incomplete for r in rows)
        return pending, self._state(fully_covered=fully_covered,
                                    covered=sum(r["cid"] not in uncovered_ids for r in rows),
                                    pending=len(pending), backlog=len(waiting | {r["cid"] for r in pending}),
                                    failed_sessions=skipped, failed=len(skipped), pending_review=len(waiting),
                                    cursor=pending[0]["cid"] if pending else None,
                                    **(dict(error=None, current_error=None) if retry_failed else {}))

    def backfill(self, limit=3, *, idle=lambda: True):
        """每个空闲节拍至多处理 limit 个会话。游标以已提交指纹重新校准。"""
        if type(limit) is not int or limit < 1:
            invalid("批量上限必须是正整数")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.path.with_name("dreaming.lock")):
            from .steward import _settings
            _, routes, _, saved = _settings(self.hub)
            revision = saved.get("model_revision")
            stage = "queue"
            state, completed = None, set()
            self._remaining_batches = 6

            def describe(exc, stage):
                level = getattr(exc, "model_level", "L2")
                error = dict(diagnostic_error(exc), platform=routes[level]["platform"], level=level, stage=stage)
                return normalize_runtime_errors(dict(current_error=error))["current_error"]

            try:
                self.archive.initialize()
                dream_writeback.reconcile(self)
                dream_ideas.reconcile(self)
                pending, state = self._queue(resume=True)
                failed = state["failed_sessions"]
                if not pending and not state["paused"] and not state["failed"]:
                    return self._state(error=None, current_error=None, last_success=now())
                for row in pending[:limit]:
                    if (read_state(self.path) or {}).get("paused") or not idle():
                        break
                    stage = "extract"
                    try:
                        if not self._stage_one(row, idle):
                            continue
                        stage = "integrate"
                        if self._stage_two(row):
                            completed.add(row["cid"])
                            failed.pop(row["cid"], None)
                            self._state(last_success=now(), **({} if failed else dict(error=None, current_error=None)))
                    except (HubError, TimeoutError) as exc:
                        if isinstance(exc, HubError) and (exc.code in ("CANCELLED", "LOCK_TIMEOUT")
                                or getattr(exc, "runtime_state", None) in ("paused_quota", "cooldown")):
                            break
                        if stage != "extract" or getattr(exc, "chapter", None) is None or not _chapter_failure(exc):
                            raise
                        error = describe(exc, getattr(exc, "dream_stage", stage))
                        cid = row["cid"]
                        summary = dict(error, cid=cid, chapter=getattr(exc, "chapter", None), at=now())
                        failed[cid] = dict(summary, revision=self._revision(row), review_policy=_hash(routes["L3"]))
                        self._state(failed_sessions=failed, failed=len(failed), last_failure=summary,
                                    error=error["message"], current_error=error, last_error=error,
                                    error_revision=revision)
                stage = "queue"
                return self._queue()[1]
            except Exception as exc:
                error = describe(exc, getattr(exc, "dream_stage", stage))
                progress = {}
                if state is not None:
                    remaining = [r for r in pending if r["cid"] not in completed | failed.keys()]
                    progress.update(pending=len(remaining),
                                    covered=state["covered"] + len(completed),
                                    cursor=remaining[0]["cid"] if remaining else None)
                self._state(error=error["message"], current_error=error, last_error=error,
                            error_revision=revision, **progress)
                raise

    def _valid(self, db, row):
        where, args = self._eligible()
        current = db.execute(f"SELECT c.* FROM conversations c WHERE {where} AND cid=? AND content_hash=?",
                             [*args, row["cid"], row["content_hash"]]).fetchone()
        return bool(current and self._binding(current) == row["binding"])

    def _valid_turns(self, db, payload):
        stones = TombstoneFilter(db.execute("SELECT kind,target_key,fingerprint,reason FROM tombstones"))
        for t in payload["turns"]:
            ref = dream_reference.resolve(db, payload["cid"], t, stones)
            if isinstance(ref, str) and t["seq"] not in payload.batch["issues"]:
                return False
            if isinstance(ref, list) and ref[0] not in payload.references + payload["turns"]:
                return False
        for turn in (*payload["turns"], *payload.context, *payload.references):
            source = db.execute("SELECT * FROM turns WHERE cid=? AND seq=?",
                                (payload["cid"], turn["seq"])).fetchone()
            if (not source or list(_clean([source], payload["content_hash"])) != [turn]
                    or stones.blocks_dream(turn["text"], turn["snippet_hash"])):
                return False
        return True

    def _known(self, scope, turns, suppressed):
        from .eligibility import Eligibility
        with self.hub.db.read_strict() as db:
            gate = Eligibility(self.hub, db, scope, stones=suppressed)
            where, args = _filters(db, scope or "global", True, None, (), now(), LOCAL_RECALL_SQL, gate.sql)
            rows = db.execute(f"""SELECT m.slot,v.title,v.body,v.evidence_json
                FROM memory m JOIN current_version v USING(mid)
                WHERE {where} AND m.slot IS NOT NULL AND m.state IN ('active','implemented')
                AND m.visibility='shareable' ORDER BY m.slot,v.title""", args)
            return select_slots(turns, rows)

    def _payload(self, row, batch, previous, stones):
        turns = batch["turns"]
        payload = DreamBatch(self, previous, resume=batch.get("raw"), format_version=FORMAT,
            cid=row["cid"], content_hash=row["content_hash"], binding=row["binding"],
            scope=row["scope"], chapter=batch["chapter"], turns=turns,
            known_slots=self._known(row["scope"], turns, stones),
            target_scopes=self._targets(row["scope"], self.hub.local_state.project_snapshot()))
        payload.references = batch["references"]
        payload.batch = batch
        return payload

    def _plan(self, db, row, stones, routes):
        """先登记全部缺口。已确认的区间不与新增尾部重新装箱。"""
        from .steward import dream_prompt
        from .consolidation import review_prompt
        cid = row["cid"]
        chapters = list(db.execute("SELECT * FROM chapters WHERE cid=? ORDER BY seq", (cid,)))
        old = {b["start_seq"]: dict(b) for b in db.execute(
            """SELECT b.*,x.raw_extract FROM dream_batch b LEFT JOIN dream_extract x
               ON x.cid=b.cid AND x.seq=b.start_seq AND x.content_hash=b.fingerprint
               WHERE b.cid=? AND (b.policy=? OR b.stage='sent_unknown' OR b.error_code='RESTORED')""",
               (cid, dream_store.POLICY))}
        # 重分章不能解除未知发送状态，预扣次数只算一次。
        starts = {chapter["start_seq"] for chapter in chapters}
        for prev in list(old.values()):
            i, j = prev["start_seq"], prev["end_seq"]
            if prev["error_code"] == "RESTORED":
                if prev["fingerprint"] != dream_store.restored_digest(db, cid, i, j):
                    del old[i]
                    continue
            elif prev["stage"] != "sent_unknown":
                continue
            for k in range(i+1, j+1):
                if k in starts:
                    old[k] = dict(prev, sent_turns=0)
        l2, l3 = routes["L2"], routes["L3"]
        source = _hash([row["platform"], row["surface"], row["account_sig"],
                        json.loads(row["meta_json"]).get("owner_hash"), row["binding"].partition(":")[0]])
        batches, clean = [], {}
        history = dream_reference.Dialogue()
        for chapter in chapters:
            start, end = chapter["start_seq"], chapter["end_seq"]
            rows = db.execute("SELECT * FROM turns WHERE cid=? AND seq BETWEEN ? AND ? ORDER BY seq",
                              (cid, start, end))
            refs, hashes = {}, {}
            for t in rows:
                n = t["seq"]
                blocked = stones.blocks_dream(t["text_body"], t["snippet_hash"])
                hashes[n] = _hash([n, t["role"], t["snippet_hash"], t["created_at"], blocked])
                turn = next(_clean([t], row["content_hash"]), None)
                if turn and not blocked and not stones.blocks_dream(turn["text"], turn["snippet_hash"]):
                    clean[n] = turn
                    ref = dream_reference.resolve(db, cid, turn, stones, history=history)
                    if ref:
                        refs[n] = ref
                history.add_row(t, stones)

            def interval(i, j):
                turns = [clean[k] for k in range(i, j+1) if k in clean]
                prior = {t["seq"]: t for k in range(i, j+1) if isinstance(refs.get(k), list)
                         for t in refs[k] if t["seq"] < i}
                issues = {k: refs[k] for k in range(i, j+1) if isinstance(refs.get(k), str)}
                # 存量档案缺页也要留下待核批次，缺失位置不能与任何真实回合共用指纹。
                issues.update((k, "REFERENCE_TRUNCATED") for k in range(i, j+1) if k not in hashes)
                keys = [hashes.get(k) for k in range(i, j+1)]
                dependency = [(k, t["role"], t["snippet_hash"]) for k, t in prior.items()]
                digest = _hash([row["binding"], keys, dependency, issues, dream_store.POLICY])
                return dict(cid=cid, chapter=chapter["seq"], start_seq=i, end_seq=j,
                            source_revision=source, binding=row["binding"], input_revision=row["content_hash"],
                            fingerprint=digest, policy=dream_store.POLICY, hashes=keys, turns=turns,
                            references=list(prior.values()), issues=issues, stage="pending", error_code=None,
                            attempted_at=None, result_ref=None, sent_turns=0, pending_write=0,
                            request_key=None, write_ref=None)

            def fits(batch):
                if not any(t["role"] == "user" for t in batch["turns"]):
                    return True
                payload = self._payload(row, batch, {}, stones)
                if len(dream_prompt(payload, l2["max_chars"])) > l2["max_chars"]:
                    return False
                return not l3["enabled"] or len(review_prompt(dict(
                    scope=row["scope"], turns=payload.references + payload["turns"]))) <= l3["max_chars"]

            saved = {}
            for i in range(start, end+1):
                prev = old.get(i)
                if not prev:
                    continue
                j = min(end, prev["end_seq"])
                if prev["error_code"] == "RESTORED":
                    b = interval(i, j)
                    b.update(stage="needs_review", error_code="RESTORED",
                             fingerprint=dream_store.restored_digest(db, cid, i, j))
                    saved[i] = b
                    continue
                if prev["stage"] == "sent_unknown":
                    b = interval(i, j)
                    b.update(stage="sent_unknown", error_code=prev["error_code"],
                             attempted_at=prev["attempted_at"], sent_turns=prev["sent_turns"])
                    saved[i] = b
                    # 失效的复核结果不能沿用，但也不能把请求当成从未发送。
                    if (prev["input_revision"] != row["content_hash"] or b["fingerprint"] != prev["fingerprint"]
                            or not dream_store.received(prev)):
                        continue
                if prev["end_seq"] > end:
                    continue
                b = interval(i, prev["end_seq"])
                if b["fingerprint"] == prev["fingerprint"]:
                    raw = json.loads(prev["raw_extract"])[0] if prev["raw_extract"] else None
                    if (raw and raw.get("pending_review") and prev["stage"] != "needs_review"
                            and prev["input_revision"] != row["content_hash"]):
                        # 未完成复核的临时结果不能跨输入修订直接签收。
                        continue
                    if raw and any(n not in clean or clean[n]["role"] != role or clean[n]["snippet_hash"] != h
                                   for n, role, h in raw.get("dependencies", [])):
                        continue
                    if prev["stage"] in ("pending", "archived") and not raw and not prev["sent_turns"]:
                        continue
                    if raw and prev["result_ref"] and _hash(raw) != prev["result_ref"]:
                        b.update(stage="needs_review", error_code="CACHE_MISMATCH")
                        saved[i] = b
                        continue
                    b.update({k: prev[k] for k in ("stage", "error_code", "attempted_at", "result_ref",
                                                    "sent_turns", "pending_write", "request_key", "write_ref")})
                    if b["stage"] == "sent_unknown":
                        reason = next(iter(b["issues"].values()), None) or ("UNCONFIRMED" if needs_review(raw) else None)
                        b.update(stage="needs_review" if reason else "committed", error_code=reason)
                    elif dream_store.retryable(b) or (b["stage"] == "failed" and raw
                            and raw.get("pending_review") and cid in self._retry_review):
                        b["stage"] = "pending"
                    if raw:
                        b["raw"] = raw
                        if raw.get("pending_review") and l3["enabled"] and b["stage"] == "needs_review":
                            b["stage"] = "pending"
                else:
                    continue
                saved[i] = b
            i = start
            while i <= end:
                if i in saved:
                    batch = saved[i]
                else:
                    stop = next((k-1 for k in range(i+1, end+1) if k in saved), end)
                    batch = interval(i, stop)
                    if stop > i and not fits(batch):
                        batch = interval(i, i)
                        for j in range(i+1, stop+1):
                            candidate = interval(i, j)
                            if not fits(candidate):
                                break
                            batch = candidate
                    if None in batch["hashes"]:
                        batch.update(stage="needs_review", error_code="REFERENCE_TRUNCATED")
                    elif not any(t["role"] == "user" for t in batch["turns"]):
                        batch["stage"] = "committed"
                batches.append(batch)
                i = batch["end_seq"] + 1
        return batches, clean

    def _pending_review(self, payload, raw):
        batch = payload.batch
        raw["dependencies"] = [[t["seq"], t["role"], t["snippet_hash"]] for t in payload.context]
        batch.update(raw=raw, result_ref=_hash(raw))
        with self.archive._write() as db:
            if not self._valid(db, payload) or not self._valid_turns(db, payload):
                raise HubError("CANCELLED", "复核前来源已变化")
            dream_store.cache(db, batch)
            dream_store.mark(db, batch, "pending")

    def _sending(self, payload, count):
        # 实际发送前留下未知标记，进程中断也不能自动重发。
        with self.archive._write() as db:
            if not self._valid(db, payload) or not self._valid_turns(db, payload):
                raise HubError("CANCELLED", "来源或绑定已变化")
            dream_store.mark(db, payload.batch, "sent_unknown", "INTERRUPTED", sent=count)

    def _stage_one(self, row, idle):
        from .steward import _settings
        routes = _settings(self.hub)[1]
        with self.archive._read() as db:
            if not self._valid(db, row):
                return False
            stones = TombstoneFilter(db.execute("SELECT * FROM tombstones"))
            batches, clean = self._plan(db, row, stones, routes)
        with self.archive._write() as db:
            if not self._valid(db, row):
                return False
            dream_store.install(db, row, batches)

        pending = [b for b in batches if b["stage"] == "pending"]
        # 撤销和新尾部优先；长队列中第二个位置固定补最老缺口。
        urgent = [b for b in pending if any(t["role"] == "user" and re.search(
            r"撤回|撤销|取消|更正|改为|作废|禁止|否决", t["text"]) for t in b["turns"])]
        # 每日只有一批时跨轮交替，避免持续追加使旧缺口饥饿。
        prior = sum(b["attempted_at"] is not None for b in batches)
        oldest_first = routes["L2"]["daily_calls"] == 1 and prior % 2
        if pending and not oldest_first and (urgent or len(pending) > self._remaining_batches
                                             or routes["L2"]["daily_calls"] == 1):
            first = (urgent or pending)[-1]
            pending.remove(first)
            pending.insert(0, first)
            if len(pending) > self._remaining_batches and first is not batches[-1]:
                pending.insert(2, pending.pop())
        failure = None
        for batch in pending:
            if not self._remaining_batches or (read_state(self.path) or {}).get("paused") or not idle():
                break
            if self.executor is None:
                raise HubError("UNAVAILABLE", "未配置回顾执行器")
            previous = {}
            for b in batches:
                if b["end_seq"] >= batch["start_seq"]:
                    break
                if b.get("raw"):
                    for item in claims(b["raw"]):
                        n = item["source"]["seq"]
                        if item["verified"] and n in clean:
                            previous.setdefault(item["slot"], {})[n] = clean[n]
            payload = self._payload(row, batch, previous, stones)
            try:
                if getattr(self.executor, "metered", False) is not True:
                    from .steward import dream_prompt
                    limit = routes["L2"]["max_chars"]
                    if len(dream_prompt(payload, limit)) > limit:
                        raise HubError("INPUT_TOO_LARGE", "超过单次字符上限")
                    self._sending(payload, len(payload["turns"]) + len(payload.references))
                response = self.executor(payload)
                raw = response if isinstance(response, Extraction) else _extract(response, payload["turns"])
            except (HubError, TimeoutError) as exc:
                if not _chapter_failure(exc):
                    if batch["stage"] == "sent_unknown":
                        raise
                    if (getattr(exc, "runtime_state", None) in ("cooldown", "paused_quota")
                            or getattr(exc, "code", "") == "CANCELLED"):
                        with self.archive._write() as db:
                            dream_store.mark(db, batch, "pending")
                        break
                    raise
                code = getattr(exc, "code", "TIMEOUT")
                exc.chapter = batch["chapter"]
                failure = failure or exc
                with self.archive._write() as db:
                    unknown = code in dream_store.UNKNOWN_RESULTS and batch["stage"] == "sent_unknown"
                    dream_store.mark(db, batch, "sent_unknown" if unknown else "failed", code)
                if code != "INPUT_TOO_LARGE":
                    self._remaining_batches -= 1
                continue
            self._remaining_batches -= 1
            raw["dependencies"] = [[t["seq"], t["role"], t["snippet_hash"]] for t in payload.context]
            for item in claims(raw):
                if item["source"]["seq"] in batch["issues"]:
                    item.update(verified=False, review=True)
            if batch["issues"]:
                raw["reference_issues"] = {str(k): v for k, v in batch["issues"].items()}
            reason = next(iter(batch["issues"].values()), None)
            if raw.get("pending_review"):
                reason = "REVIEW_DISABLED"
            elif not reason and needs_review(raw):
                reason = "UNCONFIRMED"
            batch.update(raw=raw, result_ref=_hash(raw))
            with self.archive._write() as db:
                if not self._valid(db, row) or not self._valid_turns(db, payload):
                    return False
                dream_store.cache(db, batch)
                dream_store.mark(db, batch, "needs_review" if reason else "committed", reason)
                words = list(dict.fromkeys(w for b in reversed(batches) if b["chapter"] == batch["chapter"]
                                           for w in b.get("raw", {}).get("keywords", [])))[:6]
                _index_keywords(db, row["cid"], batch["chapter"], words)
        if (read_state(self.path) or {}).get("paused"):
            return False
        if failure:
            self._stage_two(row)
            raise failure
        return True

    def _stage_two(self, row):
        # 保留历史快照供追问。读取时按真实发生时间跨会话归并，迟到的旧记录不能抢占槽位。
        cid = row["cid"]
        with self.archive._write() as db:
            if not self._valid(db, row):
                return
            db.execute("DELETE FROM dream_events WHERE cid=?", (cid,))
            # 旧简报可能稍后才被否决，避免 SQLite 复用已删除的最大 aid。
            next_id = db.execute("""SELECT max(coalesce(max(aid),0),coalesce(
                (SELECT CAST(value AS INTEGER) FROM archive_meta WHERE key='last_aid'),0))+1
                FROM dormant_associations""").fetchone()[0]
            db.execute("DELETE FROM dormant_associations WHERE source_cid=? AND status!='dismissed'", (cid,))
            stones = TombstoneFilter(db.execute("SELECT kind,target_key,fingerprint,reason FROM tombstones"))
            turns = {}
            history = dream_reference.Dialogue()
            conversation = dict(cid=cid, revision=row["content_hash"])
            raws = db.execute("""SELECT x.raw_extract,b.result_ref,b.start_seq,b.end_seq FROM dream_extract x JOIN dream_batch b
                ON b.cid=x.cid AND x.seq=b.start_seq AND x.content_hash=b.fingerprint
                WHERE x.cid=? AND b.stage IN ('committed','needs_review') ORDER BY x.seq""", (cid,))
            hole = db.execute("""SELECT max(end_seq) FROM dream_batch WHERE cid=?
                              AND stage IN ('pending','archived','failed','sent_unknown')""", (cid,)).fetchone()[0]
            unknown = db.execute("""SELECT max(end_seq) FROM dream_batch WHERE cid=?
                                 AND stage='sent_unknown'""", (cid,)).fetchone()[0]
            gap = dream_store.coverage_gap(db, cid)
            pending_review = False
            withheld = set()
            events = []
            cards = {}
            latest = {}
            candidates = []
            confirmed = {}
            for record in db.execute("SELECT * FROM turns WHERE cid=? ORDER BY seq", (cid,)):
                n = record["seq"]
                if record["role"] != "user":
                    history.add_row(record, stones)
                    continue
                turns[n] = source = dict(seq=n, role="user", text=record["text_body"],
                                         snippet_hash=record["snippet_hash"], event_time=record["created_at"])
                ref = dream_reference.resolve(db, cid, dict(source, **conversation), stones, history=history)
                history.add_row(record, stones)
                if isinstance(ref, list):
                    if dream_reference.confirmation(source["text"].strip()):
                        confirmed[n] = ref[0]
                        continue
                    cards[n] = ref[0]["seq"]
                    latest[cards[n]] = n
                elif ref:
                    withheld.add((n, source["snippet_hash"]))
            for record in raws:
                for raw in json.loads(record[0]):
                    if record["result_ref"] != _hash(raw):
                        continue
                    candidates.append((record["start_seq"], record["end_seq"], raw))
                    pending_review |= bool(raw.get("pending_review"))
                    withheld.update(map(tuple, raw.get("withheld", ())))
                    for kind in ("fact", "decision", "experience", "dormant_candidates"):
                        for item in raw[kind]:
                            text = item["text"]
                            ref = item["source"]
                            source = turns.get(ref["seq"])
                            if not source or not item["verified"] or (unknown and ref["seq"] < unknown):
                                continue
                            # 追加新回合后，复用的旧前缀必须在新修订上重新核对。
                            page = dict(conversation=conversation, turns=[source])
                            evidence = dict(kind="session", ref=ref["cid"], seq=ref["seq"],
                                            revision=row["content_hash"], role=ref["role"],
                                            snippet_hash=ref["snippet_hash"])
                            if (raw["format_version"] != FORMAT or ref["role"] != "user"
                                    or stones.blocks_dream(text, item["slot"], ref["snippet_hash"])
                                    or verify_evidence(evidence, session_revisions={cid: page}) != MATCH):
                                continue
                            if (source["event_time"] != item["event_time"]
                                    or _NOISE.sub("", source["text"]).strip() != text
                                    or superseded(source, turns.values())):
                                continue
                            events.append((source["seq"], kind, item))
            saves, isolated, cancellations = dream_ideas.collect(
                db, row, turns, candidates, confirmed, stones, withheld, unknown, gap=gap, history=history)
            # 同一时间戳由原始回合决定先后，禁止模型数组顺序控制 rowid。
            for seq, kind, item in sorted(events, key=lambda e: e[0]):
                if seq in cards and latest[cards[seq]] != seq:
                    continue
                if (seq, item["source"]["snippet_hash"]) in withheld:
                    continue
                text = ordinary_quote(item["text"])
                if seq in isolated or not text:
                    continue
                aid = None
                if kind == "dormant_candidates":
                    target = item.get("target_scope") or row["scope"]
                    if target != row["scope"] and target not in self._targets(
                            row["scope"], self.hub.local_state.project_snapshot()):
                        continue
                    if db.execute("SELECT 1 FROM tombstones WHERE target_key=?",
                                  ("dismiss:"+_hash(text),)).fetchone():
                        continue
                    aid = db.execute("""INSERT INTO dormant_associations(
                        aid,source_cid,target_scope,trigger_tags_json,insight,prior_limit,status,created_at)
                        VALUES(?,?,?,?,?,?,'active',?)""", (next_id, cid, target, compact(item["tags"]),
                        text, item["condition"], now())).lastrowid
                    next_id += 1
                db.execute("INSERT INTO dream_events VALUES(?,?,?,?,?,?,?)",
                           (cid, item["slot"], kind, text, item["event_time"], item["action"], aid))
            db.execute("INSERT OR REPLACE INTO archive_meta VALUES('last_aid',?)", (str(next_id-1),))
            revision = ("partial:" if hole else "gap:" if gap else "review:" if pending_review else "") + self._revision(row)
            if not saves and not cancellations:
                db.execute("INSERT OR REPLACE INTO dream_progress VALUES(?,?)", (cid, revision))
        if (saves or cancellations) and not dream_ideas.commit(self, row, saves, revision, cancellations):
            return False
        return not hole

    def verified(self, scope):
        """只读二阶段已逐条验证的用户事件。跨库判定前不做槽位、时间或预算裁剪。"""
        if not self.archive.path.exists():
            return []
        access = self._access()
        where, args = self._eligible()
        if scope is ...:
            where += " AND e.kind='decision' AND e.aid IS NULL"
        else:
            where += " AND (CASE WHEN e.aid IS NULL THEN c.scope ELSE a.target_scope END) IS ?"
            args.append(scope)
        with self.archive._read() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='dream_events'").fetchone():
                return []
            stones = TombstoneFilter(db.execute("SELECT kind,target_key,fingerprint,reason FROM tombstones"))
            rows = db.execute(f"""SELECT e.*,c.platform,c.surface,c.scope,c.cwd,c.account_sig,c.meta_json,c.created_at,
                       c.content_hash,p.revision,a.trigger_tags_json,a.prior_limit,a.status AS state
                FROM dream_events e JOIN conversations c USING(cid) JOIN dream_progress p USING(cid)
                LEFT JOIN dormant_associations a USING(aid)
                WHERE {where} ORDER BY event_time DESC,e.rowid DESC""", args)
            eligible = []
            for r in rows:
                ref = None
                revision = self._revision(r, access)
                if (not revision or r["cid"] in stones.sources
                        or stones.blocks_dream(r["text"], r["slot"], r["cid"])):
                    continue
                stored = r["revision"].removeprefix("review:").removeprefix("partial:")
                if scope is not ... and r["scope"] != scope:
                    if scope not in self._targets(r["scope"], access[1]) or stored != revision:
                        continue
                elif stored.partition(":")[0] != revision.partition(":")[0]:
                    continue
                if dream_reference.is_reference(r["text"]):
                    sources = db.execute("""SELECT * FROM turns WHERE cid=? AND role='user'
                        AND text_body=? AND created_at=? LIMIT 2""",
                        (r["cid"], r["text"], r["event_time"])).fetchall()
                    if len(sources) != 1:
                        continue
                    ref = dream_reference.resolve(db, r["cid"], next(_clean(sources, r["content_hash"])), stones)
                    if not isinstance(ref, list):
                        continue
                eligible.append({key: r[key] for key in ("scope", "cid", "slot", "text", "kind", "event_time",
                                                          "action", "aid", "state", "trigger_tags_json", "prior_limit")})
                if ref:
                    eligible[-1]["reference_object"] = dream_reference.selected(r["text"], ref[0]["text"])
        if access != self._access():
            raise HubError("VERSION_CONFLICT", "回顾来源授权或项目绑定已变化，请重试")
        return eligible

    def _merged(self, scope):
        from .eligibility import Eligibility
        rows = self.verified(scope)
        if not rows:
            return []
        blocked, blocked_time = set(), {}
        with self.hub.db.read_strict() as db:
            gate = Eligibility(self.hub, db, scope, events=rows)
            from .changes import effective_at_sql
            for v in db.execute(f"""SELECT mid,slot,title,body,vuid,m.constraint_level,{effective_at_sql()} AS effective_time,
                    (m.archived_at IS NULL AND (v.expires_at IS NULL OR v.expires_at>?)
                     AND {OUTBOUND_SQL} AND {gate.sql}) AS effective
                    FROM memory m JOIN current_version v USING(mid) WHERE scope IN (?, 'global')""",
                    (now(), scope or "global")):
                keys = {v["slot"], v["title"], v["body"]}
                if gate.stones.blocks_memory_belief(v["mid"], v["slot"], v["vuid"], v["title"], v["body"]):
                    blocked.update(keys)
                if not v["effective"]:
                    continue
                # 回顾只产生线索，即使原话更晚，也没有授予项目红线例外的权限。
                if v["constraint_level"] == "redline" and v["slot"]:
                    blocked.add(v["slot"])
                for key in keys:
                    if key:
                        blocked_time[key] = max(blocked_time.get(key, ""), v["effective_time"])
        result = []
        seen = set()
        for r in rows:
            slot, text = r["slot"], r["text"]
            if not gate.accepts_text(scope, text, r["event_time"], slot):
                continue
            identity = (slot, r["aid"] is not None)
            if identity in seen:
                continue
            seen.add(identity)
            keys = {slot, text, _hash(text)}
            if (keys.intersection(blocked) or r["action"] == "fade"
                    or any(blocked_time.get(k, "") >= r["event_time"] for k in keys)):
                continue
            result.append(r)
        return result

    def current(self, scope):
        return [dict(cid=r["cid"], slot=r["slot"], text=r["text"], kind=r["kind"],
                     event_time=r["event_time"],
                     **({"reference_object": r["reference_object"]} if "reference_object" in r else {}),
                     vuid=_hash([r["cid"], r["slot"], r["text"], r["event_time"]]))
                for r in self._merged(scope) if r["aid"] is None]

    def suggest(self, scope, query):
        if not query:
            return None
        for r in self._merged(scope):
            if r["state"] != "active":
                continue
            tags = json.loads(r["trigger_tags_json"])
            if any(tag.casefold() in query.casefold() for tag in tags):
                return dict(id=r["aid"], cid=r["cid"], text=r["text"], tags=tags, condition=r["prior_limit"])
        return None

    def dismiss(self, aid):
        with self.archive._write() as db:
            row = db.execute("SELECT insight FROM dormant_associations WHERE aid=?", (aid,)).fetchone()
            if row is None:
                invalid("休眠关联不存在")
            db.execute("UPDATE dormant_associations SET status='dismissed' WHERE insight=?", (row[0],))
            self.archive._stone(db, "retracted_belief", "dismiss:"+_hash(row[0]))
