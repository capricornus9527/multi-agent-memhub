"""本机档案。先在锁外读完整来源，再原子发布一份会话快照。"""
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import math
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat
import uuid
from zipfile import BadZipFile, ZipFile

from . import archive_index
from .config import checked_path, data_path
from .coordination import read_state, save_state
from .db import check_database, file_lock, _setup, _transaction
from .models import HubError, compact, diagnostic_error, invalid, line, now
from .scope import project_path_key

_SURFACES = {"codex": ("desktop",), "antigravity": ("desktop", "cli"),
             "workbuddy": ("desktop",), "dsh": ("desktop",), "chatgpt": ("export",)}
_COLUMNS = """c.cid,c.platform,c.surface,c.external_id,c.scope,c.cwd,c.title_display AS title,
              c.created_at,c.updated_at,c.status,c.model_observed,c.content_hash AS revision,
              c.meta_json"""


def _hash(value):
    return sha256(compact(value).encode()).hexdigest()


# 槽位或 mid 携带正文指纹，只撤回派生线索。主库墓碑同时绑定旧 vuid 和正文。
RETRACTED_DERIVATION = "memory_derivation"
RETRACTED_VERSION = "memory_version"


class TombstoneFilter:
    def __init__(self, stones):
        self.hidden = set()
        self.purged = set()
        self.beliefs = set()
        self.derived_beliefs = set()
        self.version_beliefs = set()
        for stone in stones:
            if stone["kind"] == "hidden_session":
                self.hidden.add(stone["target_key"])
            elif stone["kind"] == "purged_range":
                self.purged.add(stone["target_key"])
            elif stone["kind"] == "retracted_belief":
                key, fingerprint, reason = stone["target_key"], stone["fingerprint"], stone["reason"]
                if reason == RETRACTED_DERIVATION:
                    self.derived_beliefs.add(fingerprint)
                elif reason == RETRACTED_VERSION:
                    self.version_beliefs.add((key, fingerprint))
                else:
                    self.beliefs.add(fingerprint or key)
        self.sources = self.hidden | self.purged

    def __bool__(self):
        return bool(self.sources or self.beliefs or self.derived_beliefs or self.version_beliefs)

    def blocks_belief(self, *keys):
        if self.beliefs.intersection(keys):
            return True
        return any(digest in self.beliefs or "sha256:" + digest in self.beliefs
                   for value in filter(None, keys)
                   for digest in (_hash(value), sha256(value.encode()).hexdigest()))

    def blocks_dream(self, text, *keys):
        return ((bool(self.derived_beliefs) and (text in self.derived_beliefs or _hash(text) in self.derived_beliefs))
                or (bool(self.beliefs) and self.blocks_belief(text, *keys)))

    def blocks_memory(self, mid, slot, vuid, title, body, evidence_json):
        if self.blocks_memory_belief(mid, slot, vuid, title, body):
            return True
        if not self.sources:
            return False
        try:
            refs = json.loads(evidence_json)
        except (ValueError, TypeError, RecursionError):
            return True
        if not isinstance(refs, list) or any(not isinstance(item, dict)
                or not isinstance(item.get("ref"), str) for item in refs):
            return True
        return bool(refs) and all(self._blocks_ref(item["ref"]) for item in refs)

    def blocks_memory_belief(self, mid, slot, vuid, title, body):
        return ((bool(self.version_beliefs) and (vuid, _hash(body)) in self.version_beliefs)
                or (bool(self.beliefs) and self.blocks_belief(mid, slot, vuid, title, body)))

    def _blocks_ref(self, ref):
        # 会话引用也可带命名空间及章节后缀，例如 archive:<cid>#chapter-1。
        return ref in self.sources or bool(self.sources.intersection(re.split(r"[:/#?&=]", ref)))


def _time(value, *, end=False):
    if value in ("今天", "上周", "去年这时"):
        day = datetime.now().date()
        if value == "上周":
            day -= timedelta(days=day.weekday() + (1 if end else 7))
        elif value == "去年这时":
            try:
                day = day.replace(year=day.year - 1)
            except ValueError:
                day = day.replace(year=day.year - 1, day=28)
        value = day.isoformat()
    try:
        if isinstance(value, (float, int)) or str(value).replace(".", "", 1).isdigit():
            seconds = float(value)
            if not math.isfinite(seconds):
                invalid("无效的档案时间")
            while abs(seconds) > 1e11:
                seconds /= 1000
            stamp = datetime.fromtimestamp(seconds, UTC)
        else:
            stamp = datetime.fromisoformat(value)
            if len(value) == 10 and end:
                stamp += timedelta(days=1, microseconds=-1)
            stamp = stamp.astimezone(UTC)
        return stamp.isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, TypeError, OverflowError, OSError):
        invalid("无效的档案时间")


def _normalize(row, mapping):
    key = line(row["external_id"], "external_id", 1024)
    cwd = row.get("cwd")
    try:
        cwd = project_path_key(cwd) if cwd else None
    except HubError:
        cwd = None
    turns = []
    created = row.get("created_at") or row.get("updated_at") or 0
    fallback = created if any(t.get("created_at") for t in row["turns"]) else row.get("updated_at") or created
    for item in row["turns"]:
        stamp = _time(item.get("created_at") or (turns[-1][1] if turns else fallback))
        if item["role"] in ("user", "assistant", "outline") and isinstance(item["text"], str) and item["text"]:
            turns.append((item["role"], stamp, item["text"]))
    title = row.get("title_raw") or (turns[0][2][:80] if turns else key)
    status = row.get("status", "active")
    if status not in ("active", "archived"):
        invalid("无效的会话状态")
    meta = dict(row.get("meta_json") or {})
    if not row.get("created_at") and not (row["turns"] and row["turns"][0].get("created_at")):
        meta["created_unknown"] = True
    return dict(external_id=key, cwd=cwd, scope=mapping.get(cwd), title_raw=title,
                origin_kind=row.get("origin_kind", "unknown"), status=status,
                created_at=_time(row.get("created_at") or (turns[0][1] if turns else created)),
                updated_at=_time(row.get("updated_at") or (turns[-1][1] if turns else created)),
                model_observed=row.get("model_observed"), meta_json=compact(meta),
                turns=turns)


def _index(db, cid, title, turns):
    db.execute("DELETE FROM chapters WHERE cid=?", (cid,))
    db.execute("DELETE FROM turns WHERE cid=?", (cid,))
    db.executemany("""INSERT INTO turns(cid,seq,role,created_at,text_body,snippet_hash)
                      VALUES(?,?,?,?,?,?)""",
                   ((cid, i, role, stamp, text, _hash(text))
                    for i, (role, stamp, text) in enumerate(turns, 1)))
    start = seq = 0
    for end in range(1, len(turns) + 1):
        if (end < len(turns) and end - start < 12
                and datetime.fromisoformat(turns[end][1]) - datetime.fromisoformat(turns[end-1][1])
                < timedelta(minutes=45)):
            continue
        seq += 1
        projection = archive_index.raw_projection(title, (t[2] for t in turns[start:end]))
        heading = turns[start][2][:100].splitlines()[0]
        keywords = archive_index.local_keywords(projection)
        chid = db.execute("""INSERT INTO chapters(cid,seq,start_seq,end_seq,started_at,ended_at,heading,keywords_json)
                             VALUES(?,?,?,?,?,?,?,?)""",
                          (cid, seq, start+1, end, turns[start][1], turns[end-1][1], heading, compact(keywords))).lastrowid
        archive_index.rebuild_chapter_indexes(db, dict(chid=chid), projection)
        start = end


def _public(row):
    item = dict(row)
    item["full_text_available"] = json.loads(item.pop("meta_json")).get("full_text_available", True)
    return item


def _limit(value):
    if type(value) is not int or not 1 <= value <= 100:
        invalid("limit 须为 1 到 100")
    return value


def _diverse(rows, limit):
    # 每轮每个项目或相似闲聊标题先取一条，余量按原顺序回填。
    buckets = {}
    for row in rows:
        key = row["scope"] or row["cwd"] or re.sub(r"[\W\d_]+", "", row["title"].casefold())[:8]
        bucket = buckets.setdefault(key, [])
        if len(bucket) < limit:
            bucket.append(row)
        if len(buckets) >= limit:
            break
    return [group[i] for i in range(limit) for group in buckets.values() if i < len(group)][:limit]


class Archive:
    def __init__(self, hub):
        self.hub = hub
        self.path = data_path(hub.root, "data", "archive.sqlite3")
        self.lock = self.path.with_suffix(".lock")
        self.auth = self.path.with_name("archive_auth.json")

    @contextmanager
    def _write(self):
        if not self.hub._writable:
            raise HubError("FORBIDDEN", "当前服务为只读")
        with file_lock(self.lock):
            check_database(self.path)
            with closing(sqlite3.connect(self.path, autocommit=True)) as db:
                _setup(db)
                db.execute("PRAGMA secure_delete=ON")
                with _transaction(db):
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    if version == 0:
                        db.executescript(Path(__file__).with_name("archive_schema.sql").read_text("utf-8"))
                        archive_index.mark_current(db)
                    elif version != 1:
                        raise HubError("SCHEMA_MISMATCH", "档案版本不兼容")
                    yield db
                db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()

    def verify_indexes(self):
        with self._read() as db:
            return archive_index.verify_archive_indexes(db)

    def rebuild_indexes(self):
        """显式修复 v1 索引。完整校验通过才提交，不改会话、章节或 Dreaming 水位。"""
        with self._write() as db:
            return self._rebuild_indexes(db)

    @staticmethod
    def _rebuild_indexes(db):
        legacy = not archive_index.is_current(db)
        report = archive_index.verify_archive_indexes(db, repair=not legacy)
        if legacy:
            # 旧库可能只有倒排项损坏。逐章替换既会沿用坏索引，也会反复触发安全删除。
            # 仅在原事务中重建两张派生表，发布失败连同旧索引一起回滚。
            for table, columns in (("archive_fts_terms", "terms,singles,identifiers"),
                                   ("archive_fts_tri", "body,tokenize='trigram'")):
                db.execute(f"DROP TABLE {table}")
                db.execute(f"CREATE VIRTUAL TABLE {table} USING fts5({columns})")
                db.execute(f"INSERT INTO {table}({table},rank) VALUES('secure-delete',1)")
            archive_index.verify_archive_indexes(db, repair=True)
        if legacy or report["different"] or report["orphans"]:
            check = archive_index.verify_archive_indexes(db)
            if check["different"] or check["orphans"]:
                raise HubError("INVALID_INDEX", "档案索引与原文不一致")
        for table in ("archive_fts_terms", "archive_fts_tri"):
            db.execute(f"INSERT INTO {table}({table}) VALUES('integrity-check')")
        archive_index.mark_current(db)
        return report

    def initialize(self):
        with self._write():
            pass

    @contextmanager
    def _read(self):
        check_database(self.path)
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True, autocommit=True)) as db:
            _setup(db, readonly=True)
            db.execute("BEGIN")
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise HubError("SCHEMA_MISMATCH", "档案尚未就绪或版本不兼容")
            yield db

    def authorize(self, platform, enabled, *, first_import=False):
        if platform not in _SURFACES or type(enabled) is not bool:
            invalid("未知平台或无效授权")
        if not self.hub._writable:
            raise HubError("FORBIDDEN", "当前服务为只读")
        with file_lock(self.lock):
            state = read_state(self.auth) or {}
            if first_import and platform in state:
                return
            state[platform] = uuid.uuid4().hex if enabled else None
            save_state(self.auth, state)

    def grants(self):
        return {p: token for p, token in (read_state(self.auth) or {}).items()
                if p in _SURFACES and isinstance(token, str) and re.fullmatch("[0-9a-f]{32}", token)}

    def tombstone_filter(self):
        if self.path.exists():
            with self._read() as db:
                return TombstoneFilter(db.execute("SELECT kind,target_key,fingerprint,reason FROM tombstones"))
        return TombstoneFilter(())

    def _stone(self, db, kind, target, fingerprint="", reason=""):
        if kind not in ("hidden_session", "purged_range", "retracted_belief"):
            invalid("未知墓碑类型")
        db.execute("""INSERT INTO tombstones(kind,target_key,fingerprint,reason,created_at,device_id)
                      VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                   (kind, target, fingerprint, reason, now(), self.hub.device_id))
        if kind == "purged_range":
            db.execute("DELETE FROM conversations WHERE cid=?", (target,))
        elif kind == "hidden_session":
            db.execute("UPDATE conversations SET status='hidden_deleted' WHERE cid=?", (target,))

    def record_tombstone(self, kind, target_key, fingerprint="", reason=""):
        with self._write() as db:
            self._stone(db, kind, target_key, fingerprint, reason)

    def is_suppressed(self, target_key, kind=None, fingerprint=None):
        if not self.path.exists():
            return False
        with self._read() as db:
            return bool(db.execute("""SELECT 1 FROM tombstones WHERE target_key=?
                    AND (? IS NULL OR kind=?) AND (? IS NULL OR fingerprint=?)""",
                    (target_key, kind, kind, fingerprint, fingerprint)).fetchone())

    def purge_conversations(self, cids):
        if isinstance(cids, str):
            cids = [cids]
        with self._write() as db:
            for cid in set(cids):
                self._stone(db, "purged_range", line(cid, "cid"))

    def _missing(self, db, platform, surface, account_sig, seen, success, *, confirm_missing=True,
                 check=lambda: None):
        rows = db.execute("""SELECT cid,external_id,account_sig,miss_count,archived_at FROM conversations
                             WHERE platform=? AND surface=? AND status!='hidden_deleted'""",
                          (platform, surface)).fetchall()
        for row in rows:
            check()
            cid = row["cid"]
            if not success or not account_sig or row["account_sig"] != account_sig:
                db.execute("UPDATE conversations SET status='source_unavailable',miss_count=0 WHERE cid=?", (cid,))
            elif row["external_id"] in seen:
                db.execute("""UPDATE conversations SET miss_count=0,
                              status=CASE WHEN archived_at IS NULL THEN 'active' ELSE 'archived' END
                              WHERE cid=? AND (miss_count>0 OR status='source_unavailable')""", (cid,))
            elif confirm_missing:
                db.execute("UPDATE conversations SET miss_count=miss_count+1 WHERE cid=?", (cid,))
                if row["miss_count"] >= 1:
                    self._stone(db, "hidden_session", cid, reason="同一来源连续两次完整枚举缺失")

    def mark_missing_sessions(self, platform, surface, account_sig, seen, *, success=True):
        with self._write() as db:
            self._missing(db, platform, surface, account_sig, set(seen), success)

    def _put(self, db, platform, surface, sig, row):
        # 同一宿主会话的抑制键不含可轮换的账号签名、路径、标题或正文。
        cid = _hash([platform, surface, row["external_id"]])
        if db.execute("""SELECT 1 FROM tombstones WHERE target_key=?
                         AND kind IN ('hidden_session','purged_range')""", (cid,)).fetchone():
            return "suppressed"
        old = db.execute("SELECT * FROM conversations WHERE cid=?", (cid,)).fetchone()
        if old and old["account_sig"] != sig:
            return "unavailable"
        # 宿主可能先发布目录、稍后才建好消息索引。空快照不能擦除已有正文。
        if old and not row["turns"]:
            row["turns"] = [tuple(r) for r in db.execute(
                "SELECT role,created_at,text_body FROM turns WHERE cid=? ORDER BY seq", (cid,))]
        digest = _hash(row)
        if old and (old["content_hash"] == digest or row["updated_at"] < old["updated_at"]):
            return "unchanged"
        turns = row.pop("turns")
        keep_display = old and (old["title_locked"] or old["title_raw"] == row["title_raw"])
        if old and not keep_display and platform in ("antigravity", "codex"):
            from .title_patrol import reconcile_host_title
            keep_display = reconcile_host_title(db, cid, row["title_raw"])
        title = old["title_display"] if keep_display else row["title_raw"]
        values = dict(row, cid=cid, platform=platform, surface=surface, account_sig=sig,
                      content_hash=digest, title_display=title, miss_count=0,
                      archived_at=row["updated_at"] if row["status"] == "archived" else None)
        columns = ",".join(values)
        placeholders = ",".join(":"+k for k in values)
        updates = ",".join(f"{k}=excluded.{k}" for k in values if k != "cid")
        db.execute(f"INSERT INTO conversations({columns}) VALUES({placeholders}) "
                   f"ON CONFLICT(cid) DO UPDATE SET {updates}", values)
        _index(db, cid, title, turns)
        return "updated" if old else "inserted"

    def sync(self, platform, surface="desktop", *, path=None, binary=None, rows=None, account_sig=None,
             cancel_event=None):
        grant = self.grants().get(platform)
        if not grant or platform == "chatgpt" or surface not in _SURFACES[platform]:
            raise HubError("FORBIDDEN", "未获该平台档案授权")
        # 同一来源的枚举不得倒序提交。此锁不阻塞其他来源、撤权、查询或清除。
        lock_options = {"timeout": 0} if cancel_event is not None else {}
        with file_lock(self.path.with_name(f"archive-{platform}-{surface}.lock"), **lock_options):
            key = f"source:{platform}:{surface}"
            previous = None
            if self.path.exists():
                with self._read() as db:
                    found = db.execute("SELECT value FROM archive_meta WHERE key=?", (key,)).fetchone()
                    if found:
                        previous = json.loads(found[0])

            def verify_identity(sig):
                if not sig or previous and previous[0] == grant and previous[1] != sig:
                    raise HubError("FORBIDDEN", "来源身份变化，请重新授权")

            def check():
                if cancel_event is not None and cancel_event.is_set():
                    raise HubError("CANCELLED", "档案采集已取消")

            try:
                check()
                complete = True
                skipped = False
                if rows is None:
                    from .archive_collectors import open_collector

                    def mark_skipped():
                        nonlocal skipped
                        skipped = True

                    with open_collector(self.hub, platform, surface, path=path, binary=binary,
                                        on_skip=mark_skipped, check=check, cancel_event=cancel_event) as source:
                        account_sig, stream, complete = source
                        verify_identity(account_sig)
                        rows = list(stream)
                else:
                    verify_identity(account_sig)
                mapping = self.hub.local_state.project_snapshot()["path_to_scope"]
                normalized = []
                for row in rows:
                    check()
                    normalized.append(_normalize(row, mapping))
                seen = {r["external_id"] for r in normalized}
                if len(seen) != len(normalized):
                    invalid("来源返回重复会话")
            except (HubError, OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
                if (cancel_event is not None and cancel_event.is_set()
                        or isinstance(exc, HubError) and exc.code == "CANCELLED"):
                    return dict(status="cancelled")
                with self._write() as db:
                    if self.grants().get(platform) == grant:
                        self._missing(db, platform, surface, None, (), False)
                error = diagnostic_error(exc)
                return dict(status="source_unavailable", code=error["code"],
                            reason=f"{error['message']}，已保留旧档案")
            counts = defaultdict(int)
            try:
                check()
                with self._write() as db:
                    if self.grants().get(platform) != grant:
                        raise HubError("FORBIDDEN", "枚举期间授权已改变")
                    if not archive_index.is_current(db):
                        self._rebuild_indexes(db)
                        check()
                    identity = compact([grant, account_sig])
                    db.execute("INSERT OR REPLACE INTO archive_meta VALUES(?,?)", (key, identity))
                    for row in normalized:
                        check()
                        counts[self._put(db, platform, surface, account_sig, row)] += 1
                    # 损坏的缓存仍可能对应已入库的会话，跳过后不能将其判定为删除。
                    check()
                    self._missing(db, platform, surface, account_sig, seen, complete,
                                  confirm_missing=not skipped, check=check)
                    check()
            except HubError as exc:
                if exc.code == "CANCELLED":
                    return dict(status="cancelled")
                raise
            if not complete:
                return dict(status="source_unavailable", code="UNAVAILABLE", reason="来源未完成枚举，已保留旧档案", **counts)
            if skipped:
                return dict(status="partial_failure", code="INVALID_RESPONSE", reason="部分来源记录无法读取，已保留旧档案", **counts)
            return dict(status="ok", **counts)

    def refresh(self, *, cancel_event=None):
        results, failures = [], []
        for platform in self.grants():
            if platform != "chatgpt":
                for surface in _SURFACES[platform]:
                    if cancel_event is not None and cancel_event.is_set():
                        return dict(status="cancelled", results=results, failures=failures)
                    try:
                        result = self.sync(platform, surface, cancel_event=cancel_event)
                    except Exception as exc:
                        error = diagnostic_error(exc)
                        result = dict(status="cancelled" if error["code"] == "CANCELLED" else "source_unavailable",
                                      code=error["code"], reason=error["message"])
                    result = dict(result, platform=platform, surface=surface)
                    results.append(result)
                    if result["status"] == "cancelled":
                        return dict(status="cancelled", results=results, failures=failures)
                    if result["status"] != "ok":
                        failures.append(result)
        status = "ok"
        if failures:
            status = ("source_unavailable" if all(r["status"] == "source_unavailable" for r in results)
                      else "partial_failure")
        return dict(status=status, results=results, failures=failures)

    def import_chatgpt_export(self, path):
        rows = [_normalize(row, {}) for row in _export(checked_path(self.hub.runtime.external(path)))]
        # 用户显式选包只授权导入的本机副本。显式撤权后不能由重导偷偷开启。
        self.authorize("chatgpt", True, first_import=True)
        counts = defaultdict(int)
        with self._write() as db:
            if "chatgpt" not in self.grants():
                raise HubError("FORBIDDEN", "ChatGPT 档案已停用")
            if not archive_index.is_current(db):
                self._rebuild_indexes(db)
            for row in rows:
                counts[self._put(db, "chatgpt", "export", "export", row)] += 1
        return dict(counts)

    def _filter(self, scope, platform, include_deleted=False, include_unscoped=None):
        allowed = [p for p in self.grants() if platform is None or platform == p]
        clauses = ["c.origin_kind='user'", "c.platform IN (" + ",".join("?" for _ in allowed) + ")"]
        clauses.append("NOT EXISTS(SELECT 1 FROM tombstones t WHERE t.target_key=c.cid AND t.kind='purged_range')")
        if not include_deleted:
            clauses.append("c.status!='hidden_deleted'")
            clauses.append("NOT EXISTS(SELECT 1 FROM tombstones t WHERE t.target_key=c.cid AND t.kind='hidden_session')")
        if scope:
            clauses.append("(c.scope=? OR c.scope IS NULL)" if include_unscoped else "c.scope=?")
            allowed.append(scope)
        elif include_unscoped is False:
            clauses.append("c.scope IS NOT NULL")
        return " AND ".join(clauses), allowed

    def recent_chats(self, scope=None, platform=None, include_unscoped=True, limit=10):
        _limit(limit)
        where, args = self._filter(scope, platform, include_unscoped=include_unscoped)
        if not self.path.exists():
            return dict(items=[])
        with self._read() as db:
            rows = db.execute(f"""SELECT {_COLUMNS} FROM conversations c WHERE {where}
                                  ORDER BY c.updated_at DESC,c.cid""", args)
            items = _diverse((_public(r) for r in rows), limit)
            for item in items:
                item["tail"] = _tail(db, item["cid"], 600)[0]
            return dict(items=items)

    def blocked_live(self, platform, surface, external_id):
        if not self.path.exists():
            return False
        cid = _hash([platform, surface, external_id])
        with self._read() as db:
            return bool(db.execute("""SELECT 1 FROM tombstones WHERE target_key=? AND kind!='retracted_belief'
                UNION ALL SELECT 1 FROM conversations WHERE cid=? AND origin_kind!='user'""", (cid, cid)).fetchone())

    def relay_candidates(self, scope, cwd, source, conversation, hint):
        if not self.path.exists() or not self.grants():
            return []
        where, args = self._filter(scope, source)
        with self._read() as db:
            rows = db.execute(f"""SELECT {_COLUMNS} FROM conversations c WHERE {where} AND c.cwd=?
                ORDER BY c.updated_at DESC,c.cid""", [*args, cwd])
            choices = []
            for row in rows:
                item = _public(row)
                if (conversation and conversation not in (item["cid"], item["external_id"])
                        or hint and hint not in item["title"].casefold()):
                    continue
                choices.append(dict(source=item["platform"], surface=item["surface"], conversation=item["cid"],
                                    external_id=item["external_id"], title=item["title"], updated=item["updated_at"],
                                    revision=item["revision"], fragments=item["full_text_available"],
                                    status=item["status"], archive=True))
                if len(choices) == 5:
                    break
            return choices

    def relay_tail(self, scope, cwd, choice):
        where, args = self._filter(scope, choice["source"])
        with self._read() as db:
            row = db.execute(f"""SELECT 1 FROM conversations c WHERE {where}
                AND c.cwd=? AND c.cid=? AND c.content_hash=? AND c.status=?""",
                [*args, cwd, choice["conversation"], choice["revision"], choice["status"]]).fetchone()
            return _tail(db, choice["conversation"], 6000) if row else ([], False)

    def conversation_search(self, query, scope=None, platform=None, date_from=None, date_to=None,
                            include_deleted=False, limit=10):
        query, terms, tri = archive_index.archive_queries(line(query, "query", 512))
        where, args = self._filter(scope, platform, include_deleted)
        lower = _time(date_from) if date_from is not None else None
        upper = _time(date_to, end=True) if date_to is not None else None
        if lower and upper and lower > upper:
            invalid("开始时间晚于结束时间")
        if lower:
            where += " AND h.ended_at>=?"
            args.append(lower)
        if upper:
            where += " AND h.started_at<=?"
            args.append(upper)
        _limit(limit)
        if not self.path.exists():
            return dict(items=[])
        scores, results = defaultdict(float), {}
        pool = max(100, limit * 5)
        columns = f"""{_COLUMNS},h.chid,h.seq AS chapter_seq,h.heading,h.start_seq,h.end_seq,
                      h.started_at,h.ended_at,h.generated_by,h.keywords_json,h.summary"""
        with self._read() as db:
            for table, match in (("archive_fts_terms", terms), ("archive_fts_tri", tri)):
                if not match:
                    continue
                hits = db.execute(f"""SELECT {columns}
                                    FROM {table} JOIN chapters h ON h.chid={table}.rowid
                                    JOIN conversations c ON c.cid=h.cid
                                    WHERE {table} MATCH ? AND {where}
                                    ORDER BY bm25({table}),h.started_at DESC,h.chid LIMIT ?""",
                                  [match, *args, pool])
                for rank, row in enumerate(hits, 1):
                    scores[row["chid"]] += 1 / (60 + rank)
                    results[row["chid"]] = row
            for rank, row in enumerate(archive_index.extra_hits(db, columns, where, args, query, pool), 1):
                scores.setdefault(row["chid"], 1 / (60 + rank))
                results[row["chid"]] = row

            def ordered():
                for chid in sorted(scores, key=scores.get, reverse=True):
                    row = results[chid]
                    basis = archive_index.match_basis(db, row, query)
                    if basis:
                        item = _public(row)
                        for field in ("generated_by", "keywords_json", "summary"):
                            del item[field]
                        yield dict(item, score=scores[chid], **basis)

            return dict(items=_diverse(ordered(), limit))

    def conversation_chapter(self, cid, chapter_seq=None, around_turn=None, include_deleted=False,
                             *, offset=0, limit=None, max_bytes=None, text_offset=0, revision=None):
        """旧签名完整读取。显式分页时目录按章节、正文按回合分页。保持选择条件不变，下一页传入 **next_page。
        text_offset 是当前回合内的 UTF-8 字节偏移。预算覆盖整个紧凑 JSON 响应。
        """
        if chapter_seq is not None and around_turn is not None:
            invalid("请只指定章节号或轮次")
        selected = chapter_seq is not None or around_turn is not None
        paged = bool(offset or text_offset or revision is not None or limit is not None or max_bytes is not None)
        limit = _limit(50 if limit is None else limit)
        max_bytes = 16384 if max_bytes is None else max_bytes
        if (any(type(n) is not int or not 0 <= n < 2**63 - 1 for n in (offset, text_offset))
                or any(n is not None and (type(n) is not int or not 1 <= n < 2**63)
                       for n in (chapter_seq, around_turn)) or (text_offset and not selected)):
            invalid("章节、轮次或分页位置无效")
        if type(max_bytes) is not int or not 1024 <= max_bytes <= 16384:
            invalid("max_bytes 须为 1024 到 16384")
        where, args = self._filter(None, None, include_deleted)
        if not self.path.exists():
            raise HubError("NOT_FOUND", "无可用档案")
        with self._read() as db:
            row = db.execute(f"SELECT {_COLUMNS} FROM conversations c WHERE c.cid=? AND {where}",
                             [cid, *args]).fetchone()
            if not row:
                raise HubError("NOT_FOUND", "无可用档案")
            if revision is not None and row["revision"] != revision:
                raise HubError("VERSION_CONFLICT", "会话已修订，请从第一页重新读取")
            result = dict(conversation=_public(row), chapters=[], next_page=None)
            if not paged:
                result["chapters"] = [_chapter_info(ch) for ch in db.execute("""
                    SELECT seq,start_seq,end_seq,started_at,ended_at,heading,summary,0 AS summary_truncated
                    FROM chapters WHERE cid=? ORDER BY seq""", (cid,))]
                if selected:
                    for ch in result["chapters"]:
                        if ch["seq"] == chapter_seq or (around_turn and ch["start_seq"] <= around_turn <= ch["end_seq"]):
                            result["turns"] = [dict(t) for t in db.execute("""
                                SELECT seq,role,created_at,snippet_hash,text_body AS text FROM turns
                                WHERE cid=? AND seq BETWEEN ? AND ? ORDER BY seq""",
                                (cid, ch["start_seq"], ch["end_seq"]))]
                            break
                    else:
                        invalid("章节或轮次不存在")
                return result
            sql = """SELECT seq,start_seq,end_seq,started_at,ended_at,heading,
                     substr(summary,1,512) AS summary,length(summary)>512 AS summary_truncated
                     FROM chapters WHERE cid=?"""
            if not selected:
                rows = db.execute(sql + " ORDER BY seq LIMIT ? OFFSET ?", (cid, limit + 1, offset))
                return _page(result, rows, "chapters", limit, offset, 0, max_bytes)
            chapter = db.execute(sql + " AND (seq=? OR ? BETWEEN start_seq AND end_seq)",
                                 (cid, chapter_seq, around_turn)).fetchone()
            if not chapter:
                invalid("章节或轮次不存在")
            result["chapters"].append(_chapter_info(chapter))
            result["turns"] = []
            start = chapter["start_seq"] + offset
            if start > chapter["end_seq"]:
                invalid("回合偏移超出章节")
            rows = db.execute("""SELECT seq,role,created_at,snippet_hash,
                substr(CAST(text_body AS BLOB),CASE WHEN seq=? THEN ? ELSE 1 END,?) AS chunk,
                length(CAST(text_body AS BLOB)) AS total FROM turns
                WHERE cid=? AND seq BETWEEN ? AND ? ORDER BY seq LIMIT ?""",
                (start, text_offset + 1, max_bytes, cid, start, chapter["end_seq"], limit + 1))
            return _page(result, rows, "turns", limit, offset, text_offset, max_bytes)


def _chapter_info(row):
    info = dict(row)
    if info["summary"] is not None:
        info["summary_source"] = "generated"
    if not info["summary_truncated"]:
        del info["summary_truncated"]
    return info


def _page(result, rows, field, limit, offset, text_offset, budget):
    items = result[field]
    revision = result["conversation"]["revision"]

    def fits():
        return len(compact(result).encode()) <= budget

    def cursor(index, byte=0):
        return dict(offset=offset + index, text_offset=byte, revision=revision)

    for index, row in enumerate(rows):
        if index == limit:
            result["next_page"] = cursor(index)
            break
        byte = text_offset if index == 0 else 0
        if field == "chapters":
            item = _chapter_info(row)
        else:
            if byte >= row["total"] or not row["chunk"] or row["chunk"][0] & 0xc0 == 0x80:
                invalid("正文偏移必须落在 UTF-8 字符起点")
            # SQL 最多取一页字节，忽略末尾不完整字符，续页从已返回的字节数继续。
            text = row["chunk"].decode("utf-8", errors="ignore")
            item = dict(seq=row["seq"], role=row["role"], created_at=row["created_at"],
                        text=text, snippet_hash=row["snippet_hash"])
            if byte:
                item.update(text_offset=byte, partial=True)
        items.append(item)
        result["next_page"] = cursor(index + 1)
        if fits() and (field == "chapters" or byte + len(text.encode()) == row["total"]):
            continue
        if index:
            items.pop()
            result["next_page"] = cursor(index)
            break
        # 首行也放不下时先压缩展示元数据，保留会话标识、修订与回合区间。
        if field == "turns":
            # 先为至少一个完整字符和它的续页位置留足空间，避免恰好只装得下元数据。
            item.update(text=text[:1], text_offset=byte, partial=True)
            result["next_page"] = cursor(0, byte + len(item["text"].encode()))
        chapter = result["chapters"][0]
        if not fits() and chapter.get("summary"):
            chapter.update(summary=None, summary_truncated=True)
        if not fits():
            chapter["heading"] = ""
            result["metadata_truncated"] = True
            for key in ("title", "cwd", "external_id", "model_observed"):
                result["conversation"][key] = None
            if not fits():
                result["conversation"]["scope"] = None
        if field == "turns":
            lo, hi = 0, len(text)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                item["text"] = text[:mid]
                result["next_page"] = cursor(0, byte + len(item["text"].encode()))
                if fits():
                    lo = mid
                else:
                    hi = mid - 1
            if not lo:
                invalid("预算不足以容纳回合信息")
            item["text"] = text[:lo]
            end = byte + len(item["text"].encode())
            if end < row["total"]:
                result["next_page"] = cursor(0, end)
                break
            result["next_page"] = cursor(1)
            if not byte:
                del item["partial"]
        if not fits():
            invalid("预算不足以容纳章节信息")
    else:
        result["next_page"] = None
    if not fits():
        invalid("预算不足以容纳会话信息")
    return result


def _tail(db, cid, budget):
    messages = []
    for row in db.execute("SELECT role,text_body FROM turns WHERE cid=? ORDER BY seq DESC", (cid,)):
        if budget <= 0:
            return messages[::-1], True
        messages.append(dict(role=row[0], text=row[1][-budget:]))
        budget -= len(row[1])
    return messages[::-1], budget < 0


def _export(path):
    try:
        if path.suffix.lower() == ".zip":
            with ZipFile(path) as bundle:
                matches = []
                for entry in bundle.infolist():
                    member = PureWindowsPath(entry.orig_filename)
                    if (member.anchor or ".." in member.parts or ":" in entry.orig_filename
                            or "\0" in entry.orig_filename or stat.S_ISLNK(entry.external_attr >> 16)
                            or entry.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                        invalid("导出包包含不安全路径或链接")
                    if member.name == "conversations.json":
                        matches.append(entry)
                if len(matches) != 1 or matches[0].file_size > 512 * 1024**2:
                    invalid("导出包须含唯一的 conversations.json 且不超过 512 MiB")
                with bundle.open(matches[0]) as stream:
                    data = json.load(stream)
        elif path.name == "conversations.json":
            data = json.loads(path.read_bytes())
        else:
            invalid("请选择 conversations.json 或官方 ZIP 导出包")
        if not isinstance(data, list):
            invalid("导出格式无效")
        for chat in data:
            mapping = chat["mapping"]
            key = chat.get("current_node")
            if not key:
                key = next(reversed(mapping), None)
            seen, turns, model = set(), [], None
            while key:
                if key in seen:
                    invalid("导出分支循环引用")
                seen.add(key)
                node = mapping[key]
                key = node.get("parent")
                msg = node.get("message") or {}
                role = (msg.get("author") or {}).get("role")
                meta = msg.get("metadata") or {}
                if role not in ("user", "assistant") or meta.get("is_visually_hidden_from_conversation"):
                    continue
                content = msg.get("content") or {}
                text = "\n".join(p for p in content.get("parts", []) if isinstance(p, str))
                if text:
                    model = model or meta.get("model_slug")
                    turns.append(dict(role=role, text=text, created_at=msg.get("create_time")))
            yield dict(external_id=chat.get("conversation_id") or chat.get("id"), origin_kind="user",
                       title_raw=chat.get("title"), created_at=chat.get("create_time"),
                       updated_at=chat.get("update_time"), model_observed=model, turns=turns[::-1],
                       status="archived" if chat.get("is_archived") else "active")
    except (BadZipFile, ValueError, AttributeError, KeyError, TypeError, RecursionError) as exc:
        raise HubError("INVALID_ARGUMENT", "无法解析 ChatGPT 导出包") from exc
