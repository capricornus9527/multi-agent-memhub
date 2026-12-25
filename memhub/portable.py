"""独立于记忆快照的宿主冷备和新机装配工单。宿主文件始终只读。"""
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import struct
import tempfile
import uuid
import zipfile
import zlib
import _winapi

from .catalog import open_file, plain_directory, plain_file, verified_info
from .cloud import _copy_new, _hash_file, _publish_json
from .config import overlaps, runtime
from .context_pack import _CREDENTIAL, _KEY, _PRIVATE, redact_outbound_text
from .models import HubError, compact, invalid, is_uuid4, now
from .prompts import (HOST_LAYOUTS, MAX_FILE_BYTES, _ignored, _local_state, _pinned_dir,
                      _read_bytes, is_reparse_or_link, resolve_host_layout, resolve_host_root_dir)

PORTABLE_SCHEMA_VERSION = 1
MAX_TOTAL_BYTES = 64 * 1024**2
MAX_FILES = 4096
_MAX_METADATA = 4 * 1024**2
_MAX_ZIP = 80 * 1024**2
_RESTRICTED = {"baseline", "baseline.json", "local_state.json"}
RESTORE_GUARDRAILS = (
    dict(title="先审后写", text="必先输出原样写入清单、路径/盘符替换对照表，单列可选的过时/冗余精简建议（默认全部否决）。"),
    dict(title="默认保真", text="除经确认的路径替换外，未获逐项批准严禁删改或重写老规则。"),
    dict(title="禁静默覆盖", text="目标目录已有同名文件时必先输出 Diff，由用户选覆盖 / 合并 / 跳过。"),
    dict(title="确认门禁与验真", text="未收到明确授权严禁调用写文件工具。获准写入前先备份目标旧文件，"
         "原样还原的文件写后校验 SHA-256，改过本机路径的文件展示最终 Diff。"),
)


# 路径匹配可能先吞掉整串查询参数。单独匹配凭据，赋值与它的值算一次。
_SECRET = re.compile(
    r"""(?<![a-zA-Z0-9_])(?:["']?""" + _KEY +
    r"""["']?\s*(?:=(?![=>])|:)\s*(?!["']?\[已脱敏:私钥\])"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|""" + _CREDENTIAL + r"""|[^\s,;，；&"'<>]+)"""
    r"|" + _CREDENTIAL +
    r"|eyJ[\w-]*\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+"
    r"|(?:sk-|AIza|gh[pousr]_|github_pat_|xox[baprs]-|AKIA|ASIA|glpat-)[a-zA-Z0-9_-]{8,})")


def scan_secret_hits(raw_bytes):
    """仅返回是否跳过、敏感命中计数及编码，不把脱敏后的文本用作备份。"""
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        count = raw_bytes.count(b"PRIVATE KEY-----")
        return bool(count), {"私钥": count} if count else {}, "binary"
    _, counts = redact_outbound_text(text, slot=False)
    remaining, private = _PRIVATE.subn("[已脱敏:私钥]", text)
    counts["私钥"] = max(private, counts.get("私钥", 0))
    counts["密钥"] = max(sum(1 for _ in _SECRET.finditer(remaining)), counts.get("密钥", 0))
    hits = {key: counts[key] for key in ("密钥", "私钥") if counts.get(key)}
    return bool(hits), hits, "utf-8"


def _hosts(root, layouts):
    state = _local_state(root, layouts).read_readonly()
    if not state["host_roots"]:
        raise HubError("NOT_CONFIGURED", "请先用 prompts set-root 配置宿主目录")
    hosts = {key: resolve_host_root_dir(path, hub_root=root)
             for key, path in state["host_roots"].items()
             if resolve_host_layout(key, layouts=layouts).rules_file is not None}
    return state, hosts


def _config(root, layouts):
    state, hosts = _hosts(root, layouts)
    if not state.get("cloud_dir"):
        raise HubError("NOT_CONFIGURED", "请先配置本机云盘目录")
    if not is_uuid4(state.get("device_id")):
        raise HubError("INVALID_STATE", "本机设备标识无效")
    cloud = resolve_host_root_dir(state["cloud_dir"], hub_root=root)
    directory = cloud / "portable"
    if (is_reparse_or_link(directory) or overlaps(cloud, root.install_root)
            or any(overlaps(directory, path) for path in hosts.values())):
        invalid("冷备目录不能重定向或与宿主目录重叠")
    if directory.exists():
        plain_directory(directory)
    return str(uuid.UUID(state["device_id"])), hosts, directory


def _excluded(name):
    return _ignored(name) or name.casefold() in _RESTRICTED


def _member_parts(name, layouts):
    parts = name.split("/")
    if (not 2 <= len(parts) <= 64 or any(
            not part or len(part) > 255 or _excluded(part) or part.endswith((".", " ")) or Path(part).is_reserved()
            or re.search(r'[\\:<>"|?*\x00-\x1f]', part) for part in parts)):
        invalid("冷备文件路径或宿主标识无效")
    layout = resolve_host_layout(parts[0], layouts=layouts)
    if layout.rules_file is None:
        invalid("该宿主没有可恢复的通用规则或 Skill")
    rel = Path(*parts[1:])
    extra = layout.extra_host_rules_glob
    if not (rel == Path(layout.rules_file)
            or (extra and rel.parent == Path(extra).parent and rel.match(Path(extra).name))
            or (layout.skills_dir is not None and rel.is_relative_to(layout.skills_dir)
                and len(rel.relative_to(layout.skills_dir).parts) >= 2)):
        invalid("冷备文件超出宿主白名单")
    return parts


def _sources(base, layout, skipped):
    """只沿布局给出的静态入口枚举；在进入子目录之前排除重解析点。"""
    def skip(path, reason):
        skipped.append(dict(path=f"{layout.host_id}/{path.relative_to(base).as_posix()}", reason=reason))

    def children(folder):
        if is_reparse_or_link(folder):
            skip(folder, "reparse_point")
        elif folder.exists():
            for path in sorted(plain_directory(folder).iterdir(), key=lambda p: p.name.casefold()):
                if _excluded(path.name):
                    skip(path, "excluded_name")
                else:
                    yield path

    rules = base / layout.rules_file
    if is_reparse_or_link(rules) or rules.exists():
        yield rules
    if layout.extra_host_rules_glob:
        pattern = Path(layout.extra_host_rules_glob)
        for path in children(base / pattern.parent):
            if path.match(pattern.name):
                yield path
    stack = []
    if layout.skills_dir is not None:
        for path in children(base / layout.skills_dir):
            if is_reparse_or_link(path):
                skip(path, "linked_skill_dir")
            elif path.is_dir():
                stack.append(path)
    while stack:
        for path in children(stack.pop()):
            if is_reparse_or_link(path):
                skip(path, "reparse_point")
            elif path.is_dir():
                stack.append(path)
            else:
                yield path


def _content_hash(files):
    values = sorted((f["path"], f["sha256"]) for f in files)
    return sha256(compact(values).encode()).hexdigest()


def _file_record(name, raw):
    return dict(path=name, size=len(raw), sha256=sha256(raw).hexdigest())


def _collect(hosts, layouts):
    files, skipped, payload = [], [], {}
    total = 0
    seen = set()
    for host, base in sorted(hosts.items()):
        layout = resolve_host_layout(host, layouts=layouts)
        for path in _sources(base, layout, skipped):
            name = f"{host}/{path.relative_to(base).as_posix()}"
            _member_parts(name, layouts)
            if name.casefold() in seen:
                invalid("冷备文件路径大小写折叠后重名")
            seen.add(name.casefold())
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or is_reparse_or_link(path) or info.st_nlink != 1):
                skipped.append(dict(path=name, reason="not_plain_file"))
                continue
            if info.st_size > MAX_FILE_BYTES:
                skipped.append(dict(path=name, reason="too_large"))
                continue
            raw = _read_bytes(path, plain_file(path), MAX_FILE_BYTES)
            sensitive, hits, _ = scan_secret_hits(raw)
            if sensitive:
                skipped.append(dict(path=name, hits=hits))
                continue
            total += len(raw)
            if total > MAX_TOTAL_BYTES or len(files) >= MAX_FILES:
                invalid("冷备文件数量或总体积超限")
            files.append(_file_record(name, raw))
            payload[name] = raw
    return dict(files=files, skipped=skipped, content_sha256=_content_hash(files),
                file_count=len(files), total_bytes=total), payload


def collect_portable_plan(root, *, layouts=HOST_LAYOUTS):
    _, hosts = _hosts(runtime(root), layouts)
    return _collect(hosts, layouts)[0]


def _bundle_id(device, created_at):
    stamp = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%S.%fZ")
    return f"{device}_{stamp:%Y%m%dT%H%M%S%fZ}"


def _valid_skip(row):
    if not isinstance(row, dict) or not isinstance(row.get("path"), str):
        return False
    if "hits" not in row:
        return isinstance(row.get("reason"), str)
    hits = row["hits"]
    return (isinstance(hits, dict) and bool(hits) and hits.keys() <= {"密钥", "私钥"}
            and all(type(count) is int and count > 0 for count in hits.values()))


def _valid_manifest(value, key):
    return (isinstance(value, dict) and type(value.get("schema_version")) is int
            and value["schema_version"] == PORTABLE_SCHEMA_VERSION
            and value.get("bundle_id") == key and is_uuid4(value.get("device_id"))
            and isinstance(value.get("skipped"), list)
            and all(_valid_skip(row) for row in value["skipped"])
            and isinstance(value.get("created_at"), str)
            and key == _bundle_id(value["device_id"], value["created_at"])
            and all(isinstance(value.get(k), str) and re.fullmatch("[0-9a-f]{64}", value[k])
                    for k in ("zip_sha256", "content_sha256"))
            and type(value.get("zip_size")) is int and 0 < value["zip_size"] <= _MAX_ZIP
            and type(value.get("file_count")) is int and 0 <= value["file_count"] <= MAX_FILES
            and type(value.get("total_bytes")) is int and 0 <= value["total_bytes"] <= MAX_TOTAL_BYTES)


def _reject_number(value):
    # v1 清单只有整数。连同可溢出为 inf 的指数写法一起拒绝。
    raise ValueError("冷备清单只允许整数")


def _bundles(directory):
    # 轻量列举不下载 ZIP。只认文件名、清单与伴随包三者匹配的记录。
    result = []
    for path in directory.glob("*.manifest.json"):
        key = path.name.removesuffix(".manifest.json")
        if not re.fullmatch(r"[a-f0-9-]{36}_[0-9]{8}T[0-9]{12}Z", key):
            continue
        try:
            manifest = json.loads(_read_bytes(path, plain_file(path), _MAX_METADATA),
                                  parse_constant=_reject_number, parse_float=_reject_number)
            if (_valid_manifest(manifest, key)
                    and plain_file(directory / f"{key}.zip").st_size == manifest["zip_size"]):
                result.append(manifest)
        except (HubError, OSError, ValueError, RecursionError):
            continue
    return sorted(result, key=lambda m: (m["created_at"], m["bundle_id"]), reverse=True)


def list_portable_bundles(root, *, layouts=HOST_LAYOUTS):
    _, _, directory = _config(runtime(root), layouts)
    return dict(bundles=_bundles(directory))


@contextmanager
def _pin(path):
    # 云盘不在项目内。和本机治理目录一样，持有不共享删除的目录句柄直至发布结束。
    handle = _winapi.CreateFile(str(path), 1, 0x1 | 0x2, 0, _winapi.OPEN_EXISTING,
                                0x02000000 | 0x00200000, 0)
    try:
        plain_directory(path)
        yield
    finally:
        _winapi.CloseHandle(handle)


def _temp_base(paths, directory, hosts):
    protected = (directory.parent, *hosts.values())
    if paths.isolated:
        if any(paths.sandbox.is_relative_to(path) for path in protected):
            invalid("隔离临时区不能位于云盘或宿主目录内")
        return plain_directory(paths.sandbox)
    # tempfile 的默认目录探测会试写。逐个只读核验，交给 TemporaryDirectory 显式创建。
    candidates = [os.environ.get(key) for key in ("TMPDIR", "TEMP", "TMP")]
    if local := os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(local) / "Temp")
    for candidate in candidates:
        if not candidate:
            continue
        try:
            base = plain_directory(candidate)
        except (HubError, OSError):
            continue
        if not any(overlaps(base, path) for path in (*protected, paths.user_root, paths.install_root)):
            return base
    invalid("未找到与云盘和宿主目录隔离的本机临时目录")


def export_portable(root, *, force=False, dry_run=False, layouts=HOST_LAYOUTS):
    root = runtime(root)
    device, hosts, directory = _config(root, layouts)
    plan, payload = _collect(hosts, layouts)
    latest = next((m for m in _bundles(directory) if m["device_id"] == device), None)
    unchanged = latest is not None and latest["content_sha256"] == plan["content_sha256"]
    if dry_run:
        return dict(plan, exported=False, reason="dry_run", unchanged=unchanged)
    if unchanged and not force:
        try:
            with _verified_zip(directory / (latest["bundle_id"] + ".zip"), latest):
                return dict(plan, exported=False, reason="unchanged", unchanged=True)
        except (OSError, HubError):
            # 旧包损坏或已不可用，保留原件，另发新包。
            pass

    created = now()
    key = _bundle_id(device, created)
    base = _temp_base(root, directory, hosts)
    # 持有本地 ZIP 的独占写句柄直到清单发布，禁止校验后改写或替换。
    with (tempfile.TemporaryDirectory(dir=base, prefix="memhub-portable-") as temp,
          _pin(Path(temp)), open_file(Path(temp) / f"{key}.zip", create=True) as stream):
        archive = Path(temp) / f"{key}.zip"
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as package:
            for name, raw in sorted(payload.items()):
                package.writestr(name, raw)
        stream.flush()
        _check_central_directory(stream)
        manifest = dict(schema_version=PORTABLE_SCHEMA_VERSION, device_id=device, bundle_id=key,
                        created_at=created, zip_size=archive.stat().st_size, zip_sha256=_hash_file(archive),
                        content_sha256=plan["content_sha256"], skipped=plan["skipped"],
                        file_count=plan["file_count"], total_bytes=plan["total_bytes"])
        if len(compact(manifest).encode()) > _MAX_METADATA or manifest["zip_size"] > _MAX_ZIP:
            invalid("冷备清单或压缩包体积超限")
        with _pin(directory.parent):
            directory.mkdir(exist_ok=True)
            with _pin(directory):
                _copy_new(archive, directory / archive.name)
                _publish_json(directory / f"{key}.manifest.json", manifest)
    return dict(manifest, exported=True, files=plan["files"])


def _validate_members(members, layouts):
    if len(members) > MAX_FILES:
        invalid("冷备文件数量超限")
    total = 0
    paths, folders = set(), set()
    for info in members:
        # Windows ZipInfo 会把反斜杠转成斜杠，并截断 NUL，须先核对原名。
        if (info.orig_filename != info.filename or info.is_dir() or info.flag_bits & 1
                or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)
                or info.external_attr & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DIRECTORY)):
            invalid("冷备含非普通文件或不支持的条目")
        parts = _member_parts(info.filename, layouts)
        key = info.filename.casefold()
        parents = {"/".join(parts[:i]).casefold() for i in range(1, len(parts))}
        if key in paths or key in folders or parents & paths:
            invalid("冷备含重复或冲突的文件路径")
        paths.add(key)
        folders.update(parents)
        total += info.file_size
        if info.file_size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
            invalid("冷备解压体积超限")


def _check_central_directory(stream):
    # 与目录索引一样，在 ZipFile 分配条目对象前核对中央目录和条目数。
    end = zipfile._EndRecData(stream)
    if not end or end[zipfile._ECD_ENTRIES_TOTAL] > MAX_FILES or end[zipfile._ECD_SIZE] > _MAX_METADATA:
        invalid("冷备中央目录异常或超限")


def _unpack(stream, manifest, layouts):
    _check_central_directory(stream)
    payload, files = {}, []
    with zipfile.ZipFile(stream) as package:
        _validate_members(package.infolist(), layouts)
        for info in package.infolist():
            with package.open(info) as member:
                raw = member.read(MAX_FILE_BYTES + 1)
            if len(raw) != info.file_size:
                invalid("冷备成员长度异常")
            files.append(_file_record(info.filename, raw))
            payload[info.filename] = raw
    if (len(files) != manifest["file_count"] or sum(row["size"] for row in files) != manifest["total_bytes"]
            or _content_hash(files) != manifest["content_sha256"]):
        invalid("冷备文件与清单内容摘要不符")
    return payload, files


@contextmanager
def _verified_zip(path, manifest):
    expected = plain_file(path)
    # 认证、读中央目录和解包共用同一句柄，校验后不按路径重开。
    with open_file(path) as stream:
        info = verified_info(stream, expected)
        if info.st_size != manifest["zip_size"]:
            invalid("冷备 ZIP 长度与清单不符")
        digest = sha256()
        for block in iter(lambda: stream.read(1024**2), b""):
            digest.update(block)
        if digest.hexdigest() != manifest["zip_sha256"]:
            invalid("冷备 ZIP 的 SHA-256 与清单不符")
        yield stream


def _verified_payload(path, manifest, layouts):
    with _verified_zip(path, manifest) as stream:
        try:
            return _unpack(stream, manifest, layouts)
        except (zipfile.BadZipFile, zlib.error, struct.error, EOFError, ValueError, RuntimeError) as exc:
            raise HubError("INVALID_ARGUMENT", "无法读取完整冷备 ZIP") from exc


def _verify_staging(stage, payload):
    remaining = set(payload)
    pending = [stage]
    while pending:
        for path in plain_directory(pending.pop()).iterdir():
            if is_reparse_or_link(path):
                invalid("已有装配目录不能包含链接")
            if path.is_dir():
                pending.append(path)
                continue
            key = path.relative_to(stage).as_posix()
            if key not in remaining or _read_bytes(path, plain_file(path), MAX_FILE_BYTES) != payload[key]:
                invalid("装配目录已有不同内容，已保留原文件")
            remaining.remove(key)
    if remaining:
        invalid("已有装配目录不完整，已保留原文件")


def _stage(root, bundle_id, payload):
    # 校验整包后在同一隔离根展开。Windows rename 不覆盖已存在的装配目录。
    name = f"restore_{bundle_id}"
    with _pinned_dir(root, "staging") as staging:
        target = staging / name
        if is_reparse_or_link(target):
            invalid("装配目录不能重定向")
        if target.exists():
            with _pinned_dir(root, "staging", name, create=False):
                _verify_staging(target, payload)
            return target
        with tempfile.TemporaryDirectory(dir=staging, prefix="unpack-") as temp:
            work = Path(temp)
            for member, raw in payload.items():
                *parts, filename = member.split("/")
                with _pinned_dir(root, "staging", work.name, *parts) as folder:
                    with (folder / filename).open("xb") as stream:
                        stream.write(raw)
            work.rename(target)
        return target


_WINDOWS_PATH = re.compile(
    r"""["'`]([a-zA-Z]:[\\/][^"'`\r\n]*)["'`]"""
    r"""|(?<![a-zA-Z0-9_])([a-zA-Z]:[\\/][^\s"'`<>|:,;，。；、）)\]]*)""")


def _path_table(payload):
    rows = []
    for name, raw in sorted(payload.items()):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for path in sorted({a or b for a, b in _WINDOWS_PATH.findall(text)}):
            rows.append(dict(file=name, original=path, replacement=None))
    return rows


def _conflicts(hosts, payload):
    conflicts = []
    for name in sorted(payload):
        host, *parts = name.split("/")
        if host not in hosts:
            continue
        path = hosts[host]
        for part in parts:
            path /= part
            if is_reparse_or_link(path) or path.exists() and not path.is_dir():
                # 目标本身或中间目录被占用，不能穿过链接探测其下内容。
                conflicts.append(name)
                break
            if not path.exists():
                break
        else:
            conflicts.append(name)
    return conflicts


def _markdown(brief):
    lines = ["# 新机装配工单", f"冷备包 {brief['bundle_id']}", f"隔离目录 {brief['staging_dir']}", "## 执行护栏"]
    for i, rule in enumerate(brief["guardrails"], 1):
        lines.append(f"{i}. **{rule['title']}** {rule['text']}")
    lines.append("## 原样写入清单与 SHA-256")
    lines.extend(f"- {item['path']}  {item['sha256']}" for item in brief["files"])
    lines.append("## 路径与盘符替换对照表")
    lines.extend([f"- {item['file']}  {item['original']} → 待核对" for item in brief["path_table"]] or ["无"])
    lines.append("## 目标同名或路径冲突")
    lines.extend([f"- {name}" for name in brief["conflicts"]] or ["无"])
    if brief["unconfigured_hosts"]:
        lines.append("尚未配置目标目录，暂不写入 " + "、".join(brief["unconfigured_hosts"]))
    lines.extend(["## 可选精简建议（默认全部否决）", "无。"])
    return "\n\n".join(lines)


def build_restore_brief(root, *, bundle_id=None, layouts=HOST_LAYOUTS):
    root = runtime(root)
    _, hosts, directory = _config(root, layouts)
    manifest = next((m for m in _bundles(directory) if bundle_id is None or m["bundle_id"] == bundle_id), None)
    if not manifest:
        raise HubError("NOT_FOUND", "未找到匹配的有效冷备包")
    key = manifest["bundle_id"]
    payload, files = _verified_payload(directory / f"{key}.zip", manifest, layouts)
    stage = _stage(root, key, payload)
    brief = dict(bundle_id=key, staging_dir=str(stage), files=files, path_table=_path_table(payload),
                 conflicts=_conflicts(hosts, payload), guardrails=RESTORE_GUARDRAILS,
                 unconfigured_hosts=sorted({name.split("/")[0] for name in payload} - hosts.keys()))
    return dict(brief, brief_markdown=_markdown(brief))
