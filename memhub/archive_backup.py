"""Windows 加密换机备份。云端保存双包装密钥，本机令牌仅当前 DPAPI 用户可解。"""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile

from . import lineage
from .archive import TombstoneFilter
from .config import checked_path, data_path, overlaps, runtime
from .coordination import read_state, save_state
from .db import SCHEMA_VERSION, file_lock
from .models import compact, invalid, now


_PTR, _ULONG = ctypes.c_void_p, ctypes.c_uint32


class _AuthInfo(ctypes.Structure):
    # bcrypt.h BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO，保留原生对齐。
    _fields_ = [
        ("cbSize", _ULONG), ("dwInfoVersion", _ULONG),
        ("pbNonce", _PTR), ("cbNonce", _ULONG),
        ("pbAuthData", _PTR), ("cbAuthData", _ULONG),
        ("pbTag", _PTR), ("cbTag", _ULONG),
        ("pbMacContext", _PTR), ("cbMacContext", _ULONG),
        ("cbAAD", _ULONG), ("cbData", ctypes.c_uint64), ("dwFlags", _ULONG),
    ]


class _Blob(ctypes.Structure):
    _fields_ = [("size", _ULONG), ("data", _PTR)]


_cng = ctypes.WinDLL("bcrypt.dll")
_crypt = ctypes.WinDLL("crypt32.dll", use_last_error=True)
_free = ctypes.WinDLL("kernel32.dll").LocalFree
_free.argtypes, _free.restype = [_PTR], _PTR
_cng.BCryptOpenAlgorithmProvider.argtypes = [
    ctypes.POINTER(_PTR), ctypes.c_wchar_p, ctypes.c_wchar_p, _ULONG]
_cng.BCryptSetProperty.argtypes = [_PTR, ctypes.c_wchar_p, _PTR, _ULONG, _ULONG]
_cng.BCryptGenerateSymmetricKey.argtypes = [
    _PTR, ctypes.POINTER(_PTR), _PTR, _ULONG, _PTR, _ULONG, _ULONG]
_cng.BCryptDestroyKey.argtypes = [_PTR]
_cng.BCryptCloseAlgorithmProvider.argtypes = [_PTR, _ULONG]
for _op in (_cng.BCryptEncrypt, _cng.BCryptDecrypt):
    _op.argtypes = [_PTR, _PTR, _ULONG, ctypes.POINTER(_AuthInfo), _PTR, _ULONG,
                    _PTR, _ULONG, ctypes.POINTER(_ULONG), _ULONG]
for _op in (_crypt.CryptProtectData, _crypt.CryptUnprotectData):
    _op.argtypes = [ctypes.POINTER(_Blob), _PTR, _PTR, _PTR, _PTR, _ULONG, ctypes.POINTER(_Blob)]


def _nt(status):
    if status < 0:
        if status & 0xffffffff == 0xC000A002:  # STATUS_AUTH_TAG_MISMATCH
            raise ValueError("AES-GCM 认证失败")
        raise OSError(f"Windows CNG 调用失败 (0x{status & 0xffffffff:08x})")


def _gcm(key, data, aad, nonce, tag=None):
    if ctypes.sizeof(_PTR) != 8 or ctypes.sizeof(_AuthInfo) != 88 or _AuthInfo.cbData.offset != 72:
        raise OSError("需要 64 位 Windows CNG")
    if len(key) != 32 or max(len(data), len(aad)) > 0xffffffff:
        raise ValueError("AES-256-GCM 参数长度错误")
    alg, handle = _PTR(), _PTR()
    ref = ctypes.byref
    _nt(_cng.BCryptOpenAlgorithmProvider(ref(alg), "AES", None, 0))
    try:
        mode = ctypes.create_unicode_buffer("ChainingModeGCM")
        _nt(_cng.BCryptSetProperty(alg, "ChainingMode", mode, ctypes.sizeof(mode), 0))
        _nt(_cng.BCryptGenerateSymmetricKey(alg, ref(handle), None, 0, key, 32, 0))
        mac = ctypes.create_string_buffer(tag or bytes(16), 16)
        info = _AuthInfo(ctypes.sizeof(_AuthInfo), 1, ctypes.cast(nonce, _PTR), 12,
                         ctypes.cast(aad, _PTR), len(aad), ctypes.addressof(mac), 16)
        # 空消息的输入、输出同时置 NULL，执行认证，避免仅查询输出长度。
        out = ctypes.create_string_buffer(len(data)) if data else None
        size = _ULONG()
        op = _cng.BCryptEncrypt if tag is None else _cng.BCryptDecrypt
        _nt(op(handle, data or None, len(data), ref(info), None, 0, out, len(data), ref(size), 0))
        if size.value != len(data):
            raise OSError("CNG 返回长度异常")
        return out.raw if out else b"", mac.raw
    finally:
        if handle:
            _cng.BCryptDestroyKey(handle)
        _cng.BCryptCloseAlgorithmProvider(alg, 0)


def aes_gcm_encrypt(key: bytes, plaintext: bytes, aad: bytes) -> bytes:
    nonce = secrets.token_bytes(12)
    ciphertext, tag = _gcm(key, plaintext, aad, nonce)
    return nonce + ciphertext + tag


def aes_gcm_decrypt(key: bytes, payload: bytes, aad: bytes) -> bytes:
    if len(payload) < 28:
        raise ValueError("AES-GCM 密文不完整")
    return _gcm(key, payload[12:-16], aad, payload[:12], payload[-16:])[0]


def _dpapi(data, *, protect):
    src, dst = _Blob(len(data), ctypes.cast(data, _PTR)), _Blob()
    op = _crypt.CryptProtectData if protect else _crypt.CryptUnprotectData
    # CRYPTPROTECT_UI_FORBIDDEN，用户作用域。
    if not op(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.memset(dst.data, 0, dst.size)
        _free(dst.data)


def _publish_bytes(path: Path, payload: bytes, *, replace=True):
    path = checked_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            (os.replace if replace else os.rename)(temp, checked_path(path))
        finally:
            stream.close()
            temp.unlink(missing_ok=True)


_SCRYPT = dict(n=32768, r=8, p=1, dklen=32)
_FORMAT = {"version": 1, "cipher": "AES-256-GCM", "scrypt": _SCRYPT}
_CHECK = b"MemoBridge/archive_backup/key_check/v1"


def _derive(secret, salt):
    return hashlib.scrypt(secret.encode(), salt=salt, maxmem=64 << 20, **_SCRYPT)


def _header_bytes(header):
    return json.dumps(header, sort_keys=True, separators=(",", ":")).encode()


def _new_header(secret, code, key):
    header = dict(_FORMAT)
    for name, value in (("passphrase", secret), ("recovery", code)):
        salt = secrets.token_bytes(16)
        wrapped = aes_gcm_encrypt(_derive(value, salt), key, _CHECK + name.encode())
        header[name] = {"salt": salt.hex(), "wrapped": wrapped.hex()}
    # 同时认证两份包装。任一份损坏时，另一份解锁也不能误报验证通过。
    header["check"] = aes_gcm_encrypt(key, _CHECK, _header_bytes(header)).hex()
    return _header_bytes(header)


def _read_small(path):
    with checked_path(path).open("rb") as stream:
        raw = stream.read(16385)
    if not 0 < len(raw) <= 16384:
        raise ValueError("解锁文件大小异常")
    return raw


def _unwrap(header, secret, token):
    check = bytes.fromhex(header.pop("check"))
    if any(header[name] != value for name, value in _FORMAT.items()):
        raise ValueError("不支持的加密格式")
    if secret is None:
        key = _dpapi(_read_small(token), protect=False)
    else:
        for name in ("passphrase", "recovery"):
            entry = header[name]
            wrapped, salt = bytes.fromhex(entry["wrapped"]), bytes.fromhex(entry["salt"])
            try:
                key = aes_gcm_decrypt(_derive(secret, salt), wrapped, _CHECK + name.encode())
                break
            except ValueError:
                continue
        else:
            raise ValueError("无法解锁")
    if aes_gcm_decrypt(key, check, _header_bytes(header)) != _CHECK:
        raise ValueError("密钥校验失败")
    return key


def unlock_key(root: Path, secret: str | None, token: Path | None = None, *,
               create=False) -> tuple[bytes, str | None]:
    """仅初次建库返回恢复码。显式口令失败绝不回退到已缓存的本地令牌。"""
    root = checked_path(root)
    if token is not None and checked_path(token).resolve().is_relative_to(root.parent.resolve()):
        raise ValueError("本地解锁令牌禁止写入云盘")
    if secret is not None and (not isinstance(secret, str) or not secret.strip()
                               or len(secret.encode()) > 1024):
        raise ValueError("换机口令为空或过长")
    path = checked_path(root / "key_check.json")
    code = None
    if create and not path.exists():
        if secret is None:
            raise ValueError("首次加密备份需要设置换机口令")
        if (root / "manifest.enc").exists() or (root / "segments").exists():
            raise ValueError("已有档案缺失密钥文件，请先完成同步")
        key, code = secrets.token_bytes(32), secrets.token_urlsafe(32)
        _publish_bytes(path, _new_header(secret, code, key), replace=False)
    else:
        if secret is None and token is None:
            raise ValueError("需要换机口令或离线恢复码")
        try:
            key = _unwrap(json.loads(_read_small(path)), secret, token)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OSError):
            raise ValueError("换机口令、离线恢复码或本地令牌无效，或密钥文件损坏") from None
    if token is not None and secret is not None:
        _publish_bytes(token, _dpapi(key, protect=True))
    return key, code


# 档案和主库按逻辑对象导出，永远不接受远端 SQL、库文件或任意目标路径。
_VERSION = 1
# 仅清单升级，旧端不能忽略新对象中的历史。密钥、分段 AAD 和墓碑日志沿用 v1。
_MANIFEST_VERSION = 2
_MAX_ATTACHMENT = 10 * 1024 * 1024
_FORGET = "请先同步最新遗忘记录。旧明文快照仍可能含已删除的内容。"
_CACHE_REASON = "提炼批次与模型摘录仅留本机，恢复后保留待核缺口，不自动重跑。"
_TABLES = {"memory", "version", "memory_change", "scope_meta", "conversations", "turns", "chapters",
           "dormant_associations", "dream_events", "dream_progress", "tombstones", "title_history"}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _encode(value):
    return compact(value).encode("utf-8")


def _aad(kind, identity=""):
    return _encode(["MemoBridge", _VERSION, kind, identity])


def _root(hub, directory):
    from .cloud import Cloud
    path = Cloud(hub)._directory(dict(cloud_dir=directory))
    if any(overlaps(path, Path(host)) for host in hub.local_state.read_readonly()["host_roots"].values()):
        invalid("档案云盘不能与宿主目录重叠")
    return checked_path(path / "archive_backup")


def _head_path(hub, root):
    identity = _sha(_read_small(root / "key_check.json"))
    return data_path(hub.db.directory, "archive_heads", identity + ".json")


def _token(hub, root):
    # 以备份库的既有身份分开保存，移动目录仍可解锁。旧版单令牌仅兼容读取。
    token = _head_path(hub, root).with_suffix(".dpapi")
    return token if token.is_file() else data_path(hub.root, "data", "archive_unlock.dpapi")


def _open_json(root, key, name):
    raw = checked_path(root / (name + ".enc")).read_bytes()
    data = json.loads(aes_gcm_decrypt(key, raw, _aad(name)))
    supported = (_VERSION, _MANIFEST_VERSION) if name == "manifest" else (_VERSION,)
    if not isinstance(data, dict) or type(data.get("format")) is not int or data["format"] not in supported:
        invalid("档案格式不兼容")
    return data


def _segment(root, key, kind, identity):
    if not re.fullmatch("[0-9a-f]{64}", identity):
        invalid("档案分段标识无效")
    path = checked_path(root / "segments" / (identity + ".enc"))
    plain = aes_gcm_decrypt(key, path.read_bytes(), _aad(kind, identity))
    if _sha(_aad(kind) + plain) != identity:
        invalid("档案分段内容与标识不符")
    return plain


def _rows(db, table, suffix="", args=()):
    return [dict(row) for row in db.execute(f"SELECT * FROM {table} {suffix}", args)]


def _stones(hub):
    if not hub.archive.path.exists():
        return []
    with hub.archive._read() as db:
        return _rows(db, "tombstones", "ORDER BY tid")


def _union(*groups):
    # tid 只在原设备本地单调，跨设备按业务唯一键合并。
    result = {}
    for rows in groups:
        for row in rows:
            identity = row["kind"], row["target_key"], row["fingerprint"]
            result.setdefault(identity, {k: v for k, v in row.items() if k != "tid"})
    return [result[k] for k in sorted(result)]


def _journal(root, key, manifest, expected_clock=0):
    """先读独立发布的墓碑头，再核验所有不可变批次。旧清单可以使用更新的日志。"""
    try:
        head = _open_json(root, key, "tombstones")
        batches = set(head["batches"])
        if (head["clock"] < max(manifest["clock"], expected_clock)
                or not set(manifest["tombstones"]["batches"]) <= batches):
            return None
        # 包括另一设备已经落盘、但本地头文件尚未合并的批次。
        journal = checked_path(root / "tombstones")
        batches.update(p.stem for p in journal.glob("*.enc"))
        logs = {}
        for digest in sorted(batches):
            if not re.fullmatch("[0-9a-f]{64}", digest):
                return None
            blob = checked_path(journal / (digest + ".enc")).read_bytes()
            if _sha(blob) != digest:
                return None
            logs[digest] = json.loads(aes_gcm_decrypt(key, blob, _aad("forget-batch")))
        for summary in (head, manifest["tombstones"]):
            known = _union(*(logs[k] for k in summary["batches"]))
            if _sha(_encode(known)) != summary["digest"]:
                return None
        return head["clock"], sorted(batches), _union(*logs.values())
    except (OSError, KeyError, TypeError, ValueError):
        return None


def _publish_journal(root, key, previous, local):
    clock, batches, old = previous
    rows = _union(old, local)
    if rows != old:
        prior = {(s["kind"], s["target_key"], s["fingerprint"]) for s in old}
        delta = [s for s in rows if (s["kind"], s["target_key"], s["fingerprint"]) not in prior]
        blob = aes_gcm_encrypt(key, _encode(delta), _aad("forget-batch"))
        digest = _sha(blob)
        _publish_bytes(checked_path(root / "tombstones" / (digest + ".enc")), blob, replace=False)
        batches = sorted([*batches, digest])
        # 两台机器独立记录同一业务键时，保持与读取时相同的确定性顺序。
        rows = _union(*(json.loads(aes_gcm_decrypt(key, checked_path(
            root / "tombstones" / (d + ".enc")).read_bytes(), _aad("forget-batch"))) for d in batches))
    head = dict(format=_VERSION, clock=clock + 1, digest=_sha(_encode(rows)), batches=batches, count=len(rows))
    _publish_bytes(checked_path(root / "tombstones.enc"), aes_gcm_encrypt(key, _encode(head), _aad("tombstones")))
    return head, rows


def _file_sources(hub, state):
    from .prompts import resolve_host_root_dir
    base = hub.db.directory
    for name in ("steward/custom_patrols.json", "custom_prompts.json", "rules/policy.json"):
        path = data_path(base, name)
        if path.is_file():
            yield name, path
    for folder, patterns in (("rules", ("*.md", "backups/*.bak", "journal/*.json")),
                             ("prompts", ("*.md", "*.json"))):
        directory = data_path(base, folder)
        if directory.is_dir():
            for pattern in patterns:
                checked_path(directory / Path(pattern).parent)
                for path in directory.glob(pattern):
                    if checked_path(path).is_file():
                        yield path.relative_to(base).as_posix(), path
    for folder in ("attachments", "rules/imported"):
        stack = [data_path(base, folder)]
        while stack:
            directory = stack.pop()
            if not directory.is_dir():
                continue
            for path in directory.iterdir():
                if checked_path(path).is_dir():
                    stack.append(path)
                elif folder == "attachments" or path.suffix.lower() == ".md":
                    yield path.relative_to(base).as_posix(), path
    for host, location in state["host_roots"].items():
        if host not in ("codex", "antigravity", "workbuddy"):
            continue
        directory = resolve_host_root_dir(location, hub_root=hub.runtime)
        for pattern in ("AGENTS.md", "rules/*.md"):
            checked_path(directory / Path(pattern).parent)
            for path in directory.glob(pattern):
                if checked_path(path).is_file():
                    yield f"rules/imported/{hub.device_id}/{host}/" + path.relative_to(directory).as_posix(), path


def _objects(hub, skipped, omitted_caches=None):
    from .changes import validate_changes
    from .portable import scan_secret_hits
    state = hub.local_state.read_readonly()
    bindings = {k: state[k] for k in ("path_to_scope", "dir_hints", "host_roots", "primary_workspace")}
    bindings["platforms"] = sorted(set(hub.archive.grants()) | set(state["host_roots"]))
    with hub.db.read() as db:
        if db.execute("SELECT 1 FROM sync_conflict WHERE resolved_at IS NULL").fetchone():
            invalid("请先解决主库同步冲突")
        validate_changes(db)
        # 已裁决的槽位分支可能只在冲突记录中，不能脱离原件恢复成另一条记忆。
        skipped.extend("memory_change_without_memory" for _ in db.execute(
            "SELECT 1 FROM memory_change LEFT JOIN memory USING(mid) WHERE memory.mid IS NULL"))
        yield "projects", "", _encode(dict(bindings=bindings, prefs=state["project_prefs"], edges=lineage.edges(db),
                                           scopes=_rows(db, "scope_meta", "ORDER BY scope")))
        for row in db.execute("SELECT * FROM memory ORDER BY mid"):
            args = (row["mid"],)
            versions = _rows(db, "version", "WHERE mid=? ORDER BY rev", args)
            changes = _rows(db, "memory_change", "WHERE mid=? ORDER BY rowid", args)
            raw = _encode(dict(memory=dict(row), versions=versions, memory_change=changes))
            if scan_secret_hits(raw)[0]:
                skipped.append("memory")
                continue
            yield "memory", "", raw
    if hub.archive.path.exists():
        with hub.archive._read() as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if omitted_caches is not None:
                for table in ("dream_batch", "dream_extract"):
                    if table in tables:
                        omitted_caches[table] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for row in db.execute("SELECT * FROM conversations ORDER BY cid"):
                args = (row["cid"],)
                record = dict(conversations=[dict(row)],
                              turns=_rows(db, "turns", "WHERE cid=? ORDER BY seq", args),
                              chapters=_rows(db, "chapters", "WHERE cid=? ORDER BY seq", args),
                              dormant_associations=_rows(db, "dormant_associations",
                                                         "WHERE source_cid=? ORDER BY aid", args))
                for table in ("dream_events", "dream_progress", "title_history"):
                    if table in tables:
                        record[table] = _rows(db, table, "WHERE cid=? ORDER BY rowid", args)
                raw = _encode(record)
                if scan_secret_hits(raw)[0]:
                    skipped.append("conversation")
                    continue
                yield "conversation", "", raw
    for name, path in _file_sources(hub, state):
        if (path.name.lower() in {"auth.json", "credentials.json", "cookies", "login data", "local_state.json",
                                  "web_chatgpt_tunnel_cred.dpapi.json"}
                or path.name.lower().startswith(".env") or path.suffix.lower() in
                {".key", ".pem", ".pfx", ".p12", ".dpapi", ".sqlite3", ".db", ".pyc"}):
            skipped.append("sensitive_file")
            continue
        if name.startswith("attachments/") and path.stat().st_size > _MAX_ATTACHMENT:
            skipped.append("oversize")
            continue
        raw = path.read_bytes()
        if scan_secret_hits(raw)[0]:
            skipped.append("sensitive_file")
            continue
        yield "file", name, raw


def _high_water(hub, root):
    path = _head_path(hub, root)
    return path, (read_state(path) or {}).get("clock", 0)


def _pack(hub, root, key):
    older = None
    receipt, clock = _high_water(hub, root)
    manifest_path = checked_path(root / "manifest.enc")
    if manifest_path.exists():
        older = _open_json(root, key, "manifest")
        previous = _journal(root, key, older, clock)
        if previous is None:
            invalid(_FORGET)
    elif clock or (root / "tombstones.enc").exists():
        invalid("缺少原清单，" + _FORGET)
    else:
        previous = (0, [], [])
    segments, skipped, added = [], [], 0
    # 计划内排除单独计数，不与导致恢复验证失败的缺项混合。
    omitted = dict(dream_batch=0, dream_extract=0)
    for kind, name, raw in _objects(hub, skipped, omitted):
        digest = _sha(_aad(kind) + raw)
        path = checked_path(root / "segments" / (digest + ".enc"))
        if not path.exists():
            _publish_bytes(path, aes_gcm_encrypt(key, raw, _aad(kind, digest)), replace=False)
            added += 1
        # 增量复用也校验已有分段，禁止发布指向损坏内容的新清单。
        if _segment(root, key, kind, digest) != raw:
            invalid("分段回读失败")
        segments.append(dict(kind=kind, name=name, id=digest))
    head, stones = _publish_journal(root, key, previous, _stones(hub))
    devices = dict(older["devices"]) if older else {}
    devices[hub.device_id] = dict(clock=head["clock"], created_at=now(), segments=segments, skipped=skipped,
                                  schema_version=SCHEMA_VERSION, omitted_caches=omitted)
    manifest = dict(format=_MANIFEST_VERSION, clock=head["clock"], devices=devices, latest_device=hub.device_id,
                    tombstones=head)
    if _journal(root, key, manifest) != (head["clock"], head["batches"], stones):
        invalid("墓碑日志已变化，需重新备份")
    _publish_bytes(manifest_path, aes_gcm_encrypt(key, _encode(manifest), _aad("manifest")))
    if _open_json(root, key, "manifest") != manifest:
        invalid("档案清单回读失败")
    return dict(clock=head["clock"], added=added, segments=len(segments), skipped=skipped,
                tombstones=len(stones), omitted_caches=omitted, cache_reason=_CACHE_REASON), receipt


def backup_machine(hub, cloud_dir, passphrase=None):
    from .cloud import archive_stamp, record_archive_sync
    if not hub._writable:
        invalid("只读服务不能备份")
    root = _root(hub, cloud_dir)
    root.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(data_path(hub.db.directory, "archive_backup.lock")):
        stamp = archive_stamp(hub)
        if not root.exists() or not any(root.iterdir()):
            if root.exists():
                root.rmdir()
            # 首次发布失败可重试，避免生成了不可再取的恢复码却没有可用备份。
            with tempfile.TemporaryDirectory(dir=root.parent, prefix=".archive-") as folder:
                stage = Path(folder) / "archive_backup"
                key, code = unlock_key(stage, passphrase, create=True)
                report, receipt = _pack(hub, stage, key)
                _publish_bytes(receipt.with_suffix(".dpapi"), _dpapi(key, protect=True))
                stage.rename(root)
        else:
            token = _head_path(hub, root).with_suffix(".dpapi") if passphrase is not None else _token(hub, root)
            key, code = unlock_key(root, passphrase, token)
            report, receipt = _pack(hub, root, key)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        save_state(receipt, dict(clock=report["clock"]))
        record_archive_sync(hub, root.parent, stamp)
        return dict(report, recovery_code=code)


class _Suppression(TombstoneFilter):
    def __init__(self, stones):
        super().__init__(stones)
        self.mids = set()
        self.versions = set()

    def inspect(self, memory, versions):
        for version in versions:
            if self.blocked(memory, version):
                self.versions.add(version["vuid"])
        if versions[-1]["vuid"] in self.versions:
            self.mids.add(memory["mid"])

    def propagate(self, edges):
        lineage.propagate_retractions(edges, self.mids, self.versions, self.beliefs)

    def blocked(self, memory, version):
        return self.blocks_memory(memory["mid"], memory["slot"], version["vuid"], version["title"],
                                  version["body"], version["evidence_json"])


def guard_snapshot(hub, directory, conn, *, vuid=None):
    """旧 ZIP 无独立防复活信息，无法确认安全时拒绝安装。"""
    root = checked_path(directory / "archive_backup")
    stones = _stones(hub)
    saved = read_state(data_path(hub.db.directory, "archive_sync.json"))
    if (root.exists() and any(root.iterdir())) or (saved and saved["directory"] == str(directory)):
        try:
            key, _ = unlock_key(root, None, _token(hub, root))
            ledger = _journal(root, key, _open_json(root, key, "manifest"), _high_water(hub, root)[1])
        except (OSError, ValueError):
            ledger = None
        if ledger is None:
            invalid(_FORGET)
        stones = _union(stones, ledger[2])
    if stones:
        suppression = _Suppression(stones)
        for row in conn.execute("SELECT m.slot,v.* FROM memory m JOIN version v USING(mid)"):
            if suppression.blocked(row, row):
                suppression.versions.add(row["vuid"])
        current = dict(conn.execute("SELECT vuid,mid FROM current_version"))
        suppression.mids.update(current[k] for k in suppression.versions if k in current)
        suppression.propagate(lineage.edges(conn))
        if vuid is not None:
            selected = conn.execute("SELECT mid FROM version WHERE vuid=?", (vuid,)).fetchone()
            if vuid not in suppression.versions and selected and selected[0] not in suppression.mids:
                return
        if suppression.mids or vuid in suppression.versions:
            invalid("旧快照含已遗忘的记忆，拒绝激活。" + _FORGET)


def _insert(db, table, row):
    # 列表取自新机固定 schema，远端只提供参数值。
    if table not in _TABLES:
        invalid("不支持的档案表")
    fields = [col[1] for col in db.execute(f"PRAGMA table_info({table})")]
    if table == "tombstones":
        fields.remove("tid")
    if set(fields) != row.keys():
        invalid("档案字段与本机格式不一致")
    db.execute(f"INSERT INTO {table}({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
               [row[k] for k in fields])


def _conversation(db, record, suppression):
    from .archive_index import rebuild_conversation_indexes
    row, = record["conversations"]
    if row["cid"] in suppression.purged:
        return False
    if row["cid"] in suppression.hidden:
        row["status"] = "hidden_deleted"
    row["cwd"] = None
    _insert(db, "conversations", row)
    for table in ("turns", "chapters", "dormant_associations", "dream_events", "dream_progress", "title_history"):
        for item in record.get(table, []):
            if table in ("dream_events", "dormant_associations"):
                from .archive import _hash
                text = item.get("text") or item.get("insight") or ""
                if suppression.blocks_dream(text, item.get("slot"), "dismiss:" + _hash(text)):
                    continue
            _insert(db, table, item)
    # dream_batch 和 dream_extract 是本机可重算缓存，不随密文分段迁移。
    # 仅按已认证的章节范围登记缺口，禁止把旧水位当作本机核验回执。
    from .dream_store import restored
    restored(db, row)
    rebuild_conversation_indexes(db, row["cid"])
    return True


def _restore_file(base, name, raw, suppression):
    relative = Path(name)
    if (not relative.parts or relative.anchor or ".." in relative.parts or relative.as_posix() != name
            or not (name.startswith(("rules/", "attachments/", "prompts/"))
                    or name in ("custom_prompts.json", "steward/custom_patrols.json"))):
        invalid("不允许的档案文件路径")
    if name.startswith("attachments/"):
        if len(raw) > _MAX_ATTACHMENT:
            invalid("附件超出换机大小上限")
        if suppression.sources.intersection(relative.parts):
            return
    if name == "steward/custom_patrols.json":
        config = json.loads(raw)
        for task in config["tasks"]:
            task.update(enabled=False, runtime_state="disabled")
        config.update(logs=[], proposals=[], seen={})
        raw = _encode(config)
    _publish_bytes(data_path(base, relative), raw, replace=False)


def _materialize(stage, root, key, manifest, stones):
    from .changes import validate_changes
    from .service import Service
    from .search import index_version
    from .title_patrol import TitlePatrol
    # v1 清单及多设备清单中保留的旧设备没有主库版本声明。
    source_schema = manifest.get("schema_version", 5)
    if type(source_schema) is not int or source_schema not in (5, SCHEMA_VERSION):
        invalid("换机备份主库版本不兼容")
    fresh = Service(stage)
    TitlePatrol(fresh)  # 复用标题历史表和索引的初始化。
    suppression = _Suppression(stones)
    if stones:
        for item in manifest["segments"]:
            if item["kind"] == "memory":
                obj = json.loads(_segment(root, key, "memory", item["id"]))
                suppression.inspect(obj["memory"], obj["versions"])
    pending = None
    counts = dict(memories=0, memory_changes=0, conversations=0, suppressed=0)
    with fresh.archive._write() as db:
        for stone in stones:
            _insert(db, "tombstones", stone)
    # 分段先在锁外认证，避免持有数据库写锁等待云盘。
    for entry in manifest["segments"]:
        kind = entry["kind"]
        raw = _segment(root, key, kind, entry["id"])
        if kind == "file":
            _restore_file(fresh.db.directory, entry["name"], raw, suppression)
            continue
        data = json.loads(raw)
        if kind == "projects":
            pending = data["bindings"]
            suppression.propagate(data["edges"])
            fresh.local_state.update(project_prefs=data["prefs"])
            with fresh.db.write() as db:
                for child, parent, vuid in data["edges"]:
                    if child not in suppression.mids:
                        lineage.link(db, child, parent, vuid)
                for row in data["scopes"]:
                    _insert(db, "scope_meta", row)
        elif kind == "memory":
            fields = {"memory", "versions"} if source_schema == 5 else {"memory", "versions", "memory_change"}
            if not isinstance(data, dict) or data.keys() != fields:
                invalid("记忆分段与声明的主库版本不一致")
            memory = data["memory"]
            versions = data["versions"]
            changes = data.get("memory_change", [])
            if (not isinstance(memory, dict) or not memory.get("mid")
                    or not isinstance(versions, list) or not versions or not isinstance(changes, list)
                    or any(not isinstance(row, dict) or row.get("mid") != memory["mid"]
                           for rows in (versions, changes) for row in rows)):
                invalid("记忆版本或变更历史与原件不一致")
            if memory["mid"] in suppression.mids:
                counts["suppressed"] += 1
                continue
            with fresh.db.write() as db:
                _insert(db, "memory", memory)
                for version in versions:
                    _insert(db, "version", version)
                for change in changes:
                    _insert(db, "memory_change", change)
                index_version(db, versions[-1])
            counts["memories"] += 1
            counts["memory_changes"] += len(changes)
        elif kind == "conversation":
            with fresh.archive._write() as db:
                if _conversation(db, data, suppression):
                    counts["conversations"] += 1
                else:
                    counts["suppressed"] += 1
        else:
            invalid("不支持的换机分段")
    device = fresh.device_id
    with fresh.db.write() as db:
        lineage.propagate(db, device)
        validate_changes(db)
    if pending is None or not fresh.verify()["ok"]:
        invalid("换机主库校验失败")
    with fresh.archive._write() as db:
        if db.execute("PRAGMA foreign_key_check").fetchone() or db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            invalid("恢复的对话库校验失败")
        for table in ("archive_fts_terms", "archive_fts_tri"):
            db.execute(f"INSERT INTO {table}({table}) VALUES('integrity-check')")
    pending["status"] = "pending_rebind"
    save_state(data_path(fresh.db.directory, "pending_rebind.json"), pending)
    return dict(counts, pending_rebind=pending, source_schema_version=source_schema,
                missing=["memory_change"] if source_schema == 5 else [])


def _recover(hub, cloud_dir, secret, target, expected_clock, device_id):
    if type(expected_clock) is not int or expected_clock < 0:
        invalid("遗忘记录时钟无效")
    root = _root(hub, cloud_dir)
    key, _ = unlock_key(root, secret)
    manifest = _open_json(root, key, "manifest")
    selected = device_id or manifest["latest_device"]
    if selected not in manifest["devices"]:
        invalid("未找到该设备的换机备份")
    snapshot = manifest["devices"][selected]
    receipt, clock = _high_water(hub, root)
    ledger = _journal(root, key, manifest, max(expected_clock, clock))
    if ledger is None:
        # 隔离态仅验证密文，不创建可被旧客户端误开的活库。
        for item in snapshot["segments"]:
            _segment(root, key, item["kind"], item["id"])
        return dict(ok=False, quarantined=True, automatic_recall=False, message=_FORGET)
    latest, _, stones = ledger
    stones = _union(stones, _stones(hub))
    base = target if target else hub.db.directory
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base, prefix=".machine-") as temp:
        stage = Path(temp)
        report = _materialize(stage, root, key, snapshot, stones)
        if (_journal(root, key, manifest, latest) != ledger
                or _open_json(root, key, "manifest") != manifest or _union(stones, _stones(hub)) != stones):
            invalid("恢复期间档案或遗忘记录已更新，请重新执行")
        if target:
            high = data_path(stage, "data", "archive_heads", receipt.name)
            _publish_bytes(high.with_suffix(".dpapi"), _dpapi(key, protect=True))
            high.parent.mkdir(parents=True, exist_ok=True)
            save_state(high, dict(clock=latest))
            (stage / "data").rename(checked_path(target / "data"))
        else:
            receipt.parent.mkdir(parents=True, exist_ok=True)
            save_state(receipt, dict(clock=latest))
    return dict(report, ok=True, quarantined=False, clock=latest, skipped=snapshot["skipped"],
                omitted_caches=snapshot.get("omitted_caches"), cache_reason=_CACHE_REASON,
                device_id=selected, devices={k: item["clock"] for k, item in manifest["devices"].items()})


def verify_recovery(cloud_dir, passphrase_or_code, *, hub=None, expected_clock=0, device_id=None):
    from .retention import record_verified_recovery
    if hub is None:
        from .service import Service
        hub = Service()
    if not hub._writable:
        invalid("只读服务不能登记恢复验证")
    with file_lock(data_path(hub.db.directory, "archive_backup.lock")):
        report = _recover(hub, cloud_dir, passphrase_or_code, None, expected_clock, device_id)
        verified = report["ok"] and not report["skipped"] and not report["missing"]
        if verified:
            record_verified_recovery(hub, cloud_dir)
        return dict(report, verified_recovery=verified)


def restore_machine(cloud_dir, passphrase_or_code, *, target_root, expected_clock=0, device_id=None, hub=None):
    from .service import Service
    paths = runtime(target_root)
    target = paths.user_root
    if target.exists() and any(target.iterdir()):
        invalid("换机恢复需要全新的用户目录")
    source = hub or Service(paths, initialize=False)
    if overlaps(target, _root(source, cloud_dir).parent):
        invalid("恢复目录不能与云盘重叠")
    return _recover(source, cloud_dir, passphrase_or_code, target, expected_clock, device_id)
