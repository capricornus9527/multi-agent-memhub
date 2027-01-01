"""独立本机资料目录。只复用 SQLite 连接与互斥机制，不初始化核心记忆库。"""
from contextlib import closing, contextmanager
import http.client
import json
import msvcrt
import os
from pathlib import Path
import re
import sqlite3
import stat
from urllib.parse import urlsplit
import uuid
import xml.etree.ElementTree as ET
import zipfile
import zlib
import _winapi

from .config import LOCK_TIMEOUT, checked_path, overlaps, protected_storage, runtime, test_host
from .db import Database, _busy_errors, _transaction, file_lock
from .local_state import LocalState, SOURCE_TYPES, valid_zotero_url
from .models import HubError, compact, invalid, line
from .scope import _plain, _strip_prefix, normalize_workspace_path

CATALOG_SCHEMA_VERSION = 1
_BATCH_SCHEMA = """
CREATE TABLE inbox_batch(
    batch_id TEXT PRIMARY KEY NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','completed')),
    created_at TEXT NOT NULL, finished_at TEXT
) STRICT;
"""
_SCHEMA = """
CREATE TABLE catalog_meta(
    source_id TEXT NOT NULL, path TEXT NOT NULL, mtime_ns INTEGER NOT NULL, file_size INTEGER NOT NULL,
    PRIMARY KEY(source_id,path)
) STRICT;
CREATE TABLE catalog_item(
    id INTEGER PRIMARY KEY, source_id TEXT NOT NULL, source_type TEXT NOT NULL, path TEXT NOT NULL,
    title TEXT NOT NULL, summary TEXT NOT NULL, metadata_json TEXT NOT NULL,
    FOREIGN KEY(source_id,path) REFERENCES catalog_meta(source_id,path) ON DELETE CASCADE
) STRICT;
CREATE INDEX catalog_by_source ON catalog_item(source_id,path);
CREATE VIRTUAL TABLE catalog_fts USING fts5(title,summary,path,tokenize='trigram');
CREATE TRIGGER catalog_insert AFTER INSERT ON catalog_item BEGIN
    INSERT INTO catalog_fts(rowid,title,summary,path) VALUES(new.id,new.title,new.summary,new.path);
END;
CREATE TRIGGER catalog_delete AFTER DELETE ON catalog_item BEGIN
    DELETE FROM catalog_fts WHERE rowid=old.id;
END;
CREATE TABLE inbox_move_log(
    batch_id TEXT NOT NULL, seq INTEGER NOT NULL, src_path TEXT NOT NULL, dst_path TEXT NOT NULL,
    file_size INTEGER, sha256 TEXT, status TEXT NOT NULL
        CHECK(status IN ('pending','moved','skipped','failed','undoing','undone')), error TEXT,
    created_at TEXT NOT NULL, undone_at TEXT, restored_path TEXT, intent_id TEXT,
    PRIMARY KEY(batch_id,seq)
) STRICT;
CREATE INDEX inbox_recent ON inbox_move_log(created_at DESC);
""" + _BATCH_SCHEMA


def plain_directory(raw):
    if isinstance(raw, Path):
        raw = str(raw)
    if not normalize_workspace_path(raw) or ".." in Path(raw).parts:
        invalid("需要真实存在且不经过链接或重解析点的绝对目录")
    return Path(os.path.normpath(_strip_prefix(raw)))


def _regular(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1
            or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        invalid("文件必须是非链接的普通文件")
    return info


def plain_file(path):
    plain_directory(path.parent)
    info = _regular(path.lstat())
    if ":" in path.name or path != Path(_strip_prefix(os.path.realpath(path, strict=True))):
        invalid("文件必须是非链接的普通文件")
    return info


def _file_stamp(info):
    if not info.st_ino:
        invalid("无法核实文件标识")
    # Windows 的文件标识可超过 SQLite 有符号整数范围。
    return info.st_mtime_ns, info.st_size, str(info.st_dev), str(info.st_ino)


def open_file(path, *, delete=False, create=False):
    # 仅共享读。副本从 CREATE_NEW 起持有同一可读写、可删除句柄，直到发布或回滚。
    share_read, open_reparse, create_new = 0x1, 0x00200000, 1
    access = _winapi.GENERIC_READ | (0x10000 if delete else 0)
    if create:
        access |= _winapi.GENERIC_WRITE
    handle = _winapi.CreateFile(str(path), access, share_read, 0,
                                create_new if create else _winapi.OPEN_EXISTING, open_reparse, 0)
    try:
        fd = msvcrt.open_osfhandle(handle, (os.O_RDWR if create else os.O_RDONLY) | os.O_BINARY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    try:
        return os.fdopen(fd, "r+b" if create else "rb")
    except BaseException:
        os.close(fd)
        raise


def verified_info(stream, expected):
    actual = _regular(os.fstat(stream.fileno()))
    if not os.path.samestat(expected, actual) or actual.st_nlink != expected.st_nlink:
        invalid("文件已被替换")
    return actual


def _zotero_snapshot(path):
    return path.name.casefold() == "zotero.sqlite.bak" or path.suffix.lower() == ".json"


def _checkpoint(path):
    return any(part.casefold() == ".ipynb_checkpoints" for part in path.parts)


def external_source(paths, raw):
    if not isinstance(raw, (str, Path)) or "\0" in str(raw):
        invalid("请提供有效的来源绝对路径")
    path = paths.external(Path(_strip_prefix(str(raw))))
    if any(overlaps(path, protected) for protected in protected_storage(paths)):
        invalid("来源不能与用户数据目录重叠")
    return path


def _source_path(paths, kind, raw):
    path = external_source(paths, raw)
    if kind == "jupyter" and _checkpoint(path):
        invalid("不能将 Jupyter 检查点目录或其子目录作为来源")
    if path.name.casefold() == "zotero.sqlite":
        invalid("禁止读取活跃 zotero.sqlite，请使用本地 API、JSON 快照或 zotero.sqlite.bak")
    if kind == "zotero" and _zotero_snapshot(path):
        try:
            plain_file(path)
        except OSError:
            invalid("Zotero 快照文件不存在或不可读")
        return path
    return plain_directory(path)


def check_limit(limit):
    if type(limit) is not int or not 1 <= limit <= 500:
        invalid("limit 必须为 1..500 的整数")


def _directory_source(source):
    return source.get("path") and not (source["source_type"] == "zotero" and _zotero_snapshot(Path(source["path"])))


def covers_directory(source, directory):
    """按登记路径判断覆盖范围，目录离线或已被替换时也不得漏掉祖先。"""
    return source.get("path") and directory.is_relative_to(source["path"]) and _directory_source(source)


def directory_identity(path):
    info = plain_directory(path).stat()
    if not info.st_ino:
        invalid("无法核实目录文件标识")
    return [str(info.st_dev), str(info.st_ino)]


def _directory_binding(paths, state, source, *, registering=False):
    """只核对登记位置和最近的项目祖先，绝不追随重绑后的新路径。"""
    if not _directory_source(source) or source.get("mode") == "path_only":
        return source
    path = external_source(paths, source["path"])
    mapping = state["path_to_scope"]
    history = state.get("binding_history", {})
    keys = [os.path.normcase(p) for p in (path, *path.parents)]
    # 最近项目之下（无项目时含全部祖先）的历史只追加，解绑也不会回退。
    # 只看当前映射会漏掉两次扫描之间短暂出现过的项目。
    key, watermark = None, 0
    for p in keys:
        if p in mapping:
            key = p
            break
        watermark += len(history.get(p, ()))
    scope = mapping.get(key)
    revision = state.get("binding_revisions", {}).get(key)
    if not registering:
        if "mode" not in source:
            # 存量白名单没有登记时刻。曾解绑或被其他项目使用过的地址不能自动认领。
            if any(e["scope"] != mapping.get(p) for p in keys for e in history.get(p, ())):
                raise HubError("VERSION_CONFLICT", "旧来源的项目归属有变")
        elif (source["scope"], source["binding_path"]) != (scope, key):
            raise HubError("VERSION_CONFLICT", "原项目已解绑或目录归属有变")
        elif source["binding_revision"] != revision or source.get("binding_watermark", 0) != watermark:
            raise HubError("VERSION_CONFLICT", "项目绑定代次已变")
    identity = directory_identity(path)
    if "directory_id" in source:
        if source["directory_id"] != identity:
            raise HubError("VERSION_CONFLICT", "原址的目录对象已更换")
        return source
    return dict(source, mode="bound", directory_id=identity, scope=scope,
                binding_path=key, binding_revision=revision, binding_watermark=watermark)


class Catalog(Database):
    def __init__(self, root, *, http_opener=None):
        self.runtime = runtime(root)
        self.root = self.runtime.user_root
        self.directory = self.root / "data"
        self.path = self.directory / "catalog.sqlite3"
        self.lock = self.directory / "catalog.lock"
        self.http_opener = http_opener
        self._check_paths()
        self.state = LocalState(self.root)

    def _check_paths(self):
        checked_path(self.root)
        for path in (self.directory, self.lock, self.path, self.directory / "local_state.json",
                     self.directory / "local_state.lock", *(Path(str(self.path) + suffix)
                                                           for suffix in ("-wal", "-shm", "-journal"))):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or
                    (path != self.directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
                invalid("本机目录库和状态文件不能重定向")

    def initialize(self):
        with self.write():
            pass

    @contextmanager
    def _locked_writer(self, timeout=LOCK_TIMEOUT):
        self._check_paths()
        self.directory.mkdir(parents=True, exist_ok=True)
        # Database._writer 在退出事务后按 WAL 阈值做 PASSIVE 检查点，关闭连接后才释放锁。
        with file_lock(self.lock, timeout), _busy_errors(), self._writer() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                with _transaction(conn):
                    conn.executescript(_SCHEMA)
                    conn.execute(f"PRAGMA user_version={CATALOG_SCHEMA_VERSION}")
            elif version != CATALOG_SCHEMA_VERSION:
                raise HubError("SCHEMA_MISMATCH", "本机资料目录架构版本不兼容")
            elif not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='inbox_batch'").fetchone():
                # 早期 v1 只有逐条终态日志，首次写入时补齐批次，保留原有撤销记录。
                with _transaction(conn):
                    conn.executescript(_BATCH_SCHEMA)
                    conn.execute("ALTER TABLE inbox_move_log ADD COLUMN intent_id TEXT")
                    conn.execute("""INSERT INTO inbox_batch
                        SELECT batch_id,'completed',min(created_at),max(created_at)
                        FROM inbox_move_log GROUP BY batch_id""")
            # v1 首次写入先接住旧最大编号，必须早于移除来源或全量重建。
            if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='catalog_sequence'").fetchone():
                with _transaction(conn):
                    conn.execute("""CREATE TABLE catalog_sequence(
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1), last_id INTEGER NOT NULL) STRICT""")
                    conn.execute("INSERT INTO catalog_sequence SELECT 1,coalesce(max(id),0) FROM catalog_item")
            # v1 旧行没有文件身份，不能用现址反填给旧编号。下次扫描重新提取并分配新编号。
            if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='catalog_file'").fetchone():
                with _transaction(conn):
                    conn.execute("""CREATE TABLE catalog_file(
                        source_id TEXT NOT NULL, path TEXT NOT NULL, dev TEXT NOT NULL, ino TEXT NOT NULL,
                        PRIMARY KEY(source_id,path),
                        FOREIGN KEY(source_id,path) REFERENCES catalog_meta(source_id,path) ON DELETE CASCADE
                    ) STRICT""")
            yield conn

    @contextmanager
    def write(self, timeout=LOCK_TIMEOUT):
        with self._locked_writer(timeout) as conn, _transaction(conn):
            yield conn

    def read(self):
        return self._catalog_reader(strict=False)

    def read_strict(self):
        return self._catalog_reader(strict=True)

    @contextmanager
    def _catalog_reader(self, *, strict):
        self._check_paths()
        if strict and not self.path.exists():
            yield None
            return
        # 普通读可固定活跃 WAL 快照，严格读还需避免空闲库新建边车。两者仅检查目录库版本。
        with self.strict_snapshot(self.path, self._reader) if strict else self._reader() as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] != CATALOG_SCHEMA_VERSION:
                raise HubError("SCHEMA_MISMATCH", "本机资料目录架构版本不兼容")
            yield conn

    def list_sources(self):
        self._check_paths()
        return {"sources": list(self.checked_sources(self.state.read_readonly()))}

    def checked_sources(self, state, *, directory=None):
        """按同一份绑定快照核验。指定目录时不探测其他来源的磁盘路径。"""
        for source in state["catalog_sources"]:
            if directory is not None and not covers_directory(source, directory):
                continue
            try:
                _directory_binding(self.runtime, state, source)
                if _directory_source(source) and "mode" not in source:
                    source = dict(source, mode="bound", status="pending_check")
            except (HubError, OSError) as exc:
                source = dict(source, mode="bound", status="paused_rebound", warning=str(exc))
            yield source

    def _require_source(self, source_id):
        for source in self.state.read_readonly()["catalog_sources"]:
            if source["id"] == source_id:
                return source
        invalid("未找到目录来源")

    def add_source(self, source_type, *, path=None, api_url=None, label=None, mode="bound"):
        if source_type not in SOURCE_TYPES or (api_url is None) == (path is None):
            invalid("需要有效来源类型，path 与 api_url 必须且只能指定一项")
        if api_url is not None:
            if source_type != "zotero" or not valid_zotero_url(api_url):
                invalid("仅支持无凭证、显式端口的本机 Zotero HTTP API")
            default = "Zotero API"
        else:
            path = _source_path(self.runtime, source_type, path)
            default = path.name or path.anchor
            path = str(path)
        item = dict(id=str(uuid.uuid4()), source_type=source_type, path=path,
                    api_url=api_url, label=default if label is None else line(label, "label"))
        if mode not in ("bound", "path_only") or mode == "path_only" and not _directory_source(item):
            invalid("目录授权模式须为 bound 或 path_only，按路径授权仅适用于目录")
        if _directory_source(item):
            item["mode"] = mode

        def add(sources):
            for existing in sources:
                if existing["source_type"] != source_type:
                    continue
                if ((api_url and existing.get("api_url") == api_url)
                        or (path and existing.get("path") and Path(existing["path"]) == Path(path))):
                    invalid("该来源已在白名单中")
            item.update(_directory_binding(self.runtime, self.state.read_readonly(), item, registering=True))
            return sources + [item]

        with self.write():
            self.state.edit_catalog_sources(add)
        return item

    def remove_source(self, source_id):
        self._require_source(source_id)
        with self._locked_writer() as conn:
            self._require_source(source_id)
            with _transaction(conn):
                conn.execute("DELETE FROM catalog_meta WHERE source_id=?", (source_id,))
            # 提交后仍持有 catalog.lock，防止扫描在撤权前重新收录。状态写失败可重试。
            self.state.edit_catalog_sources(lambda rows: [s for s in rows if s["id"] != source_id])
        return {"id": source_id, "deleted": True}

    def scan(self, *, source_id=None, rebuild=False):
        if type(rebuild) is not bool:
            invalid("rebuild 必须是布尔值")
        if source_id is not None:
            self._require_source(source_id)
        result = dict(indexed=0, skipped=0, removed=0, warnings=[])
        with self.write() as conn:
            sources = [self._require_source(source_id)] if source_id else self.state.read_readonly()["catalog_sources"]
            if source_id is None:
                result["removed"] = conn.execute(
                    "DELETE FROM catalog_meta WHERE source_id NOT IN (SELECT value FROM json_each(?))",
                    (compact([s["id"] for s in sources]),)).rowcount
            for source in sources:
                sid = source["id"]
                conn.execute("SAVEPOINT scan_source")
                counts = dict(indexed=0, skipped=0, removed=0, warnings=[])
                try:
                    checked = _directory_binding(self.runtime, self.state.read_readonly(), source)
                    if checked is not source:
                        self.state.edit_catalog_sources(lambda rows: [checked if s == source else s for s in rows])
                    if rebuild:
                        conn.execute("DELETE FROM catalog_meta WHERE source_id=?", (sid,))
                    self._scan_source(conn, checked, counts)
                    _directory_binding(self.runtime, self.state.read_readonly(), checked)
                except (HubError, OSError) as exc:
                    conn.execute("ROLLBACK TO scan_source")
                    result["warnings"].append(f"{source['label']}：paused_rebound，{exc}，请核对后移除并重新添加")
                else:
                    for key in result:
                        result[key] += counts[key]
                conn.execute("RELEASE scan_source")
        return result

    def _scan_source(self, conn, source, result):
        sid, kind = source["id"], source["source_type"]
        old = {p: (mtime, size, dev, ino) for p, mtime, size, dev, ino in conn.execute("""
            SELECT path,mtime_ns,file_size,dev,ino FROM catalog_meta
            LEFT JOIN catalog_file USING(source_id,path) WHERE source_id=?""", (sid,))}
        warnings = result["warnings"]
        try:
            if kind == "jupyter" and _checkpoint(Path(source["path"])):
                paths = []  # 旧白名单也不得保留检查点索引。
            elif source.get("api_url"):
                paths = [source["api_url"]]
            elif kind == "zotero" and _zotero_snapshot(Path(source["path"])):
                paths = [external_source(self.runtime, source["path"])]
            else:
                paths = _files(kind, _source_path(self.runtime, kind, source["path"]))
            for path in paths:
                name = str(path)
                previous = old.pop(name, None)
                try:
                    if isinstance(path, Path):
                        info = plain_file(path)
                        if not (-(2**63) <= info.st_mtime_ns < 2**63 and 0 <= info.st_size < 2**63):
                            raise ValueError("修改时间或文件大小超出 SQLite 整数范围")
                        stamp = _file_stamp(info)
                        if previous == stamp:
                            result["skipped"] += 1
                            continue
                        items = _extract_file(kind, path, info)
                    else:
                        stamp = (0, 0)
                        items = _api_items(path, self.http_opener, isolated=self.runtime.isolated)
                except _READ_ERRORS as exc:
                    # 消失、不再安全或已损坏的文件不能继续返回过期摘要。
                    # 暂时占用和 API 离线则留待下次增量重试。
                    transient = isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError)
                    if previous and isinstance(path, Path) and not transient:
                        old[name] = previous
                    warnings.append(f"{name}：{exc}")
                    continue
                _replace_items(conn, source, path, stamp, items)
                result["indexed"] += len(items)
        except (HubError, OSError) as exc:
            warnings.append(f"{source['label']}：{exc}")
            return
        conn.executemany("DELETE FROM catalog_meta WHERE source_id=? AND path=?", ((sid, p) for p in old))
        result["removed"] += len(old)

    def search(self, query="", *, source_type=None, source_id=None, limit=50):
        from .context_pack import attachment_revision
        check_limit(limit)
        if not isinstance(query, str) or "\0" in query or len(query) > 512:
            invalid("query 需要 512 字以内的文本")
        if source_type is not None and source_type not in SOURCE_TYPES:
            invalid("无效来源类型")
        where, args = ["i.source_id IN (SELECT value FROM json_each(?))"], []
        for key, value in (("source_type", source_type), ("source_id", source_id)):
            if value is not None:
                where.append("i." + key + "=?")
                args.append(line(value, key))
        terms = query.split()
        long = [term for term in terms if len(term) >= 3]
        sql = """SELECT i.*,m.mtime_ns,m.file_size FROM catalog_item i
                 JOIN catalog_meta m USING(source_id,path)"""
        if long:
            sql += " JOIN catalog_fts ON catalog_fts.rowid=i.id"
            where.append("catalog_fts MATCH ?")
            args.append(" AND ".join('"' + t.replace('"', '""') + '"' for t in long))
        for term in terms:
            if len(term) < 3:
                where.append("instr(lower(i.title||char(10)||i.summary||char(10)||i.path),lower(?))>0")
                args.append(term)
        sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY " + ("rank," if long else "") + "m.mtime_ns DESC,i.id LIMIT ?"
        with self.read_strict() as conn:
            if conn is None:
                return {"items": []}
            try:
                allowed = []
                state = self.state.read_readonly()
                for source in state["catalog_sources"]:
                    if not source.get("api_url"):
                        try:
                            path = external_source(self.runtime, source["path"])
                            if _directory_binding(self.runtime, state, source) is not source:
                                continue  # 存量目录须先扫描补记授权，查询不写本机状态。
                        except (HubError, OSError):
                            continue
                        if source["source_type"] == "jupyter" and _checkpoint(path):
                            continue
                    allowed.append(source["id"])
            except HubError as exc:
                if exc.code != "INVALID_STATE":
                    raise
                return {"items": []}
            items = [dict(r) for r in conn.execute(sql, (compact(allowed), *args, limit))]
        for item in items:
            item["version"] = attachment_revision(item)
            item["metadata"] = json.loads(item.pop("metadata_json"))
        return {"items": items}

    def resolve_open_target(self, item_id, *, mode="file", expected_source_id=None, expected_version=None,
                            expected_path=None, on_stale=None):
        """打开授权路径上的最新文件。兼容旧客户端的 expected_version，固定版本只在引用时核对。"""
        if type(item_id) is not int or item_id <= 0 or item_id >= 2**63:
            invalid("需要有效的正整数资料 ID")
        if mode not in ("file", "folder"):
            invalid("mode 必须为 file 或 folder")
        if expected_path is not None and (not isinstance(expected_path, str) or not isinstance(expected_source_id, str)):
            invalid("按旧路径打开须同时提供来源 ID 和路径")
        with self.read_strict() as conn:
            if conn is None:
                raise HubError("NOT_FOUND", "尚未建立本地资料索引")
            row = conn.execute("SELECT id,source_id,path FROM catalog_item WHERE id=?", (item_id,)).fetchone()
            if row is None and expected_path is not None:
                # 重扫可能已分配新编号。只使用当前索引中的路径，不能直接打开请求提供的任意文件。
                row = conn.execute("SELECT id,source_id,path FROM catalog_item WHERE source_id=? AND path=?",
                                   (expected_source_id, expected_path)).fetchone()
            stamp = None
            if row and on_stale and conn.execute("SELECT 1 FROM sqlite_schema WHERE name='catalog_file'").fetchone():
                stamp = conn.execute("""SELECT mtime_ns,file_size,dev,ino FROM catalog_meta
                    JOIN catalog_file USING(source_id,path) WHERE source_id=? AND path=?""",
                    (row["source_id"], row["path"])).fetchone()
        if row is None:
            raise HubError("NOT_FOUND", "资料条目不存在")
        if (expected_source_id is not None and expected_source_id != row["source_id"]
                or expected_path is not None and expected_path != row["path"]):
            raise HubError("VERSION_CONFLICT", "资料来源或路径已变化，请刷新后重新选择")
        state = self.state.read_readonly()
        sources = {s["id"]: s for s in state["catalog_sources"]}
        source = sources.get(row["source_id"])
        if source is None:
            raise HubError("FORBIDDEN", "该资料所属来源已移出白名单")
        if source.get("api_url") or not source.get("path"):
            invalid("本机 API 条目没有可直接打开的本地文件")
        raw_path = row["path"]
        if raw_path.startswith(("http://", "https://")):
            invalid("本机 API 条目没有可直接打开的本地文件")
        target = external_source(self.runtime, raw_path)
        if target.name.casefold() == "zotero.sqlite":
            raise HubError("FORBIDDEN", "禁止打开活跃 zotero.sqlite")
        if _checkpoint(target):
            raise HubError("FORBIDDEN", "禁止打开检查点目录内的文件")
        try:
            if _directory_binding(self.runtime, state, source) is not source:
                raise HubError("VERSION_CONFLICT", "旧来源需先更新索引以核对目录身份")
            src_root = _source_path(self.runtime, source["source_type"], source["path"])
            info = plain_file(target)
            src_real = Path(_strip_prefix(os.path.realpath(src_root, strict=True)))
            target_real = Path(_strip_prefix(os.path.realpath(target, strict=True)))
            if target_real != src_real and not target_real.is_relative_to(src_real):
                raise HubError("FORBIDDEN", "目标文件不在授权白名单目录内")
            if on_stale and (not stamp or not info.st_ino or tuple(stamp) != _file_stamp(info)):
                on_stale(lambda: self._refresh_file(source, target, row["id"]))
            return target_real if mode == "file" else target_real.parent
        except FileNotFoundError as exc:
            raise HubError("NOT_FOUND", "文件已移动或删除，请先刷新索引") from exc
        except HubError:
            raise
        except (OSError, ValueError) as exc:
            raise HubError("FORBIDDEN", "仅允许打开白名单内未重定向的普通文件") from exc


    def _refresh_file(self, source, path, item_id):
        """后台只提取刚打开的本地文件。重扫或移除来源后不覆盖新索引。"""
        sid = source["id"]
        if self._require_source(sid) != source:
            return
        _directory_binding(self.runtime, self.state.read_readonly(), source)
        info = plain_file(path)
        items = _extract_file(source["source_type"], path, info)
        with self.write() as conn:
            if not conn.execute("SELECT 1 FROM catalog_item WHERE id=? AND source_id=? AND path=?",
                                (item_id, sid, str(path))).fetchone():
                return
            _directory_binding(self.runtime, self.state.read_readonly(), source)
            if _file_stamp(info) == _file_stamp(plain_file(path)):
                _replace_items(conn, source, path, _file_stamp(info), items)


def _extract_file(kind, path, info):
    with open_file(path) as stream:
        actual = verified_info(stream, info)
        if _file_stamp(info) != _file_stamp(actual):
            raise ValueError("扫描期间文件已变化")
        items = _extract(kind, path, stream, actual)
        if _file_stamp(info) != _file_stamp(plain_file(path)):
            raise ValueError("扫描期间文件已变化")
        return items


def _replace_items(conn, source, path, stamp, items):
    sid, kind, name = source["id"], source["source_type"], str(path)
    conn.execute("DELETE FROM catalog_meta WHERE source_id=? AND path=?", (sid, name))
    conn.execute("INSERT INTO catalog_meta VALUES(?,?,?,?)", (sid, name, *stamp[:2]))
    if isinstance(path, Path):
        conn.execute("INSERT INTO catalog_file VALUES(?,?,?,?)", (sid, name, *stamp[2:]))
    last, = conn.execute("""UPDATE catalog_sequence SET last_id=last_id+?
                            WHERE singleton=1 RETURNING last_id""", (len(items),)).fetchone()
    conn.executemany("""
        INSERT INTO catalog_item(id,source_id,source_type,path,title,summary,metadata_json)
        VALUES(?,?,?,?,?,?,?)""", ((i, sid, kind, name, *item)
                                  for i, item in enumerate(items, last-len(items)+1)))


_SKIP = {".git", ".venv", ".memhub", ".ipynb_checkpoints", "node_modules", "__pycache__"}
_OOXML = {".docx", ".pptx", ".xlsx"}
_OFFICE = _OOXML | {".pdf", ".doc", ".ppt", ".xls", ".csv", ".txt", ".md"}
_JSON_LIMIT = 16 * 1024**2
_SUMMARY_LIMIT = 2048
_CORE_LIMIT = 128 * 1024
_ARCHIVE_LIMIT = 50 * 1024**2
_ENTRY_LIMIT = 10000
_CENTRAL_LIMIT = 4 * 1024**2
_READ_ERRORS = (HubError, OSError, ValueError, RecursionError, sqlite3.Error, http.client.HTTPException,
                ET.ParseError, zipfile.BadZipFile, zlib.error, EOFError, LookupError, RuntimeError)


def _files(kind, base):
    def fail(error):
        # 枚举不完整时保留原索引，避免将权限错误视为删除。
        raise error

    for directory, dirs, files in os.walk(base, onerror=fail, followlinks=False):
        parent = plain_directory(directory)
        dirs[:] = [d for d in dirs if d.casefold() not in _SKIP
                   and (kind != "project_docs" or parent != base or d.lower() == "docs")
                   and _plain(parent / d, stat.S_ISDIR)]
        for name in files:
            path = parent / name
            lower, ext = name.casefold(), path.suffix.lower()
            if name.startswith("~$") or lower == "zotero.sqlite":
                continue
            if kind == "project_docs":
                include = lower.startswith("readme") if parent == base else ext in {".md", ".txt", ".rst"}
            elif kind == "office_folder":
                include = ext in _OFFICE
            elif kind == "jupyter":
                include = ext == ".ipynb" and not _checkpoint(path)
            else:
                include = _zotero_snapshot(path)
            if include and _plain(path, stat.S_ISREG):
                yield path


def _item(title, summary, metadata=None):
    values = title.strip()[:256], " ".join(summary.split())[:_SUMMARY_LIMIT], compact(metadata or {})
    # JSON 允许孤立代理码，必须在单文件的错误边界内拦截，不能让 SQLite 绑定中断整批。
    for text in values:
        text.encode("utf-8")
    return values


def _bounded_read(stream, limit):
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("超过单文件读取上限")
    return data


def _extract(kind, path, stream, info):
    if kind == "office_folder":
        metadata = {"folder": path.parent.name}
        if path.suffix.lower() in _OOXML:
            metadata.update(_core_metadata(stream, info.st_size))
        return [_item(metadata.get("title") or path.name, " ".join(metadata.values()), metadata)]
    if kind == "project_docs":
        text = stream.read(16384).decode("utf-8-sig", errors="replace")
        title = next((s.lstrip("# ").strip() for s in text.splitlines() if s.strip()), "")
        return [_item(title or path.name, text)]
    if kind == "zotero" and path.name.casefold() == "zotero.sqlite.bak":
        return _backup_items(path, info)
    if info.st_size > _JSON_LIMIT:
        raise ValueError("超过 JSON 文件大小上限")
    raw = _bounded_read(stream, _JSON_LIMIT)
    if kind == "jupyter":
        return [_notebook(path, _notebook_json(raw))]
    return _zotero_items(json.loads(raw))


# 整段字符串作为一个词法单元，忽略字符串内的括号及转义引号。只在解码前
# 跳过两个大容器，保留其空壳，其他 JSON 结构仍由标准库解析和校验。
_JSON_TOKEN = re.compile(r'(?P<key>"(?:[^"\\]++|\\.)*+")(?:\s*:\s*(?P<container>[\[{]))?|[][{}]')


def _notebook_json(raw):
    text = raw.decode("utf-8-sig")
    pieces, start, depth = [], 0, 0
    for token in _JSON_TOKEN.finditer(text):
        if token["container"]:
            if depth:
                depth += 1
            elif json.loads(token["key"]) in ("outputs", "attachments"):
                pieces.append(text[start:token.end()])
                depth = 1
        elif depth:
            char = text[token.start()]
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
                if depth == 0:
                    start = token.start()
    if depth:
        raise ValueError("Notebook 输出或附件未闭合")
    pieces.append(text[start:])
    return json.loads("".join(pieces))


_DATA_URI = re.compile(r"data:[^\s,]*;base64,[a-z0-9+/=_-]*", re.I)
# 允许最后一行较短。短且无填充的普通单词不作为上一块的尾行吞掉。
_FOLDED_BASE64 = re.compile(
    r"(?<![a-zA-Z0-9+/_-])(?:[a-zA-Z0-9+/_-]{60,}+[ \t]*+\r?\n[ \t]*+)+"
    r"(?:[a-zA-Z0-9+/_-]{12,}+={0,2}|[a-zA-Z0-9+/_-]{2,11}={1,2})")
_LONG_BASE64 = re.compile(r"[a-zA-Z0-9+/=_-]{128,}")
_SIGNATURE = re.compile(r"(?m)^[ \t]*((?:async +)?def|class)\s+(\w+)")


def _notebook(path, document):
    if not isinstance(document, dict) or not isinstance(document.get("cells"), list):
        raise ValueError("Notebook 缺少 cells")
    title, parts, remaining = None, [], _SUMMARY_LIMIT
    for cell in document["cells"]:
        if not isinstance(cell, dict):
            raise ValueError("Notebook 单元格式无效")
        kind = cell.get("cell_type")
        if kind not in ("markdown", "code"):
            continue
        # 只取 source，不遍历 outputs、attachments 或 metadata。
        text = cell.get("source", "")
        if isinstance(text, list) and all(isinstance(piece, str) for piece in text):
            text = "".join(text)
        if not isinstance(text, str):
            raise ValueError("Notebook source 格式无效")
        text = _LONG_BASE64.sub("", _DATA_URI.sub("", _FOLDED_BASE64.sub("", text)))
        if kind == "markdown":
            heading = re.search(r"(?m)^[ \t]*#{1,6}[ \t]+(.+)", text)
            if heading and not title:
                title = heading[1].strip()
        else:
            text = " ".join(f"{m[1]} {m[2]}" for m in _SIGNATURE.finditer(text))
        parts.append(text[:remaining])
        remaining -= len(parts[-1]) + 1
        if remaining <= 0:
            break
    return _item(title or path.stem, "\n".join(parts))


class _CoreTree(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("禁止 OOXML DTD 或外部实体")


def _core_metadata(stream, size):
    if size > _ARCHIVE_LIMIT:
        raise ValueError("OOXML 归档超过 50 MiB")
    # ZipFile 构造时即展开中央目录。先用同版本标准库的 ZIP/ZIP64 尾记录限制分配。
    end = zipfile._EndRecData(stream)
    if not end or end[zipfile._ECD_ENTRIES_TOTAL] > _ENTRY_LIMIT or end[zipfile._ECD_SIZE] > _CENTRAL_LIMIT:
        raise ValueError("OOXML 中央目录无效或超限")
    with zipfile.ZipFile(stream) as package:
        if len(package.infolist()) > _ENTRY_LIMIT:
            raise ValueError("OOXML 归档条目过多")
        try:
            info = package.getinfo("docProps/core.xml")
        except KeyError:
            return {}
        if (info.file_size > _CORE_LIMIT or info.compress_size > _CORE_LIMIT
                or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or info.file_size > 200 * max(1, info.compress_size)):
            raise ValueError("OOXML 元信息体积或压缩比异常")
        with package.open(info) as core:
            xml = _bounded_read(core, _CORE_LIMIT)
    root = ET.fromstring(xml, parser=ET.XMLParser(target=_CoreTree()))
    fields = {"title", "creator", "subject", "keywords", "description", "created", "modified", "lastModifiedBy"}
    return {tag: child.text.strip()[:256] for child in root
            if (tag := child.tag.split("}")[-1]) in fields and child.text}


def _zotero_items(document):
    if isinstance(document, dict):
        document = document.get("items", document)
        if isinstance(document, dict):
            document = document["data"] if isinstance(document.get("data"), list) else [document]
    if not isinstance(document, list):
        raise ValueError("Zotero 快照应为文献数组或 items 对象")
    items = []
    for row in document:
        if not isinstance(row, dict):
            raise ValueError("Zotero 文献条目格式无效")
        data = row.get("data", row)
        if not isinstance(data, dict) or data.get("itemType") in ("attachment", "note", "annotation"):
            continue
        title = data.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        meta = {k: data[k][:256] for k in ("date", "DOI", "publicationTitle", "container-title", "url")
                if isinstance(data.get(k), str)}
        key = row.get("key", data.get("key", data.get("id")))
        if isinstance(key, (str, int)):
            meta["key"] = str(key)[:256]
        authors = data.get("creators", data.get("author", []))
        if isinstance(authors, list):
            names = [" ".join(a[k] for k in ("name", "firstName", "lastName", "literal", "family", "given")
                              if isinstance(a.get(k), str)) for a in authors[:32] if isinstance(a, dict)]
            if names:
                meta["authors"] = ", ".join(names)[:512]
        abstract = data.get("abstractNote", data.get("abstract", ""))
        items.append(_item(title, " ".join(meta.values()) + " " +
                           (abstract if isinstance(abstract, str) else ""), meta))
    return items


def _backup_items(path, expected):
    if path.name.casefold() != "zotero.sqlite.bak":
        invalid("只允许 Zotero 备份库")
    if not os.path.samestat(plain_file(path), expected):
        invalid("Zotero 备份库在打开前被替换")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, autocommit=True)) as conn:
        if not os.path.samestat(plain_file(path), expected):
            invalid("Zotero 备份库在打开期间被替换")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA temp_store=MEMORY")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        sql = """SELECT d.itemID, f.fieldName, v.value FROM itemData d
                 JOIN fields f USING(fieldID) JOIN itemDataValues v USING(valueID)
                 WHERE f.fieldName IN ('title','abstractNote','date','DOI','publicationTitle','url')"""
        if "deletedItems" in tables:
            sql += " AND d.itemID NOT IN (SELECT itemID FROM deletedItems)"
        records = {}
        for item_id, field, value in conn.execute(sql):
            if isinstance(value, str):
                records.setdefault(item_id, {"id": item_id})[field] = value[:_SUMMARY_LIMIT]
        return _zotero_items(list(records.values()))


def _api_items(url, opener, *, isolated):
    if not valid_zotero_url(url):
        invalid("仅允许本机 Zotero HTTP API")
    if opener is not None:
        with opener(url, timeout=3) as response:
            payload = _bounded_read(response, _JSON_LIMIT)
    else:
        if isolated or test_host() is not None:
            raise HubError("FORBIDDEN", "隔离模式须提供模拟 Zotero 接口")
        # 直接连接 IPv4 回环，绕过系统代理、DNS 和重定向，不转发任何凭据。
        parsed = urlsplit(url)
        target = parsed.path + ("?" + parsed.query if parsed.query else "")
        with closing(http.client.HTTPConnection("127.0.0.1", parsed.port, timeout=3)) as connection:
            connection.request("GET", target, headers={"Accept": "application/json"})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ValueError(f"Zotero API 返回 HTTP {response.status}")
                payload = _bounded_read(response, _JSON_LIMIT)
    return _zotero_items(json.loads(payload))
