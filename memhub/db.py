"""WAL 写者的整个连接生命周期必须位于同一互斥区内。"""
from contextlib import closing, contextmanager
from pathlib import Path
import logging
import msvcrt
import sqlite3
import threading
import time
import weakref

from .config import LOCK_TIMEOUT, WAL_LIMIT, project_path
from .models import HubError, fault

SCHEMA_VERSION = 3

_guard = threading.Lock()
_locks = weakref.WeakValueDictionary()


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
        with path.open("a+b", buffering=0) as handle:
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


class Database:
    def __init__(self, root):
        self.directory = project_path(Path(root) / "data")
        self.path = project_path(self.directory / "hub.sqlite3")
        self.lock = project_path(self.directory / "write.lock")
        for name in ("hub.sqlite3-wal", "hub.sqlite3-shm", "hub.sqlite3-journal",
                     "sync.lock", "request.lock"):
            project_path(self.directory / name)

    def initialize(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with self.write() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                return
            if not version:
                sql = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
                conn.executescript(sql)
            elif version in (1, 2):
                if version == 1:
                    conn.execute("ALTER TABLE md_state ADD COLUMN header_vid INTEGER REFERENCES version(vid)")
                _upgrade_v3(conn)
            else:
                raise HubError("SCHEMA_VERSION", f"不支持的数据库版本 {version}")
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @contextmanager
    def read(self):
        uri = self.path.as_uri() + "?mode=ro"
        with _busy_errors(), closing(sqlite3.connect(uri, uri=True, autocommit=True)) as conn:
            _setup(conn, readonly=True)
            conn.execute("BEGIN")
            yield conn

    @contextmanager
    def write(self, timeout=LOCK_TIMEOUT):
        with file_lock(self.lock, timeout), _busy_errors(), closing(
                sqlite3.connect(self.path, autocommit=True)) as conn:
            _setup(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            # 提交已生效。检查点失败由后续写者重试，不能让调用者重建版本。
            try:
                wal = self.path.with_name(self.path.name + "-wal")
                if wal.exists() and wal.stat().st_size >= WAL_LIMIT:
                    fault("checkpoint_start")
                    conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
                    fault("checkpoint_end")
            except (OSError, sqlite3.Error):
                logging.exception("WAL 检查点推迟至下次写入")
