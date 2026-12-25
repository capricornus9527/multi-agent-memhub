"""本机两阶段回顾。executor(payload) 返回结构化字典，调用期间不持数据库锁。

每个类别返回字符串或 {slot, text, event_time?, action?} 列表，action=fade
表示停止沿用这个槽。dormant_candidates 为 {text,tags,condition,slot?,target_scope?} 列表。
仅派生本机线索，不用模型输出直接改写用户记忆。
"""
import json
import re

from .archive import TombstoneFilter, _hash, _time
from .config import data_path
from .coordination import read_state, save_state
from .db import file_lock
from .local_state import unique_keys
from .models import HubError, compact, diagnostic_error, invalid, normalize_runtime_errors, now
from .search import _tokens


KINDS = ("fact", "decision", "tentative_idea", "ai_suggestion", "experience")
_NOISE = re.compile(
    r"(?ms)^```(?:log|console|stdout|stderr)\b.*?^```|"
    r"^(?:\[tool\]|<tool_result>|Command: |Exit code: |Wall time: |"
    r'\{"(?:jsonrpc|tool_call_id|receipt_id)":)[^\n]*')


_JSON_FENCE = re.compile(r"^[ \t]*```(?:json)?[ \t]*\r?\n(.*?)^[ \t]*```[ \t]*\r?$",
                         re.IGNORECASE | re.MULTILINE | re.DOTALL)
_JSON_BOUNDARY = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\]]', re.DOTALL)


def _clean(turns):
    seen = set()
    for row in turns:
        if row["role"] == "outline":
            continue
        text = _NOISE.sub("", row["text_body"]).strip()
        key = " ".join(text.split())
        if key and key not in seen:
            seen.add(key)
            yield dict(role=row["role"], text=text, event_time=row["created_at"])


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


def _stamp(value, fallback):
    if isinstance(value, str):
        value = value.strip()
        if value.endswith("z"):
            value = value[:-1] + "Z"
    if type(value) in (str, int, float) and value:
        try:
            return _time(value)
        except HubError:
            pass
    return fallback


def _extract(response, turns):
    if isinstance(response, str):
        response = _decode_response(response)
    if not isinstance(response, dict):
        invalid("回顾执行器须返回对象")
    end = max(t["event_time"] for t in turns)
    raw = {"event_time": min(_stamp(response.get("event_time"), end), end)}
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
    user_times = [t["event_time"] for t in turns if t["role"] == "user"]
    for kind in (*KINDS, "dormant_candidates"):
        values = response.get(kind, [])
        raw[kind] = []
        if values is None or not user_times and kind != "ai_suggestion":
            continue
        for obj in values if isinstance(values, list) else [values]:
            obj = {"text": obj} if isinstance(obj, str) else obj
            if (not isinstance(obj, dict) or not isinstance(obj.get("text"), str)
                    or any(obj.get(key) is not None and not isinstance(obj[key], str)
                           for key in ("action", "condition", "slot", "target_scope"))):
                invalid("回顾条目字段无效")
            text = obj["text"].strip()
            if not text:
                continue
            stamp = min(_stamp(obj.get("event_time"), raw["event_time"]), max(user_times or [end]))
            item = dict(text=text, slot=obj.get("slot") or _hash(text), event_time=stamp,
                        action=(obj.get("action") or "merge").strip().lower())
            if kind == "dormant_candidates":
                tags = obj.get("tags")
                if tags is None:
                    tags = raw["keywords"]
                if isinstance(tags, str):
                    tags = [tags]
                if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
                    invalid("触发标签格式错误")
                item.update(tags=tags, condition=obj.get("condition") or "", target_scope=obj.get("target_scope"))
            raw[kind].append(item)
    return raw


def _chapter_failure(exc):
    return (not getattr(exc, "runtime_state", None)
            and (isinstance(exc, TimeoutError)
                 or isinstance(exc, HubError)
                 and exc.code in ("CLI_ERROR", "INVALID_ARGUMENT", "TIMEOUT", "INPUT_TOO_LARGE")))


def _index_keywords(db, chapter, title, turns, words):
    body = "\n".join([title, *(t["text_body"] for t in turns), *words])
    key = chapter["chid"]
    db.execute("UPDATE chapters SET keywords_json=?, generated_by='dreaming' WHERE chid=?",
               (compact(words), key))
    db.execute("UPDATE archive_fts_terms SET terms=?,singles=?,identifiers=? WHERE rowid=?",
               (*(" ".join(v) for v in _tokens(body)), key))
    db.execute("UPDATE archive_fts_tri SET body=? WHERE rowid=?", (body.casefold(), key))


class Dreaming:
    def __init__(self, hub, executor=None, *, shared_routes=()):
        self.hub = hub
        self.archive = hub.archive
        self.executor = executor
        self.shared_routes = frozenset(shared_routes)
        self.path = data_path(hub.root, "data", "steward", "backfill.json")

    def _eligible(self):
        where, args = self.archive._filter(None, None)
        # 撤权后重新绑定账号，旧账号的内容不能进入新执行器。
        args.append(compact(self.archive.grants()))
        return where + """ AND (c.platform='chatgpt' OR EXISTS(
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
        uncovered = [r for r in rows if r["revision"] != r["content_hash"]]
        skipped = {r["cid"]: failed[r["cid"]] for r in uncovered
                   if failed.get(r["cid"], {}).get("revision") == r["content_hash"]}
        pending = [r for r in uncovered if r["cid"] not in skipped]
        return pending, self._state(covered=len(rows)-len(uncovered), pending=len(pending),
                                    failed_sessions=skipped, failed=len(skipped),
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
                        failed[cid] = dict(summary, revision=row["content_hash"])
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
        return db.execute(f"SELECT 1 FROM conversations c WHERE {where} AND cid=? AND content_hash=?",
                          [*args, row["cid"], row["content_hash"]]).fetchone()

    def _stage_one(self, row, idle):
        cid = row["cid"]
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
            hashes = [_hash([t["snippet_hash"], t["role"], t["created_at"]]) for t in turns]
            previous = json.loads(old["fingerprints"]) if old else []
            prefix = previous == hashes[:len(previous)]
            extracts = json.loads(old["raw_extract"]) if old and prefix else []
            if old and old["content_hash"] == _hash(hashes) and chapter["generated_by"] == "dreaming":
                continue
            offset = len(previous) if prefix else 0
            seen = {" ".join(t["text"].split()) for t in _clean(turns[:offset])}
            delta = [t for t in _clean(turns[offset:]) if " ".join(t["text"].split()) not in seen
                     and not suppressed.blocks_dream(t["text"])]
            if delta:
                if self.executor is None:
                    raise HubError("UNAVAILABLE", "未配置回顾执行器")
                with self.hub.db.read_strict() as db:
                    candidates = db.execute("""
                        SELECT m.mid,m.slot,v.vuid,v.title,v.body,v.evidence_json
                        FROM memory m JOIN current_version v USING(mid)
                        WHERE m.scope IN (?, 'global') AND m.archived_at IS NULL AND m.slot IS NOT NULL
                        AND m.state IN ('active','implemented') AND (v.expires_at IS NULL OR v.expires_at>?)
                        ORDER BY m.slot,v.title""", (row["scope"], now()))
                    slots = dict.fromkeys((v["slot"], v["title"]) for v in candidates
                                          if not suppressed.blocks_memory(*v))
                    known_slots = [dict(slot=slot, title=title) for slot, title in slots]
                payload = dict(cid=cid, content_hash=row["content_hash"], chapter=seq, turns=delta, stage=1,
                    known_slots=known_slots,
                    target_scopes=sorted(dst for src, dst in self.shared_routes if row["scope"] == src),
                    fields=[*KINDS, "keywords", "event_time", "dormant_candidates"],
                    instruction="只认用户确认的事实和决定，区分建议与设想。给出3–6个同义概念词和原始时间。"
                                "与 known_slots 中已有标题对应的条目优先复用其 slot。"
                                "休眠候选仅限前提变化或可复用经验，跨项目只给脱敏经验和许可的 target_scope。")
                try:
                    extracts.append(_extract(self.executor(payload), delta))
                except (HubError, TimeoutError) as exc:
                    exc.chapter = seq
                    raise
            words = list(dict.fromkeys(w for x in reversed(extracts) for w in x["keywords"]))[:6]
            with self.archive._write() as db:
                if not self._valid(db, row):
                    return False
                db.execute("INSERT OR REPLACE INTO dream_extract VALUES(?,?,?,?,?)",
                           (cid, seq, _hash(hashes), compact(hashes), compact(extracts)))
                if words:
                    _index_keywords(db, chapter, row["title_display"], turns, words)
        return True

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
            raws = db.execute("""SELECT raw_extract FROM dream_extract JOIN chapters USING(cid,seq)
                                 WHERE cid=? ORDER BY seq""", (cid,))
            for record in raws:
                for raw in json.loads(record[0]):
                    for kind in ("fact", "decision", "experience", "dormant_candidates"):
                        for item in raw[kind]:
                            text = item["text"]
                            aid = None
                            if kind == "dormant_candidates":
                                target = item.get("target_scope") or row["scope"]
                                if target != row["scope"] and (row["scope"], target) not in self.shared_routes:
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
            db.execute("INSERT OR REPLACE INTO dream_progress VALUES(?,?)", (cid, row["content_hash"]))
        return True

    def _merged(self, scope):
        if not self.archive.path.exists():
            return []
        where, args = self._eligible()
        with self.archive._read() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='dream_events'").fetchone():
                return []
            stones = TombstoneFilter(db.execute("SELECT kind,target_key,fingerprint,reason FROM tombstones"))
            rows = db.execute(f"""SELECT e.*,a.trigger_tags_json,a.prior_limit,a.status AS state
                FROM dream_events e JOIN conversations c USING(cid) JOIN dream_progress p USING(cid)
                LEFT JOIN dormant_associations a USING(aid)
                WHERE {where} AND (CASE WHEN e.aid IS NULL THEN c.scope ELSE a.target_scope END) IS ?
                  AND p.revision=c.content_hash
                ORDER BY event_time DESC,e.rowid DESC""", [*args, scope]).fetchall()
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

