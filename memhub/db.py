"""WAL 写者的整个连接生命周期必须位于同一互斥区内。"""
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
import logging
import msvcrt
import sqlite3
import stat
import threading
import time
import uuid
import weakref

from .config import LOCK_TIMEOUT, WAL_LIMIT, checked_path, data_path, runtime
from .models import HubError, fault

SCHEMA_VERSION = 6

_guard = threading.Lock()
_locks = weakref.WeakValueDictionary()


def check_database(path):
    # 服务可能长期驻留，启动时检查过的目录或边车仍可能被替换。
    checked_path(path)
    for suffix in ("-wal", "-shm", "-journal"):
        sibling = path.with_name(path.name + suffix)
        try:
            info = sibling.lstat()
        except FileNotFoundError:
            continue
        # 连接关闭时 SQLite 会删除边车。父目录已随主文件校验，不能再对
        # 正在消失的文件做第二次 realpath 并把路径解析失败误判成重定向。
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise HubError("INVALID_ARGUMENT", "SQLite 边车必须是普通文件")


@contextmanager
def file_lock(path, timeout=LOCK_TIMEOUT, *, offset=0):
    path = Path(path)
    deadline = time.monotonic() + timeout
    with _guard:
        mutex = _locks.setdefault((path, offset), threading.Lock())
    error = HubError("LOCK_TIMEOUT", f"等待 {path.name} 超时，可重试")
    if not mutex.acquire(timeout=timeout):
        raise error
    try:
        with checked_path(path).open("a+b", buffering=0) as handle:
            handle.seek(offset)
            delay = 0.001
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise error from exc
                    time.sleep(min(delay, remaining))
                    delay = min(0.025, delay * 1.5)
            try:
                yield
            finally:
                handle.seek(offset)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        mutex.release()


def _immutable_connection(database, **options):
    # 保持只读连接入口的 mode=ro URI 约定，仅在打开空闲主文件时追加 immutable。
    return sqlite3.Connection(database + "&immutable=1", **options)


def _setup(conn, readonly=False):
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=3000")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA recursive_triggers=ON")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    if readonly:
        conn.execute("PRAGMA query_only=ON")
    else:
        if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise HubError("DB_MODE", "无法启用 WAL")
        conn.execute("PRAGMA synchronous=FULL")
        # WAL 复用时缩回阈值以下，避免已回写的空闲尾部让后续每笔都触发检查点。
        conn.execute(f"PRAGMA journal_size_limit={WAL_LIMIT // 2}")


@contextmanager
def _busy_errors():
    try:
        yield
    except sqlite3.OperationalError as exc:
        if (getattr(exc, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise HubError("DB_BUSY", "数据库忙，可重试") from exc
        raise


def _upgrade_v3(conn):
    conn.execute("ALTER TABLE md_outbox ADD COLUMN failures INTEGER NOT NULL DEFAULT 0 CHECK(failures>=0)")
    conn.execute("ALTER TABLE md_intent ADD COLUMN conflict_id INTEGER REFERENCES md_conflict(id)")
    conn.execute("""ALTER TABLE md_intent ADD COLUMN resolution TEXT
                    CHECK((conflict_id IS NULL) = (resolution IS NULL) AND resolution IN ('db','file'))""")
    # 旧库不能直接改 CHECK。保留外键和已有数据，用等价触发器约束后续写入。
    spaces = ",".join(str(i) for i in range(0x3001) if chr(i).isspace())
    for event in ("INSERT", "UPDATE"):
        conn.execute(f"""CREATE TRIGGER memory_space_{event} BEFORE {event} ON memory
            WHEN length(trim(NEW.scope,char({spaces})))=0 OR length(trim(NEW.slot,char({spaces})))=0
            BEGIN SELECT RAISE(ABORT,'blank scope or slot'); END""")


@contextmanager
def _transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _foreign_keys(conn, enabled):
    conn.execute("PRAGMA foreign_keys = ON" if enabled else "PRAGMA foreign_keys = OFF")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != int(enabled):
        raise HubError("DB_MODE", "迁移连接无法切换外键检查")


def _check_fk(conn):
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise HubError("MIGRATION_FAILED", "迁移外键检查失败")


def _upgrade_v4(conn, sql):
    # 与新库共用两张表的完整定义。仅替换建表名，外键始终引用最终名称。
    tables, objects = sql.split("-- v4 shared objects")
    for name in ("memory", "version"):
        tables = tables.replace(f"CREATE TABLE IF NOT EXISTS {name}(", f"CREATE TABLE {name}_v4(")
    conn.execute("DROP VIEW current_version")
    conn.executescript(tables)
    conn.execute("CREATE TEMP TABLE _vuid_map(vid INTEGER PRIMARY KEY, vuid TEXT NOT NULL)")
    conn.executemany("INSERT INTO _vuid_map VALUES(?,?)", (
        (vid, str(uuid.uuid4())) for vid, in conn.execute("SELECT vid FROM version")))
    conn.execute("""
        INSERT INTO memory_v4(mid,scope,kind,slot,created_at,meta_updated_at,meta_device)
        SELECT mid,scope,kind,slot,created_at,created_at,'legacy' FROM memory
    """)
    conn.execute("""
        INSERT INTO version_v4(vid,mid,rev,supersedes,title,body,tags_json,importance,
                               actor,reason,created_at,expires_at,vuid,parent_vuid,origin_device)
        SELECT v.vid,v.mid,v.rev,v.supersedes,v.title,v.body,v.tags_json,v.importance,
               v.actor,v.reason,v.created_at,v.expires_at,u.vuid,p.vuid,'legacy'
        FROM version v JOIN _vuid_map u ON u.vid=v.vid
        LEFT JOIN _vuid_map p ON p.vid=v.supersedes ORDER BY v.vid ASC
    """)
    conn.execute("DROP TABLE version")
    conn.execute("DROP TABLE memory")
    conn.execute("ALTER TABLE memory_v4 RENAME TO memory")
    conn.execute("ALTER TABLE version_v4 RENAME TO version")
    conn.execute("DROP TABLE _vuid_map")
    conn.executescript(objects)
    fault("v4_rebuilt")
    _finish_upgrade(conn)


def restore_local_tables(conn):
    """仅在已验证的云盘临时库上恢复本机结构。"""
    sql = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    conn.executescript(sql.split("-- v5 local")[1].split("-- end v5 local")[0])


def upgrade_v4(conn):
    # 与新库共用列定义，ALTER 不重建不可变版本链，不改旧的元数据修订。
    sql = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    for table, names in (("memory", ("constraint_level", "state")), ("version", ("review_after", "evidence_json"))):
        for name in names:
            definition = next(s.strip().rstrip(",") for s in sql.splitlines() if s.startswith(f"    {name} "))
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
    seq = conn.execute("SELECT int_val FROM hub_meta WHERE key='change_seq'").fetchone()
    if not seq or type(seq[0]) is not int or seq[0] < 0:
        raise HubError("MIGRATION_FAILED", "旧库缺少有效变更水位")
    conn.execute("UPDATE memory SET constraint_level='core' WHERE pinned=1")
    conn.execute("UPDATE hub_meta SET int_val=? WHERE key='change_seq'", (seq[0],))
    conn.executescript(sql.split("-- v5 indexes")[1].split("-- end v5 local")[0])
    _finish_upgrade(conn)
    conn.execute("PRAGMA user_version=5")


def upgrade_v5(conn):
    """调用者独占写事务。没有逐版记录的旧内容保持未知。"""
    if not conn.in_transaction or conn.execute("PRAGMA user_version").fetchone()[0] != 5:
        raise HubError("MIGRATION_FAILED", "需要 v5 主库的独占写事务")
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE lower(name)='memory_change'").fetchone():
        raise HubError("MIGRATION_FAILED", "发现未登记的变更表，请先核对来源")
    for table, fields in (("memory", {"state", "constraint_level"}), ("version", {"review_after", "evidence_json"})):
        if not fields <= {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            raise HubError("MIGRATION_FAILED", "v5 主库结构不完整")
    sql = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    conn.executescript(sql.split("-- v6 changes")[1])
    fault("v6_changes_created")
    _verify_upgrade(conn)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def _require_current(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise HubError("SCHEMA_MISMATCH", "数据库架构已升级，请重启本客户端的忆桥 MCP 进程")
    if (version != SCHEMA_VERSION or conn.execute("""SELECT count(*) FROM sqlite_schema
            WHERE type='table' AND name IN ('memory','version','memory_change','request_log')""").fetchone()[0] != 4
            or not conn.execute("SELECT 1 FROM pragma_table_info('memory_change') WHERE name='change_id' AND pk=1"
                                ).fetchone()):
        raise HubError("SCHEMA_MISMATCH", "数据库架构不匹配，请预检升级并重启本客户端的忆桥 MCP 进程")


def _finish_upgrade(conn):
    from .search import rebuild_dedup

    rebuild_dedup(conn)
    fault("v5_indexed")
    if conn.execute("SELECT count(*) FROM memory").fetchone()[0] != conn.execute(
            "SELECT count(*) FROM dedup_index").fetchone()[0]:
        raise HubError("MIGRATION_FAILED", "当前版本与记忆数量不一致")
    _verify_upgrade(conn)


def _verify_upgrade(conn):
    _check_fk(conn)
    if [r[0] for r in conn.execute("PRAGMA integrity_check")] != ["ok"]:
        raise HubError("MIGRATION_FAILED", "迁移完整性检查失败")
    if invalid_parents(conn):
        raise HubError("MIGRATION_FAILED", "迁移版本链检查失败")


def invalid_parents(conn):
    return conn.execute("""
        SELECT count(*) FROM version v LEFT JOIN version p ON p.vid=v.supersedes
        WHERE (v.rev=1 AND (v.supersedes IS NOT NULL OR v.parent_vuid IS NOT NULL))
           OR (v.rev>1 AND (p.mid IS NOT v.mid OR p.rev+1<>v.rev OR p.vuid IS NOT v.parent_vuid))
    """).fetchone()[0]


class Database:
    def __init__(self, root):
        self.runtime = runtime(root)
        self.directory = data_path(self.runtime.user_root, "data")
        self.path = self.directory / "hub.sqlite3"
        check_database(self.path)
        self.lock = data_path(self.directory, "write.lock")
        for name in ("sync.lock", "request.lock"):
            data_path(self.directory, name)

    @contextmanager
    def _writer(self):
        # 调用者持有 write.lock，覆盖连接创建、检查点和关闭。
        check_database(self.path)
        with closing(sqlite3.connect(self.path, autocommit=True)) as conn:
            _setup(conn)
            yield conn
            # 提交已生效。检查点失败由后续写者重试，不能让调用者重建版本。
            try:
                wal = self.path.with_name(self.path.name + "-wal")
                if wal.exists() and wal.stat().st_size >= WAL_LIMIT:
                    fault("checkpoint_start")
                    conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
                    fault("checkpoint_end")
            except (OSError, sqlite3.Error):
                logging.exception("WAL 检查点推迟至下次写入")

    def initialize(self, *, backup_v4=False, backup_v5=False, staged=False):
        checked_path(self.directory).mkdir(parents=True, exist_ok=True)
        with file_lock(self.lock), _busy_errors():
            with self._writer() as src:
                version = src.execute("PRAGMA user_version").fetchone()[0]
                if (backup_v4 and version != 4) or (backup_v5 and version != 5):
                    raise HubError("MIGRATION_FAILED", "主库版本已变化，请重新预检")
                if version == SCHEMA_VERSION:
                    _require_current(src)
                    return
                if version not in (0, 1, 2, 3, 4, 5):
                    raise HubError("SCHEMA_VERSION", f"不支持的数据库版本 {version}")
                if version in (4, 5):
                    # 独占升级必须先留恢复点。只有迁出入口已核验的独立暂存副本例外。
                    if not (backup_v4 or backup_v5 or staged):
                        raise HubError("RECOVERY_REQUIRED", "旧主库缺少匹配的安装标记，请核对数据根及成对恢复点")
                    if backup_v4 or backup_v5:
                        self._backup(src, version)
                    with _transaction(src):
                        if version == 4:
                            upgrade_v4(src)
                        upgrade_v5(src)
                    return
                sql = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
                if version == 0:
                    if src.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                        raise HubError("SCHEMA_VERSION", "已有数据库缺失版本，不能重新初始化")
                    with _transaction(src):
                        src.executescript(sql)
                        src.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    return
                if version in (1, 2):
                    with _transaction(src):
                        if version == 1:
                            src.execute("ALTER TABLE md_state ADD COLUMN header_vid INTEGER REFERENCES version(vid)")
                        _upgrade_v3(src)
                        src.execute("PRAGMA user_version=3")
                backup = data_path(self.directory, "hub.sqlite3.v3.bak")
                if backup.exists() and backup.samefile(self.path):
                    raise HubError("MIGRATION_FAILED", "备份路径指向原库")
                with closing(sqlite3.connect(backup, autocommit=True)) as bak_conn:
                    bak_conn.execute("PRAGMA wal_autocheckpoint=0")
                    src.backup(bak_conn)

            with self._writer() as conn:
                _foreign_keys(conn, False)
                try:
                    with _transaction(conn):
                        _upgrade_v4(conn, sql)
                        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                finally:
                    _foreign_keys(conn, True)
                _check_fk(conn)

    def _backup(self, src, version):
        # 与原库共用写锁。每次尝试保留独立恢复点，绝不覆盖上次备份。
        backup = data_path(self.directory, f"hub.sqlite3.v{version}.{uuid.uuid4().hex}.bak")
        temp = backup.with_suffix(".tmp")
        with temp.open("xb"):
            pass
        try:
            with closing(sqlite3.connect(temp, autocommit=True)) as dest:
                dest.execute("PRAGMA wal_autocheckpoint=0")
                src.backup(dest)
                if (dest.execute("PRAGMA user_version").fetchone()[0] != version
                        or dest.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                        or dest.execute("PRAGMA foreign_key_check").fetchone()):
                    raise HubError("MIGRATION_FAILED", f"v{version} 恢复点完整性检查失败")
            temp.rename(backup)
        finally:
            temp.unlink(missing_ok=True)

    @contextmanager
    def read(self):
        with self._reader() as conn:
            _require_current(conn)
            yield conn

    @contextmanager
    def _reader(self):
        check_database(self.path)
        uri = self.path.as_uri() + "?mode=ro"
        with _busy_errors(), closing(sqlite3.connect(uri, uri=True, autocommit=True)) as conn:
            _setup(conn, readonly=True)
            conn.execute("BEGIN")
            yield conn

    def read_strict(self):
        # 活跃 WAL 沿用正常读入口及其版本守卫。直读空闲文件时单独核验。
        return self.strict_snapshot(self.path, self.read, idle_check=_require_current)

    def inspect_schema(self):
        """仅供启动预检判别待升级库，业务查询必须走 read 或 read_strict。"""
        return self.strict_snapshot(self.path, self._reader)

    @staticmethod
    @contextmanager
    def strict_snapshot(path, reader, *, idle_check=None):
        """只处理空闲文件与活跃 WAL 的读快照。主库、圆桌等各自核验版本和结构。"""
        # mode=ro 仍可能新建 WAL 边车。仅空闲时直读主文件，复核期间是否有写入。
        check_database(path)
        wal = path.with_name(path.name + "-wal")

        def has_frames():
            try:
                return wal.stat().st_size > 0
            except FileNotFoundError:
                return False

        if has_frames():
            # Windows 上用只读句柄固定两个边车，直到 SQLite 首次读页并取得读快照。
            with ExitStack() as pins:
                try:
                    pins.enter_context(wal.open("rb"))
                    pins.enter_context(path.with_name(path.name + "-shm").open("rb"))
                except FileNotFoundError:
                    if has_frames():
                        raise HubError("DB_BUSY", "WAL 尚未就绪，请稍后重试") from None
                    # 最后一个连接刚完成回写并清理了边车，重新取得主文件基线。
                else:
                    with reader() as conn:
                        conn.execute("PRAGMA schema_version").fetchone()
                        pins.close()
                        yield conn
                    return
        before = path.stat()
        uri = path.as_uri() + "?mode=ro"
        with _busy_errors(), closing(sqlite3.connect(uri, uri=True, autocommit=True,
                                                    factory=_immutable_connection)) as conn:
            _setup(conn, readonly=True)
            conn.execute("BEGIN")
            if idle_check is not None:
                idle_check(conn)
            yield conn
        after = path.stat()
        if has_frames() or (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
            raise HubError("DB_BUSY", "查询期间数据库发生变化，请重试")

    @contextmanager
    def write(self, timeout=LOCK_TIMEOUT):
        with file_lock(self.lock, timeout), _busy_errors(), self._writer() as conn, _transaction(conn):
            _require_current(conn)
            yield conn
