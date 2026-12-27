"""本机两阶段回顾。executor(payload) 返回结构化字典，调用期间不持数据库锁。

模型协议 v2 的各类条目须标明 seq 和原话 text，角色和时间取自原始证据。
本地旧回调仅允许从唯一匹配的原话恢复引用。action=fade 表示停止沿用这个槽。
仅派生本机线索，不用模型输出直接改写用户记忆。
"""
import json
import re

from .archive_index import rebuild_conversation_indexes
from .archive import TombstoneFilter, _hash
from .consolidation import FORMAT, CANDIDATES, bind, claims, clean_turns, novelty, select_slots, superseded
from .evidence import MATCH, verify_evidence
from .search import LOCAL_RECALL_SQL, _filters, tombstone_sql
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
            if (not isinstance(obj, dict) or not isinstance(obj.get("text"), str)
                    or any(obj.get(key) is not None and not isinstance(obj[key], str)
                           for key in ("action", "condition", "slot", "target_scope"))):
                invalid("回顾条目字段无效")
            text = obj["text"].strip()
            if not text or (obj.get("review") is not None and type(obj["review"]) is not bool):
                invalid("回顾条目内容或复核标记无效")
            turn = bind(obj, turns, kind, strict=strict)
            if not turn:
                continue
            action = (obj.get("action") or "merge").strip().lower()
            if action not in ("merge", "fade"):
                invalid("回顾操作无效")
            slot = obj.get("slot") or _hash(text)
            review = (bool(obj.get("review")) or kind in ("experience", "dormant_candidates")
                      or action == "fade" or novelty(turn) == "REVIEW" or superseded(turn, turns))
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
    for items in by_slot.values():
        if len({(i["text"], i["action"]) for i in items}) > 1:
            for item in items:
                item.update(review=True, verified=False)
    return raw


def _chapter_failure(exc):
    return (not getattr(exc, "runtime_state", None)
            and (isinstance(exc, TimeoutError)
                 or isinstance(exc, HubError)
                 and exc.code in ("CLI_ERROR", "INVALID_ARGUMENT", "TIMEOUT", "INPUT_TOO_LARGE")))


def _index_keywords(db, chapter, title, turns, words):
    # 模型运行期间可能发生改名。索引使用当前事务中的标题和原话，不复用旧快照。
    db.execute("UPDATE chapters SET keywords_json=?, generated_by='dreaming' WHERE cid=? AND seq=?",
               (compact(words), chapter["cid"], chapter["seq"]))
    rebuild_conversation_indexes(db, chapter["cid"], chapter["seq"])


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
        if scope and (scope in projects["archived_scopes"] or projects["path_to_scope"].get(cwd) != scope):
            return None
        paths = projects["primary_workspace"]
        revisions = projects["binding_revisions"]
        source = _hash([FORMAT, row["cid"], scope, cwd, revisions.get(cwd), row["platform"],
                        row["surface"], row["account_sig"], grants.get(row["platform"])])
        routes = [(dst, paths[dst], revisions.get(paths[dst])) for dst in self._targets(scope, projects)]
        return source + ":" + _hash(routes)

    def _revision(self, row, access=None):
        binding = row["binding"] if "binding" in row.keys() else self._binding(row, access)
        if binding:
            source, routes = binding.split(":")
            return _hash([source, row["content_hash"]]) + ":" + routes

    def _eligible(self):
        where, args = self.archive._filter(None, None)
        # 撤权后重新绑定账号，旧账号的内容不能进入新执行器。
        args.append(compact(self.archive.grants()))
        return where + """ AND c.status!='source_unavailable' AND (c.platform='chatgpt' OR EXISTS(
            SELECT 1 FROM archive_meta a JOIN json_each(?) grants ON grants.key=c.platform
            WHERE a.key='source:'||c.platform||':'||c.surface
            AND json_extract(a.value,'$[0]')=grants.value AND json_extract(a.value,'$[1]')=c.account_sig))
            AND NOT EXISTS(SELECT 1 FROM tombstones
            WHERE target_key IN (c.cid,c.content_hash) OR fingerprint=c.content_hash)""", args

    def progress(self):
        state = read_state(self.path) or {}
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

    def retry_failed(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.path.with_name("dreaming.lock")):
            state = self.progress()
            return self._queue(retry_failed=True)[1] if state.get("failed_sessions") else state

    def _queue(self, *, retry_failed=False):
        where, args = self._eligible()
        with self.archive._read() as db:
            rows = db.execute(f"""SELECT c.*,d.revision FROM conversations c
                LEFT JOIN dream_progress d USING(cid) WHERE {where}
                ORDER BY c.updated_at DESC,c.cid""", args).fetchall()
        failed = {} if retry_failed else self.progress().get("failed_sessions", {})
        from .steward import _settings
        strong = _settings(self.hub)[1]["L3"]
        access = self._access()
        rows = [dict(r, binding=b) for r in rows if (b := self._binding(r, access))]
        waiting = [r for r in rows if r["revision"] == "review:" + self._revision(r)]
        # V1 的原文指纹只证明已处理，不升级为可供 _merged 发布的 V2 证据。
        uncovered = [r for r in rows if r["revision"] != r["content_hash"]
                     and r["revision"] != self._revision(r)
                     and (strong["enabled"] or r["revision"] != "review:" + self._revision(r))]
        cache = self.path.with_name("review_pending.json")
        pending_review = read_state(cache)
        if pending_review and not any(r["cid"] == pending_review.get("cid")
                                      and self._revision(r) == pending_review.get("revision")
                                      for r in uncovered):
            cache.unlink(missing_ok=True)
        skipped = {r["cid"]: f for r in uncovered if (f := failed.get(r["cid"]))
                   and f.get("revision") == self._revision(r)
                   and (f.get("stage") != "review" or f.get("review_policy") == _hash(strong))}
        pending = [r for r in uncovered if r["cid"] not in skipped]
        return pending, self._state(covered=len(rows)-len(uncovered), pending=len(pending),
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
            self._remaining_chapters = 6

            def describe(exc, stage):
                level = getattr(exc, "model_level", "L2")
                error = dict(diagnostic_error(exc), platform=routes[level]["platform"], level=level, stage=stage)
                return normalize_runtime_errors(dict(current_error=error))["current_error"]

            try:
                with self.archive._write() as db:
                    db.execute("""CREATE TABLE IF NOT EXISTS dream_progress(
                        cid TEXT PRIMARY KEY REFERENCES conversations ON DELETE CASCADE, revision TEXT)""")
                    db.execute("""CREATE TABLE IF NOT EXISTS dream_extract(
                        cid TEXT REFERENCES conversations ON DELETE CASCADE, seq INTEGER,
                        content_hash TEXT, fingerprints TEXT, raw_extract TEXT, PRIMARY KEY(cid,seq))""")
                pending, state = self._queue()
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
        for turn in (*payload["turns"], *payload.context):
            source = db.execute("SELECT * FROM turns WHERE cid=? AND seq=?",
                                (payload["cid"], turn["seq"])).fetchone()
            if (not source or list(_clean([source], payload["content_hash"])) != [turn]
                    or stones.blocks_dream(turn["text"], turn["snippet_hash"])):
                return False
        return True

    def _known(self, scope, turns, suppressed):
        with self.hub.db.read_strict() as db:
            where, args = _filters(db, scope or "global", True, None, (), now(), LOCAL_RECALL_SQL,
                                   tombstone_sql(db, suppressed))
            rows = db.execute(f"""SELECT m.slot,v.title,v.body,v.evidence_json
                FROM memory m JOIN current_version v USING(mid)
                WHERE {where} AND m.slot IS NOT NULL AND m.state IN ('active','implemented')
                AND m.visibility='shareable' ORDER BY m.slot,v.title""", args)
            return select_slots(turns, rows)

    def _run_batch(self, row, seq, turns, stones, previous, *, resume=None):
        if not self._remaining_chapters:
            raise HubError("CANCELLED", "本轮新增章节已达上限")
        self._remaining_chapters -= 1
        if self.executor is None:
            raise HubError("UNAVAILABLE", "未配置回顾执行器")
        payload = DreamBatch(self, previous, resume=resume, format_version=FORMAT, cid=row["cid"],
            content_hash=row["content_hash"], binding=row["binding"], scope=row["scope"],
            chapter=seq, turns=turns,
            known_slots=self._known(row["scope"], turns, stones),
            target_scopes=self._targets(row["scope"], self.hub.local_state.project_snapshot()))
        try:
            response = self.executor(payload)
            return response if isinstance(response, Extraction) else _extract(response, turns)
        except (HubError, TimeoutError) as exc:
            exc.chapter = seq
            raise

    def _stage_one(self, row, idle):
        from .steward import _settings
        strong = _settings(self.hub)[1]["L3"]
        cid = row["cid"]
        previous_claims = {}

        def remember(raw, clean):
            for item in claims(raw):
                n = item["source"]["seq"]
                if item["verified"] and n in clean and clean[n]["snippet_hash"] == item["source"]["snippet_hash"]:
                    previous_claims.setdefault(item["slot"], {})[n] = clean[n]

        with self.archive._read() as db:
            chapters = db.execute("SELECT * FROM chapters WHERE cid=? ORDER BY seq", (cid,)).fetchall()
        for chapter in chapters:
            if (read_state(self.path) or {}).get("paused") or not idle():
                return False
            seq = chapter["seq"]
            with self.archive._read() as db:
                if not self._valid(db, row):
                    return False
                turns = db.execute("SELECT * FROM turns WHERE cid=? AND seq BETWEEN ? AND ? ORDER BY seq",
                                   (cid, chapter["start_seq"], chapter["end_seq"])).fetchall()
                old = db.execute("SELECT * FROM dream_extract WHERE cid=? AND seq=?", (cid, seq)).fetchone()
                suppressed = TombstoneFilter(db.execute(
                    "SELECT kind,target_key,fingerprint,reason FROM tombstones"))
            # 仅同一授权、范围、位置、原文、角色与时间完全一致才复用前缀。
            hashes = [_hash([row["binding"], t["seq"], t["snippet_hash"], t["role"], t["created_at"],
                             suppressed.blocks_dream(t["text_body"])]) for t in turns]
            previous = json.loads(old["fingerprints"]) if old else []
            prefix = previous == hashes[:len(previous)]
            extracts = json.loads(old["raw_extract"]) if old and prefix else []
            offset = len(previous) if prefix else 0
            clean = {t["seq"]: t for t in _clean(turns, row["content_hash"])
                     if not suppressed.blocks_dream(t["text"], t["snippet_hash"])}
            resumed = False
            for i, raw in enumerate(extracts):
                pending = raw.get("pending_review")
                if pending and strong["enabled"]:
                    # 只使用重新核对过的原文，不向 L3 发送旧结论。
                    cited = [clean[n] for n in pending["seqs"] if n in clean]
                    if len(cited) == len(pending["seqs"]):
                        raw = self._run_batch(row, seq, cited, suppressed, previous_claims, resume=raw)
                        extracts[i] = raw
                        resumed = True
                remember(raw, clean)
            if (not resumed and old and old["content_hash"] == _hash(hashes)
                    and chapter["generated_by"] == "dreaming"):
                continue
            delta = [clean[t["seq"]] for t in turns[offset:] if t["seq"] in clean]
            # 纯机器增量只保留档案回合和事件指纹，不花额度让机器提炼自己的陈述。
            if any(t["role"] == "user" for t in delta):
                raw = self._run_batch(row, seq, delta, suppressed, previous_claims)
                extracts.append(raw)
                remember(raw, clean)
            words = list(dict.fromkeys(w for x in reversed(extracts) for w in x["keywords"]))[:6]
            with self.archive._write() as db:
                if not self._valid(db, row):
                    return False
                db.execute("INSERT OR REPLACE INTO dream_extract VALUES(?,?,?,?,?)",
                           (cid, seq, _hash(hashes), compact(hashes), compact(extracts)))
                if words:
                    _index_keywords(db, chapter, row["title_display"], turns, words)
        return not self.progress()["paused"]

    def _stage_two(self, row):
        # 保留历史快照供追问。读取时按真实发生时间跨会话归并，迟到的旧记录不能抢占槽位。
        cid = row["cid"]
        with self.archive._write() as db:
            if not self._valid(db, row):
                return
            db.execute("""CREATE TABLE IF NOT EXISTS dream_events(
                cid TEXT REFERENCES conversations ON DELETE CASCADE, slot TEXT,
                kind TEXT, text TEXT, event_time TEXT, action TEXT, aid INTEGER)""")
            db.execute("DELETE FROM dream_events WHERE cid=?", (cid,))
            # 旧简报可能稍后才被否决，避免 SQLite 复用已删除的最大 aid。
            next_id = db.execute("""SELECT max(coalesce(max(aid),0),coalesce(
                (SELECT CAST(value AS INTEGER) FROM archive_meta WHERE key='last_aid'),0))+1
                FROM dormant_associations""").fetchone()[0]
            db.execute("DELETE FROM dormant_associations WHERE source_cid=? AND status!='dismissed'", (cid,))
            stones = TombstoneFilter(db.execute("SELECT kind,target_key,fingerprint,reason FROM tombstones"))
            turns = {t["seq"]: dict(t) for t in db.execute("""SELECT seq,role,text_body AS text,snippet_hash,
                    created_at AS event_time FROM turns WHERE cid=? AND role='user' ORDER BY seq""", (cid,))}
            conversation = dict(cid=cid, revision=row["content_hash"])
            raws = db.execute("""SELECT raw_extract FROM dream_extract JOIN chapters USING(cid,seq)
                                 WHERE cid=? ORDER BY seq""", (cid,))
            pending_review = False
            withheld = set()
            events = []
            for record in raws:
                for raw in json.loads(record[0]):
                    pending_review |= bool(raw.get("pending_review"))
                    withheld.update(map(tuple, raw.get("withheld", ())))
                    for kind in ("fact", "decision", "experience", "dormant_candidates"):
                        for item in raw[kind]:
                            text = item["text"]
                            ref = item["source"]
                            source = turns.get(ref["seq"])
                            if not source or not item["verified"]:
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
            # 同一时间戳由原始回合决定先后，禁止模型数组顺序控制 rowid。
            for seq, kind, item in sorted(events, key=lambda e: e[0]):
                if (seq, item["source"]["snippet_hash"]) in withheld:
                    continue
                text = item["text"]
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
            revision = ("review:" if pending_review else "") + self._revision(row)
            db.execute("INSERT OR REPLACE INTO dream_progress VALUES(?,?)", (cid, revision))
        return True

    def _merged(self, scope):
        if not self.archive.path.exists():
            return []
        where, args = self._eligible()
        with self.archive._read() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='dream_events'").fetchone():
                return []
            stones = TombstoneFilter(db.execute("SELECT kind,target_key,fingerprint,reason FROM tombstones"))
            rows = db.execute(f"""SELECT e.*,c.platform,c.surface,c.scope,c.cwd,c.account_sig,
                       c.content_hash,p.revision,a.trigger_tags_json,a.prior_limit,a.status AS state
                FROM dream_events e JOIN conversations c USING(cid) JOIN dream_progress p USING(cid)
                LEFT JOIN dormant_associations a USING(aid)
                WHERE {where} AND (CASE WHEN e.aid IS NULL THEN c.scope ELSE a.target_scope END) IS ?
                ORDER BY event_time DESC,e.rowid DESC""", [*args, scope]).fetchall()
            access = self._access()
            eligible = []
            for r in rows:
                revision = self._revision(r, access)
                if not revision:
                    continue
                stored = r["revision"].removeprefix("review:")
                if r["scope"] != scope:
                    if scope not in self._targets(r["scope"], access[1]) or stored != revision:
                        continue
                elif stored.partition(":")[0] != revision.partition(":")[0]:
                    continue
                eligible.append(r)
            rows = eligible
        if not rows:
            return []
        blocked, blocked_time = set(), {}
        with self.hub.db.read_strict() as db:
            # v5 中决定的生效时间取当前版本创建时间，纠错可按原 mid/vuid 或槽位封锁。
            for v in db.execute("""SELECT mid,slot,title,body,vuid,v.created_at AS effective_time
                    FROM memory m JOIN current_version v USING(mid) WHERE scope IN (?, 'global')""",
                    (scope or "global",)):
                keys = {v["slot"], v["title"], v["body"]}
                if stones.blocks_memory_belief(v["mid"], v["slot"], v["vuid"], v["title"], v["body"]):
                    blocked.update(keys)
                for key in keys:
                    if key:
                        blocked_time[key] = max(blocked_time.get(key, ""), v["effective_time"])
        result = []
        seen = set()
        for r in rows:
            slot, text = r["slot"], r["text"]
            if r["cid"] in stones.sources or stones.blocks_dream(text, slot, r["cid"]):
                continue
            identity = (slot, r["aid"] is not None)
            if identity in seen:
                continue
            seen.add(identity)
            keys = {slot, text, _hash(text)}
            if (keys.intersection(blocked) or r["action"] == "fade"
                    or any(blocked_time.get(k, "") >= r["event_time"] for k in keys)):
                continue
            result.append(dict(r))
        return result

    def current(self, scope):
        return [dict(cid=r["cid"], slot=r["slot"], text=r["text"], kind=r["kind"],
                     event_time=r["event_time"], vuid=_hash([r["cid"], r["slot"], r["text"], r["event_time"]]))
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
