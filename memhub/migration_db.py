"""停写窗口内的三库检查与迁出。源只读，升级只作用于尚未启用的暂存区。"""
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
import sqlite3

from .catalog import CATALOG_SCHEMA_VERSION, Catalog
from .config import Runtime, checked_path, data_path, overlaps
from .db import SCHEMA_VERSION, Database, _setup, check_database, file_lock, invalid_parents
from .models import HubError
from .service import Service


_MAIN = "hub.sqlite3"
_ROUND = "roundtable.sqlite3"
_CATALOG = "catalog.sqlite3"
_LOCKS = {_MAIN: "write.lock", _ROUND: "roundtable.lock", _CATALOG: "catalog.lock"}


def _require(condition, reason):
    if not condition:
        raise HubError("MIGRATION_FAILED", reason)


def _columns(conn, table):
    return {r[1] for r in conn.execute("SELECT * FROM pragma_table_xinfo(?)", (table,))}


def _structure(conn, tables, *, indexes=(), triggers=(), views=(), rebuilt=()):
    objects = set(map(tuple, conn.execute("SELECT type,name FROM sqlite_schema")))
    kinds = dict(conn.execute("SELECT name,type FROM pragma_table_list WHERE schema='main'"))
    for table, columns in tables.items():
        kind = "virtual" if table in ("catalog_fts", "fts_tri", "fts_terms") else "table"
        fields = set(columns.split())
        actual = _columns(conn, table)
        _require(kinds.get(table) == kind and fields <= actual,
                 f"缺少必要数据表或字段 {table}")
        if table in rebuilt:
            _require(actual == fields, f"{table} 含重建时会丢失的字段，请核对旧版本")
    for kind, names in (("index", indexes), ("trigger", triggers), ("view", views)):
        for name in names:
            _require((kind, name) in objects, f"缺少必要数据库对象 {name}")


def _count(conn, table, where="1"):
    return conn.execute(f"SELECT count(*) FROM {table} WHERE {where}").fetchone()[0]


def _main(conn, version):
    _require(1 <= version <= SCHEMA_VERSION, "主库版本不受支持")
    tables = dict(memory="mid scope kind slot created_at",
                  version="vid mid rev supersedes title body tags_json importance actor reason created_at expires_at",
                  request_log="request_id payload_hash result_json created_at",
                  fts_terms="terms singles identifiers", fts_tri="raw",
                  md_state="mid base_vid file_hash", md_outbox="mid vid", md_intent="mid vid old_hash new_hash nonce",
                  md_conflict="id mid base_vid db_vid file_hash file_text reason created_at resolved_at resolution")
    if version >= 2:
        tables["md_state"] += " header_vid"
    if version >= 3:
        tables["md_outbox"] += " failures"
        tables["md_intent"] += " conflict_id resolution"
    indexes = ["md_open"]
    triggers = ["version_parent", "version_immutable_update", "version_immutable_delete"]
    if version >= 4:
        tables["memory"] += " archived_at visibility pinned meta_updated_at meta_device"
        tables["version"] += " vuid parent_vuid origin_device"
        tables.update(hub_meta="key int_val text_val", scope_meta="scope display_name aliases_json updated_at updated_device",
                      sync_conflict="id fingerprint entity_type entity_key local_json remote_json created_at resolved_at resolution")
        indexes += ["memory_active_slot", "sync_conflict_open_fp"]
        triggers += [f"change_seq_{table}_{op}" for table in ("memory", "version", "scope_meta", "sync_conflict")
                     for op in ("insert", "update", "delete")]
    if version >= 5:
        tables["memory"] += " constraint_level state"
        tables["version"] += " review_after evidence_json"
        tables.update(memory_usage="mid last_recalled_at recall_count",
                      dedup_index="mid scope kind title_fp body_fp norm_ver")
        indexes += ["dedup_title", "scope_aliases", "memory_scope"]
        triggers.append("dedup_move")
        _require([r[2] for r in conn.execute("PRAGMA index_info(dedup_title)")] ==
                 ["scope", "kind", "title_fp"], "查重索引结构错误")
    if version >= 6:
        tables["memory_change"] = "change_id"  # 其余字段、索引及行引用共用快照校验。
        indexes.append("memory_change_mid_time")
    else:
        _require(not _columns(conn, "memory_change"), "旧主库版本与已有变更历史不符")
    _structure(conn, tables, indexes=indexes, triggers=triggers, views=["current_version"],
               rebuilt=("memory", "version") if version < 4 else ())
    counts = {name: _count(conn, name) for name in ("memory", "version", "request_log", "md_intent", "md_outbox")}
    if version >= 6:
        from .changes import validate_changes
        try:
            validate_changes(conn)
        except HubError as exc:
            raise HubError("MIGRATION_FAILED", "主库变更历史校验失败") from exc
        counts["memory_change"] = _count(conn, "memory_change")
    counts["md_conflict"] = _count(conn, "md_conflict", "resolved_at IS NULL")
    _require(_count(conn, "current_version") == counts["memory"], "主库当前版本数不一致")
    if _columns(conn, "hub_meta"):
        _require(not _count(conn, "hub_meta", "key IN ('pending_push','pending_pull')"),
                 "存在未完成的云盘推拉，请先在原安装核对和恢复")
    if version >= 4:
        slot = conn.execute("""SELECT "unique",partial FROM pragma_index_list('memory')
            WHERE name='memory_active_slot'""").fetchone()
        keys = [row[2] for row in conn.execute("PRAGMA index_info(memory_active_slot)")]
        sql = conn.execute("SELECT sql FROM sqlite_schema WHERE type='index' AND name='memory_active_slot'").fetchone()
        predicate = " ".join(sql[0].lower().partition("where")[2].split())
        _require(slot and tuple(slot) == (1, 1) and keys == ["scope", "kind", "slot"]
                 and predicate == "archived_at is null", "主库槽位约束不完整")
        _require(not invalid_parents(conn), "主库版本链不完整")
        _require(_count(conn, "hub_meta", "key='change_seq' AND int_val>=0") == 1, "主库缺少有效变更水位")
        counts["sync_conflict"] = _count(conn, "sync_conflict", "resolved_at IS NULL")
    return counts


def _roundtable(conn, version):
    from .roundtable.store import ROUNDTABLE_SCHEMA_VERSION, check_roundtable_tables

    _require(1 <= version <= ROUNDTABLE_SCHEMA_VERSION, "圆桌库版本不受支持")
    try:
        check_roundtable_tables(conn, version)
    except HubError as exc:
        raise HubError("MIGRATION_FAILED", exc.message) from exc
    tables = dict(rt_seat="seat_id adapter_type display_name enabled config_json avatar_key accent_color "
                          "is_default_selected sort_order updated_at",
                  rt_idempotency="request_id op args_hash response_json created_at")
    if version >= 3:
        tables["rt_prefs"] = "key value_json updated_at"
    _structure(conn, tables, indexes=["rt_history", "rt_pending"])
    return dict(meetings=_count(conn, "rt_meeting"), archived=_count(conn, "rt_meeting", "status='archived'"),
                tasks=_count(conn, "rt_task"), messages=_count(conn, "rt_message"),
                unfinished_tasks=_count(conn, "rt_task", "status NOT IN ('completed','skipped','cancelled')"),
                unfinished_plans=_count(conn, "rt_meeting",
                                        "finalize_plan_json IS NOT NULL AND status IN ('active','paused')"),
                rt_idempotency=_count(conn, "rt_idempotency"))


def _catalog(conn, version):
    _require(version == CATALOG_SCHEMA_VERSION, "资料目录库版本不受支持")
    tables = dict(catalog_meta="source_id path mtime_ns file_size",
                  catalog_item="id source_id source_type path title summary metadata_json",
                  catalog_fts="title summary path",
                  inbox_move_log="batch_id seq src_path dst_path file_size sha256 status error created_at "
                                 "undone_at restored_path")
    # 早期 v1 同时缺少批次表和文件身份列，仅这个组合有受支持的升级路径。
    batches = bool(_columns(conn, "inbox_batch"))
    _require(batches == ("intent_id" in _columns(conn, "inbox_move_log")), "资料目录批次结构不完整")
    if batches:
        tables["inbox_batch"] = "batch_id status created_at finished_at"
    _structure(conn, tables, indexes=["catalog_by_source", "inbox_recent"],
               triggers=["catalog_insert", "catalog_delete"])
    return dict(catalog_item=_count(conn, "catalog_item"), moves=_count(conn, "inbox_move_log"),
                pending=_count(conn, "inbox_move_log", "status='pending'"),
                undoing=_count(conn, "inbox_move_log", "status='undoing'"),
                undone=_count(conn, "inbox_move_log", "status='undone'"),
                batches=_count(conn, "inbox_batch") if batches else 0,
                running_batches=_count(conn, "inbox_batch", "status='running'") if batches else 0)


def _fingerprint(conn, version):
    # backup 会改变页头计数。只比较结构与逻辑记录，包含 FTS 影子表、序号和有业务意义的 rowid。
    digest = sha256(str(version).encode("ascii"))

    def feed(row):
        # sqlite3 默认返回的五种标量有不同的转义表示，包含 BLOB 和内嵌零字节。
        digest.update(repr(tuple(row)).encode("utf-8") + b"\n")

    for row in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"):
        feed(row)
    tables = conn.execute("""SELECT name,wr FROM pragma_table_list WHERE schema='main'
        AND name!='sqlite_schema' AND type IN ('table','shadow') ORDER BY name""")
    for name, without_rowid in tables:
        digest.update(b"\x00")
        feed(("table", name))
        quoted = '"' + name.replace('"', '""') + '"'
        if without_rowid:
            order = ",".join(str(r[0] + 1) for r in conn.execute(
                "SELECT cid FROM pragma_table_info(?) WHERE pk>0 ORDER BY pk", (name,)))
            rows = conn.execute(f"SELECT * FROM {quoted} ORDER BY {order}")
        else:
            rows = conn.execute(f"SELECT rowid,* FROM {quoted} ORDER BY rowid")
        for row in rows:
            feed(row)
    return digest.hexdigest()


def _idle(path):
    check_database(path)
    for suffix in ("-wal", "-journal"):
        side = path.with_name(path.name + suffix)
        if side.exists() and side.stat().st_size:
            raise HubError("DB_BUSY", f"{path.name} 仍有 WAL 或事务日志，请先在原安装完成恢复并停写")
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


@contextmanager
def _reader(path):
    # immutable 会忽略 WAL，只有在确认主文件稳定且不需要恢复时才能使用。
    before = _idle(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, autocommit=True)) as conn:
        _setup(conn, readonly=True)
        conn.execute("BEGIN")
        yield conn
    if _idle(path) != before:
        raise HubError("MIGRATION_CHANGED", "检查期间源数据库发生变化")


def inspect_databases(root: Path, *, allow_missing_main=False) -> dict:
    """检查旧程序根或停写用户根，不分配设备、创建边车、升级或启动可选组件。"""
    report = {}
    for name, inspect in ((_MAIN, _main), (_ROUND, _roundtable), (_CATALOG, _catalog)):
        try:
            path = data_path(root, "data", name)
            if not path.exists():
                _require(name != _MAIN or allow_missing_main, "迁移来源缺少主库")
                _require(not any(data_path(path.parent, name + s).exists() for s in ("-wal", "-shm", "-journal")),
                         f"{name} 缺失但仍有边车，需核对原库")
                continue
            with _reader(path) as conn:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                _require(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                         and not conn.execute("PRAGMA foreign_key_check").fetchone(), f"{name} 完整性检查失败")
                counts = inspect(conn, version)
                report[name] = dict(version=version, counts=counts, sha256=_fingerprint(conn, version))
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise HubError("MIGRATION_FAILED", f"{name} 无法安全读取或结构损坏") from exc
    return report


def _backup(source, target, lock):
    with _reader(source) as src, file_lock(lock):
        check_database(target)
        with target.open("xb"), closing(sqlite3.connect(target, autocommit=True)) as dest:
            # backup 自带整库写事务，不能再在目标连接上嵌套 BEGIN。
            size = src.execute("PRAGMA page_size").fetchone()[0]
            dest.execute(f"PRAGMA page_size={size}")
            _setup(dest)
            src.backup(dest)
            dest.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()


def _upgrade_changes(table, old, new, version):
    # 旧字段默认必须逐值保留。仅放行 store._upgrade 的席位转换、在途提示刷新和状态修订。
    if table == "rt_meeting" and new["state_version"] > old["state_version"]:
        return {"state_version", "updated_at"}
    if table == "rt_task":
        if old["status"] == "waiting_external":
            if old["kind"] == "web_relay":
                return {"prompt_text", "prompt_rev", "stale", "updated_at"}
            if old["kind"] == "mcp_turn" or version == 1 and old["kind"] == "claude_review":
                return {"prompt_text"}
        if old["status"] == "pending" and old["kind"] in ("auto_turn", "claude_review"):
            return {"prompt_text"}
    if table == "rt_seat" and old["config_json"] == "{}":
        if (old["seat_id"] == "web_chatgpt" and old["adapter_type"] == "web_relay"
                and new["adapter_type"] == "mcp_agent"):
            return {"adapter_type", "updated_at"}
        if (version < 4 and old["seat_id"] in ("antigravity", "claude")
                and old["adapter_type"] == "mcp_agent" and new["adapter_type"] == "agy_cli"):
            return {"adapter_type", "config_json", "updated_at"}
    return set()


def _verify_retained(source, target, name, version):
    tables = {
        _MAIN: ("memory", "version", "request_log", "md_state", "md_conflict", "md_intent", "md_outbox"),
        _ROUND: ("rt_meeting", "rt_task", "rt_message", "rt_seat", "rt_prefs", "rt_idempotency", "sqlite_sequence"),
        _CATALOG: ("catalog_meta", "catalog_item", "inbox_move_log"),
    }
    if name == _MAIN and version >= 4:
        tables[_MAIN] += ("hub_meta", "scope_meta", "sync_conflict")
    with _reader(data_path(source, "data", name)) as before, _reader(data_path(target, "data", name)) as after:
        for table in tables[name]:
            if table == "rt_prefs" and version < 3:
                continue
            # 重建可压实行号，唯有 rt_task 显式保留 rowid 作为派发顺序。新补的任务只能追加。
            fields = "rowid,*" if table == "rt_task" else "*"
            order = {"memory": "mid", "rt_meeting": "meeting_id", "sqlite_sequence": "name"}.get(table, "rowid")
            sql = f"SELECT {fields} FROM {table} ORDER BY {order}"
            current = after.execute(sql)
            for old in before.execute(sql):
                new = current.fetchone()
                _require(new is not None, f"{table} 升级后记录丢失")
                if name == _MAIN and version == 4 and table == "memory":
                    _require(new["constraint_level"] == ("core" if old["pinned"] else "none")
                             and new["state"] == "active", "v4 置顶或确定态转换错误")
                if name == _MAIN and version < 5 and table == "version":
                    _require(new["review_after"] is None and new["evidence_json"] == "[]", "版本复查字段转换错误")
                changed = {key for key in old.keys() if old[key] != new[key]}
                _require(not changed or changed <= _upgrade_changes(table, old, new, version),
                         f"{table} 升级后旧记录内容不符")
            if table not in ("rt_task", "sqlite_sequence"):
                _require(current.fetchone() is None, f"{table} 升级后存在额外记录")


def copy_databases(source: Path, stage: Runtime, expected: dict, *, allow_missing_main=False) -> dict:
    """调用方持有源和目标的迁移独占权及旧模块锁。暂存区不与其他写者共享。"""
    source, target = Path(source), stage.user_root
    if stage.isolated:
        _require(source.is_relative_to(stage.sandbox) and target.is_relative_to(stage.sandbox),
                 "数据库迁移不能跨越隔离夹具")
    try:
        source, target = checked_path(source), checked_path(target)
        _require(not overlaps(source, target) and not overlaps(stage.install_root, target), "暂存区必须独立")
        original = inspect_databases(source, allow_missing_main=allow_missing_main)
        if original != expected:
            raise HubError("MIGRATION_CHANGED", "源数据库与预检不符，请重新预检")
        directory = data_path(target, "data")
        _require(not directory.exists() or not any(directory.iterdir()), "数据库暂存区非空")
        if original:
            directory.mkdir(parents=True, exist_ok=True)
        for name in original:
            _backup(data_path(source, "data", name), directory / name, directory / _LOCKS[name])
        _require(inspect_databases(target, allow_missing_main=allow_missing_main) == original, "数据库备份与源内容不符")
        if inspect_databases(source, allow_missing_main=allow_missing_main) != original:
            raise HubError("MIGRATION_CHANGED", "复制期间源数据库发生变化")

        # 只有识别为旧结构的库才允许改变。圆桌升级可补建任务，早期目录库会补建批次。
        upgraded = {}
        if _MAIN in original and original[_MAIN]["version"] < SCHEMA_VERSION:
            Database(stage).initialize(staged=True)
            upgraded[_MAIN] = set()
        if _ROUND in original:
            from .roundtable.store import ROUNDTABLE_SCHEMA_VERSION, RoundtableStore

            if original[_ROUND]["version"] < ROUNDTABLE_SCHEMA_VERSION:
                RoundtableStore(stage).ensure_ready()
                upgraded[_ROUND] = {"tasks", "unfinished_tasks"}
        if _CATALOG in original:
            catalog = Catalog(stage)
            with catalog.read_strict() as db:
                legacy = db is not None and not _columns(db, "inbox_batch")
            if legacy:
                catalog.initialize()
                upgraded[_CATALOG] = {"batches"}
        if _MAIN in original:
            _require(Service(stage, initialize=False).verify()["ok"], "暂存主库核验失败")
        report = inspect_databases(target, allow_missing_main=allow_missing_main)
        _require(report.keys() == original.keys(), "升级后数据库清单不符")
        for name, old in original.items():
            if name not in upgraded:
                _require(report[name] == old, f"{name} 在核验期间被修改")
            else:
                _verify_retained(source, target, name, old["version"])
                for key, count in old["counts"].items():
                    current = report[name]["counts"][key]
                    _require(current == count or key in upgraded[name] and current > count,
                             f"{name} 升级前后记录数量不符")
        if _MAIN in upgraded and original[_MAIN]["version"] < 4:
            # 空暂存区中仅本批升级会生成此中间副本。原安装和原有 .bak 由上层保持不变。
            with file_lock(directory / _LOCKS[_MAIN]):
                backup = data_path(directory, "hub.sqlite3.v3.bak")
                with _reader(backup) as db:
                    _require(db.execute("PRAGMA user_version").fetchone()[0] == 3
                             and db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "中间回退点无效")
                backup.unlink()
        return report
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise HubError("MIGRATION_FAILED", "暂存数据库复制、升级或核验失败") from exc
