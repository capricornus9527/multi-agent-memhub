"""正式版检查、只读 Git 预检、桌面更新暂存与闲置版本回收。"""
from datetime import UTC, datetime, timedelta
import ctypes
from functools import cache
from hashlib import file_digest, sha256
from http.client import HTTPException
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from uuid import uuid4
from urllib import request
import zipfile
import zlib

from .config import checked_path, data_path, desktop_root, overlaps, runtime, test_host
from .coordination import save_state
from .db import SCHEMA_VERSION, file_lock
from .local_state import unique_keys
from .models import HubError, invalid
from .version import VERSION as CURRENT, CHANNEL


def _newer(tag):
    return _version(tag) > _version(CURRENT) or (tag == CURRENT and CHANNEL == "preview")


def _same_build(state):
    return state.get("current") == CURRENT and state.get("channel") == CHANNEL



REPOSITORY = "capricornus9527/multi-agent-memhub"
_API = f"https://api.github.com/repos/{REPOSITORY}/releases"
_PAGE = f"https://github.com/{REPOSITORY}/releases/tag/"
_WEEK = timedelta(days=7)


def _version(tag):
    if isinstance(tag, str) and re.fullmatch(r"v(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", tag):
        return tuple(map(int, tag[1:].split(".")))
    return ()


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _release(row):
    tag = row.get("tag_name")
    if (not _version(tag) or row.get("draft") is not False or row.get("prerelease") is not False
            or not row.get("published_at")):
        return None
    if (datetime.fromisoformat(row["published_at"]).tzinfo is None
            or row.get("html_url", _PAGE + tag).casefold() not in (_PAGE + tag, _PAGE.replace("/tag/", "/") + tag)
            or "url" in row and not re.fullmatch(re.escape(_API) + r"/[0-9]+", row["url"], flags=re.I)):
        raise ValueError
    text = row.get("body") or ""
    summary = next((s.strip() for s in text.splitlines() if s.strip()), row.get("name") or tag)

    def heading(key, fallback):
        match = re.search(r"(?m)^" + key + r"[：:][ \t]*(.+)$", text)
        return match[1].strip()[:200] if match else fallback

    def digest(name):
        assets = [a for a in row.get("assets", []) if a.get("name") == name]
        value = assets[0].get("digest") if len(assets) == 1 else None
        if isinstance(value, str) and re.fullmatch("sha256:[0-9a-f]{64}", value):
            return value[7:]
    commit = heading("候选提交", "")
    return dict(version=tag, summary=summary[:280], source_versions=heading("适用源版本", "请核对发布说明"),
                commit=commit if re.fullmatch("[0-9a-f]{40}", commit) else None,
                risk=heading("兼容风险", "跨主版本需单独迁移" if _version(tag)[0] > _version(CURRENT)[0]
                             else "升级前检查本机改动与数据兼容性"),
                package_sha256=digest("MemoBridge-portable.zip"), manifest_sha256=digest("MANIFEST.json"))


def _latest(open_http):
    # GitHub List releases。只请求固定仓库的公开元数据，分页地址不取自远端文本。
    best = None
    published = False
    for page in range(1, 11):
        req = request.Request(f"{_API}?per_page=100&page={page}", headers={
            "Accept": "application/vnd.github+json", "User-Agent": "MemoBridge",
            "X-GitHub-Api-Version": "2026-03-10"})
        with open_http(req, timeout=5) as response:
            if response.status != 200:
                raise ValueError
            data = response.read(4_194_305)
        if len(data) > 4_194_304:
            raise ValueError
        rows = json.loads(data, object_pairs_hook=unique_keys)
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError
        for row in rows:
            release = _release(row)
            if release and release["version"] == CURRENT and CHANNEL == "stable":
                published = True
            if release and _newer(release["version"]) and (not best or _version(release["version"]) > _version(best["version"])):
                best = release
        if len(rows) < 100:
            return best, published
    raise ValueError  # 无法穷尽时不声称已核实最新版本。


def _read(path):
    try:
        state = json.loads(checked_path(path).read_text("utf-8"), object_pairs_hook=unique_keys)
        if not isinstance(state, dict) or type(state.get("enabled")) is not bool:
            raise ValueError
        for name in ("last_success", "last_attempt", "deferred_until"):
            if state.get(name) and datetime.fromisoformat(state[name]).tzinfo is None:
                raise ValueError
        cached = state.get("release")
        if cached is not None and (not isinstance(cached, dict) or not _version(cached.get("version"))
                                   or not all(isinstance(cached.get(k), str) for k in ("summary", "source_versions", "risk"))):
            raise ValueError
        if not isinstance(state.get("announced", []), list) or not all(map(_version, state.get("announced", []))):
            raise ValueError
        if ("last_seen_version" in state and not _version(state["last_seen_version"])
                or type(state.get("defer_count", 0)) is not int
                or not 0 <= state.get("defer_count", 0) <= 2):
            raise ValueError
        if state.get("consent") != 2:
            state.update(enabled=False, mcp=False, announced=[], consent=2)
        return state
    except FileNotFoundError:
        return dict(enabled=True, consent=2, status="unknown")
    except (ValueError, TypeError, RecursionError) as exc:
        raise HubError("INVALID_STATE", "更新设置损坏，已保留原文件") from exc


def _report(state, at):
    status = state.get("status", "unknown") if _same_build(state) and not state.get("checking") else "unknown"
    release = state.get("release") if _same_build(state) else None
    if release and _newer(release["version"]):
        release = dict(release, url=_PAGE + release["version"])
    else:
        release = None
    deferred = bool(release and state.get("deferred") == release["version"])
    count = state.get("defer_count", 1 if state.get("deferred_until") else 0) if deferred else 0
    until = state.get("deferred_until") if deferred else None
    if not until or at >= datetime.fromisoformat(until):
        until = None
    # 渠道来自本机，是否已有同号正式 Release 只能由最近一次成功的完整枚举证明。
    published = state.get("published") if status in ("available", "current") else None
    return dict(current=CURRENT, channel=CHANNEL, published=published if type(published) is bool else None,
                mcp=state.get("mcp") is True, enabled=state["enabled"], release=release,
                status=status,
                last_attempt=state.get("last_attempt"), last_success=state.get("last_success"),
                notify=bool(release and count < 2 and until is None
                            and release["version"] not in state.get("announced", [])),
                deferred_until=until, defer_count=count, cockpit=_version(CURRENT) >= (1, 2, 0),
                welcome=_welcome(state), last_seen_version=state.get("last_seen_version"))


def _welcome(state):
    previous = _version(state.get("last_seen_version", state.get("current")))
    return CURRENT if previous and previous < _version(CURRENT) and _version(CURRENT) >= (1, 2, 0) else None


def _program_name(name):
    path = PurePosixPath(name)
    if (not path.parts or path.is_absolute() or name != path.as_posix() or ".." in path.parts
            or "\\" in name or ":" in name or path.parts[0].casefold() in (
                "data", "views", "integrations", ".venv", "manifest.json")
            or any(p.casefold() == ".git" or p.endswith((".", " ")) for p in path.parts)):
        raise ValueError
    return name


def _manifest(folder, version, *, target=False):
    path = data_path(folder, "MANIFEST.json")
    if path.stat().st_size > 8 * 1024**2:
        raise ValueError
    raw = path.read_bytes()
    manifest = json.loads(raw, object_pairs_hook=unique_keys)
    if not isinstance(manifest, dict):
        raise ValueError
    channel = manifest.get("channel")
    if (target and channel != "stable") or (not target and channel not in (None, CHANNEL)):
        raise ValueError
    files = manifest["files"]
    if manifest["version"] != version or not isinstance(files, dict) or "hub.py" not in files:
        raise ValueError
    if (len({_program_name(name).casefold() for name in files}) != len(files)
            or not all(re.fullmatch("[0-9a-f]{64}", digest) for digest in files.values())):
        raise ValueError
    return files, sha256(raw).hexdigest()


def _checksum(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _archive(paths, target, release, report):
    folder = checked_path(paths.external(target))
    root = paths.install_root
    if overlaps(folder, root) or overlaps(folder, paths.user_root) or not folder.is_dir():
        invalid("候选目录须独立于程序和用户目录")
    old, _ = _manifest(root, CURRENT)
    new, digest = _manifest(folder, report["version"], target=True)
    expected = release.get("manifest_sha256")
    if expected and digest != expected:
        report["blockers"].append("manifest_checksum")
    def fail(error):
        raise error

    present = set()
    for parent, dirs, files in folder.walk(on_error=fail):
        for name in dirs:
            checked_path(parent / name)
        present.update((parent / name).relative_to(folder).as_posix() for name in files)
    if (present != new.keys() | {"MANIFEST.json"}
            or any(_checksum(data_path(folder, name)) != value for name, value in new.items())):
        report["blockers"].append("checksum")
    report["source_verified"] = bool(digest == expected and not report["blockers"])
    # 旧清单之外的个人文件即使与新版不重名，也须交由本人核对。
    for parent, dirs, files in root.walk(on_error=fail):
        for name in dirs:
            checked_path(parent / name)
        for name in files:
            relative = (parent / name).relative_to(root).as_posix()
            if relative != "MANIFEST.json" and relative not in old:
                report["conflicts"].append(relative)
    for name in sorted(old.keys() | new.keys()):
        local = data_path(root, name)
        if name not in old:
            report["conflicts" if local.exists() else "add"].append(name)
        elif not local.is_file() or _checksum(local) != old[name]:
            report["conflicts"].append(name)
        elif name not in new:
            # 本机旧清单没有独立的发布摘要，不能据此建议移除个人文件。
            report["keep_local"].append(name)
        elif new[name] != old[name]:
            report["replace"].append(name)


def _git(root, *args, optional=False):
    # 不刷新索引、不联网补取对象、不使用宿主凭据。仓库地址只在本机比对。
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_OPTIONAL_LOCKS="0",
               GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="")
    result = subprocess.run(["git", "--git-dir=.git", "--work-tree=.", "-c", "core.fsmonitor=false", *args],
                            cwd=root, env=env, capture_output=True, timeout=10)
    if result.returncode and not (optional and result.returncode == 1):
        raise ValueError
    return result.stdout.decode("utf-8").rstrip("\r\n")


def _checkout(root, release, report):
    remote = _git(root, "config", "--local", "--get-all", "remote.origin.url", optional=True)
    if not re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                        + re.escape(REPOSITORY) + r"(?:\.git)?/?", remote, flags=re.I):
        report["blockers"].append("unknown_origin")
    head = _git(root, "rev-parse", "--verify", "HEAD")
    branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", optional=True)
    report.update(head=head, branch=branch)
    if branch != "main":
        report["blockers"].append("personal_branch")
    changes = _git(root, "status", "--porcelain=v1", "--no-renames", "--untracked-files=no", "-z")
    report["conflicts"].extend(row[3:] for row in changes.split("\0") if row)
    # assume-unchanged 与稀疏工作树可能隐藏改动；不改索引标记，交给用户核对。
    flags = _git(root, "ls-files", "-v", "-z")
    report["conflicts"].extend(row[2:] for row in flags.split("\0") if row and (row[0].islower() or row[0] == "S"))
    commit = _git(root, "rev-parse", "--verify", "--quiet", "refs/tags/" + report["version"] + "^{commit}",
                  optional=True)
    if not commit:
        report["blockers"].append("missing_local_tag")
        return
    base = _git(root, "merge-base", head, commit, optional=True)
    report.update(base=base, target_commit=commit, fast_forward=base == head)
    if base != head:
        report["blockers"].append("diverged")
    if release.get("commit") and release["commit"] != commit:
        report["blockers"].append("commit_mismatch")
    report["source_verified"] = release.get("commit") == commit and "unknown_origin" not in report["blockers"]
    # 直接检查新增路径，包括被忽略、因而 git status 不会列出的本地文件。
    files = _git(root, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--raw", "-z", head, commit, "--")
    entries = iter(files.rstrip("\0").split("\0")) if files else iter(())
    for metadata in entries:
        _, mode, _, _, change = metadata.split()
        name = _program_name(next(entries, ""))
        path = data_path(root, name)
        if mode not in ("100644", "100755", "000000"):
            report["blockers"].append("unsafe_entry")
        elif change == "A" and path.exists():
            report["conflicts"].append(name)
        elif change not in ("A", "D", "M"):
            report["blockers"].append("manual_merge")
        elif name not in report["conflicts"]:
            report[{"A": "add", "D": "remove", "M": "replace"}[change]].append(name)


def _preflight(paths, version, target, state):
    if not _newer(version):
        invalid("预检需要更高的正式版本号，例如 v1.2.3")
    root = checked_path(paths.install_root)
    report = dict(current=CURRENT, version=version, mode="git" if target is None else "archive",
                  blockers=[], conflicts=[], add=[], replace=[], remove=[], keep_local=[], source_verified=False)
    release = state.get("release") or {}
    if state.get("checking") or state.get("status") != "available" or not _same_build(state) or release.get("version") != version:
        release = {}
    if _version(version)[0] != _version(CURRENT)[0]:
        report["blockers"].append("major_migration")
    for name in ("integrations/codex.toml", "integrations/antigravity.json", "integrations/platforms.json"):
        if data_path(root, name).exists():
            report["conflicts"].append(name)
    try:
        git = data_path(root, ".git")
        if target is None and git.is_dir():
            _checkout(root, release, report)
        elif target is not None and not git.exists():
            _archive(paths, target, release, report)
        else:
            report["blockers"].append("installation_type")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RecursionError, HubError):
        report["blockers"].append("inspection_failed")
    if report["conflicts"]:
        report["blockers"].append("local_changes")
        report["conflicts"] = sorted(set(report["conflicts"]))
    sources = re.split(r"[,，、\s]+", release.get("source_versions", ""))
    supported = CURRENT in sources and all(map(_version, sources))
    if report["blockers"]:
        report.update(status="blocked", message="存在本机改动、冲突或无法验证的文件，请保留原件并人工比较")
    elif report["mode"] == "archive" and report["replace"]:
        report.update(status="review", message="旧清单仅来自本机，请保留原目录并人工核对同名文件差异")
    elif report["keep_local"]:
        report.update(status="review", message="请保留仅本机旧清单列出的文件，核对来源后另行决定")
    elif not report["source_verified"] or not supported:
        report.update(status="review", message="仍须核对正式发布的来源、校验值与适用版本")
    else:
        report.update(status="checked", message="已核对本机文件与正式版依据，未下载或执行更新")
    if target is None:
        if "unknown_origin" in report["blockers"]:
            report["guidance"] = "先核对 origin 是否为忆桥官方仓库。来源不明时请保留现有分支，暂停合并。"
        elif "missing_local_tag" in report["blockers"]:
            report["guidance"] = f"本机尚无 {version}，请核对来源后手动运行 git fetch origin tag {version}，再做预检。"
        elif report["status"] == "checked":
            report["guidance"] = f"可在干净的 main 分支安全快进。确认工作区未变后运行 git merge --ff-only {report['target_commit']}。"
        elif report["blockers"]:
            report["guidance"] = "请保留本地改动，在独立分支上核对发布提交、手动合并和解决冲突。验证通过后再合回原分支，勿强制覆盖。"
        else:
            report["guidance"] = "提交关系允许快进。请先核对发布说明中的提交和适用版本，确认无误后再用 git merge --ff-only。"
    return report


def run(paths, action="status", *, version=None, target=None, confirm=False, at=None, opener=None):
    paths = runtime(paths)
    isolated = paths.isolated or test_host() is not None
    if at is not None and (not isolated or not isinstance(at, datetime) or at.tzinfo is None):
        invalid("仅隔离测试可指定带时区的时钟")
    at = (at or datetime.now(UTC)).astimezone(UTC)
    path = data_path(paths.user_root, "updates", "state.json")
    state = _read(path)
    mode = ("desktop" if desktop_root(paths.install_root) else
            "git" if (paths.install_root / ".git").is_dir() else "archive")
    def report():
        return dict(_report(state, at), mode=mode)
    if action == "preflight":
        return _preflight(paths, version, target, state)
    automatic = action in ("auto", "mcp_auto")
    key = "mcp" if action.startswith("mcp_") else "enabled"
    if action == "status" or automatic and state.get(key) is not True:
        return report()
    if action not in ("enable", "disable", "mcp_enable", "mcp_disable", "mcp_auto",
                      "shown", "defer", "welcome_seen", "check", "auto"):
        invalid("未知版本检查动作")
    if action in ("enable", "mcp_enable", "defer") and confirm is not True:
        invalid("启用或暂缓检查须明确确认")
    path.parent.mkdir(parents=True, exist_ok=True)
    if automatic or action == "check":
        # 跨连接串行联网，设置和可见回执只持有短锁。退出释放网络锁。
        with file_lock(path.with_suffix(".network.lock")):
            with file_lock(path.with_suffix(".lock")):
                state = _read(path)
                previous = state.get("last_attempt")
                interval = _WEEK if action == "mcp_auto" else timedelta(days=1)
                failures = state.get("failures", 0)
                if action == "auto" and type(failures) is int and failures > 0:
                    interval = min(interval, timedelta(hours=2 ** min(5, failures - 1)))
                if automatic and (state.get(key) is not True or
                                  previous and at < datetime.fromisoformat(previous) + interval):
                    return report()
                token = uuid4().hex
                state.update(checking=token, requester=key if automatic else "manual")
                save_state(path, state)
            result = dict(current=CURRENT, channel=CHANNEL, status="unknown", last_attempt=at.isoformat(),
                          release=state.get("release") if _same_build(state) else None)
            try:
                if isolated and opener is None:
                    raise OSError
                release, published = _latest(opener if isolated else request.build_opener(_NoRedirect()).open)
                result.update(release=release, published=published, status="available" if release else "current",
                              failures=0, last_success=at.isoformat())
            except (OSError, HTTPException, ValueError, TypeError, AttributeError, RecursionError):
                result.update(failures=min(6, failures + 1) if type(failures) is int else 1)
            with file_lock(path.with_suffix(".lock")):
                state = _read(path)
                if state.get("checking") == token:
                    state.pop("checking")
                    state.pop("requester", None)
                    if _version(state.get("current")):
                        state.setdefault("last_seen_version", state["current"])
                    state.update(result)
                    save_state(path, state)
                return report()

    with file_lock(path.with_suffix(".lock")):
        state = _read(path)
        if action in ("enable", "disable", "mcp_enable", "mcp_disable"):
            state[key] = action.endswith("enable")
            if not state[key] and state.get("requester") == key:
                state.pop("checking", None)
                state.pop("requester", None)
        elif action == "shown":
            if _report(state, at)["notify"] and version == state["release"]["version"]:
                state.setdefault("announced", []).append(version)
            else:
                return dict(report(), claimed=False)
        elif action == "defer":
            if not _version(version) or version != (state.get("release") or {}).get("version"):
                invalid("仅能暂缓当前已核实的新版")
            current = report()
            count = current["defer_count"]
            if not count:
                state.update(deferred=version, defer_count=1, deferred_until=(at + _WEEK).isoformat(),
                             announced=[v for v in state.get("announced", []) if v != version])
            elif not current["deferred_until"]:
                state.update(defer_count=2, deferred_until=None)
        elif action == "welcome_seen":
            claimed = _welcome(state)
            if state.get("last_seen_version") != CURRENT:
                state["last_seen_version"] = CURRENT
                save_state(path, state)
            return dict(report(), welcomed=claimed)
        save_state(path, state)
        return dict(report(), claimed=True) if action == "shown" else report()


_PACKAGE = "MemoBridge-portable.zip"
_DOWNLOAD = f"https://github.com/{REPOSITORY}/releases/download/"
_ASSET_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com",
                "github-releases.githubusercontent.com"}
_ENTRIES = {"MemoBridge.exe", "MemoBridgeMcp.exe", "MemoBridgeUpdater.exe", "active.json"}
_REQUIRED = {"MemoBridgeWindow.exe", "runtime/python.exe", "hub.py"}
_MAX_DOWNLOAD = 256 * 1024**2
_MAX_EXPANDED = 768 * 1024**2


def _download(url, destination, expected, loopback, progress):
    """手动处理每一跳，拒绝将校验交给已完成重定向的响应对象。"""
    handlers = [_NoRedirect()]
    if loopback:
        handlers.append(request.ProxyHandler({}))
    http = request.build_opener(*handlers)
    deadline = monotonic() + 120
    for _ in range(5):
        parsed = urlsplit(url)
        if loopback:
            allowed = parsed.scheme == "http" and parsed.netloc == loopback
        else:
            allowed = (parsed.scheme == "https" and (parsed.netloc in _ASSET_HOSTS or
                       parsed.netloc == "github.com" and url.startswith(_DOWNLOAD)))
        if not allowed or "\\" in url or parsed.fragment or monotonic() >= deadline:
            raise ValueError("不允许的下载地址或超时")
        try:
            response = http.open(request.Request(url, headers={"User-Agent": "MemoBridge"}), timeout=10)
        except HTTPError as exc:
            with exc:
                if exc.code not in (301, 302, 303, 307, 308) or not exc.headers.get("Location"):
                    raise ValueError("下载请求失败") from exc
                url = urljoin(url, exc.headers["Location"])
            continue
        with response:
            size = int(response.headers.get("Content-Length", "0"))
            if response.status != 200 or not 0 <= size <= _MAX_DOWNLOAD or monotonic() >= deadline:
                raise ValueError("下载大小异常")
            digest, count = sha256(), 0
            with destination.open("xb") as output:
                while chunk := response.read1(256 * 1024):
                    count += len(chunk)
                    if count > _MAX_DOWNLOAD or monotonic() >= deadline:
                        raise ValueError("下载超时或超过大小限制")
                    output.write(chunk)
                    digest.update(chunk)
            progress("verify")
            if (size and count != size) or digest.hexdigest() != expected:
                raise ValueError("更新包 SHA-256 不匹配")
            return
    raise ValueError("重定向过多")


def _compatible(doc, version):
    if not isinstance(doc, dict) or doc.get("version") != version or doc.get("channel") != "stable":
        raise ValueError("清单与发布版本不一致")
    lo, hi = doc.get("data_schema_min"), doc.get("data_schema_max")
    if (type(lo) is not int or type(hi) is not int or not lo <= SCHEMA_VERSION <= hi
            or doc.get("requires_exclusive_upgrade") is not False):
        raise HubError("SCHEMA_MISMATCH", "数据结构不兼容或需要独占升级，请按发布说明手动迁移。")
    files = doc.get("files")
    if not isinstance(files, dict) or not all(isinstance(h, str) and re.fullmatch("[0-9a-f]{64}", h)
                                              for h in files.values()):
        raise ValueError("文件摘要缺失")
    return files


def _member(info):
    name = info.filename
    if name != "MANIFEST.json":
        _program_name(name)
    mode = stat.S_IFMT(info.external_attr >> 16)
    if (info.orig_filename != name or len(name) > 200 or info.flag_bits & 1
            or any(Path(p).is_reserved() for p in PurePosixPath(name).parts)
            or re.search(r'[\x00-\x1f<>"|?*]', name) or mode not in (0, stat.S_IFREG)
            or info.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            or info.file_size > min(128 * 1024**2, 250 * max(1, info.compress_size))):
        raise ValueError("压缩成员不安全")
    return name


def _unpack(package, work, version, expected):
    prefix = f"versions/{version}/"
    with zipfile.ZipFile(package) as archive:
        items = archive.infolist()
        if (len(items) > 12000 or sum(info.file_size for info in items) > _MAX_EXPANDED
                or len({i.filename.casefold() for i in items}) != len(items)):
            raise ValueError("更新包重复或异常膨胀")
        for info in items:
            name = _member(info)
            if name == "MANIFEST.json":
                if info.file_size > 8 * 1024**2:
                    raise ValueError("清单过大")
                continue
            if name.startswith(prefix):
                relative = name[len(prefix):]
                if relative != "MANIFEST.json":
                    _program_name(relative)
            elif name not in _ENTRIES:
                raise ValueError("未知的更新包成员")
        raw = archive.read("MANIFEST.json")
        if sha256(raw).hexdigest() != expected:
            raise ValueError("清单 SHA-256 不匹配")
        files = _compatible(json.loads(raw, object_pairs_hook=unique_keys), version)
        if (set(archive.namelist()) != files.keys() | {"MANIFEST.json"} or not _ENTRIES <= files.keys()
                or archive.getinfo(prefix + "MANIFEST.json").file_size > 8 * 1024**2
                or archive.getinfo("active.json").file_size > 4096
                or json.loads(archive.read("active.json"), object_pairs_hook=unique_keys)
                != {"active": version, "previous": None}):
            raise ValueError("包内容与清单不一致")
        inner = archive.read(prefix + "MANIFEST.json")
        hashes = _compatible(json.loads(inner, object_pairs_hook=unique_keys), version)
        if (not _REQUIRED <= hashes.keys() or hashes != {n[len(prefix):]: h for n, h in files.items()
                if n.startswith(prefix) and n != prefix + "MANIFEST.json"}):
            raise ValueError("版本清单不完整")
        # 只把当前版本写入刚创建的目录，稳定入口也须核对摘要，但不覆盖正在运行的程序。
        for name, digest in files.items():
            content = archive.read(name)
            if sha256(content).hexdigest() != digest:
                raise ValueError("程序文件摘要不匹配")
            if name.startswith(prefix):
                target = work / name
                target.parent.mkdir(exist_ok=True, parents=True)
                if target.parent.resolve() != target.parent:
                    raise ValueError("暂存目录重定向")
                with target.open("xb") as output:
                    output.write(content)
    return dict(stage=str(work / "versions" / version), version=version, digest=sha256(inner).hexdigest())


def stage_update(paths, version, *, test_origin=None, progress=lambda phase: None):
    paths = runtime(paths)
    base = desktop_root(paths.install_root)
    report = run(paths)
    release = report.get("release") or {}
    if (not base or report["status"] != "available" or release.get("version") != version
            or not _newer(version) or _version(version)[0] != _version(CURRENT)[0]
            or not all(isinstance(release.get(key), str) and re.fullmatch("[0-9a-f]{64}", release[key])
                       for key in ("package_sha256", "manifest_sha256"))):
        invalid("请先检查更新并确认正式版、适用版本与两个发布摘要。")
    loopback = None
    url = _DOWNLOAD + version + "/" + _PACKAGE
    if paths.isolated or test_host() is not None:
        if not (paths.isolated and base.is_relative_to(paths.sandbox)
                and re.fullmatch("http://127[.]0[.]0[.]1:[0-9]{1,5}", test_origin or "")):
            invalid("隔离下载仅允许本机回环服务")
        loopback = urlsplit(test_origin).netloc
        url = test_origin + "/" + _PACKAGE
    elif test_origin is not None:
        invalid("正式下载不接受自定义来源")
    work = data_path(base, "staging", uuid4().hex)
    work.mkdir(parents=True)
    package = work / _PACKAGE
    success = False
    try:
        progress("download")
        _download(url, package, release["package_sha256"], loopback, progress)
        result = _unpack(package, work, version, release["manifest_sha256"])
        package.unlink()
        success = True
        return result
    except (OSError, HTTPException, ValueError, KeyError, TypeError, RecursionError,
            RuntimeError, zipfile.BadZipFile, zlib.error) as exc:
        raise HubError("IO_ERROR", "下载或校验更新失败，未更改当前版本。请检查网络和发布摘要。") from exc
    finally:
        if not success:
            shutil.rmtree(work, ignore_errors=True)


@cache
def _file_api():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                       ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    create.restype = ctypes.c_void_p
    return kernel


def _busy(path, *, directory=False):
    """以零共享探测文件句柄和映射的可执行映像，绝不修改文件。"""
    kernel = _file_api()
    create = kernel.CreateFileW
    handle = create(str(path), 0x10000 if directory else 0xC0010000, 0, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        return True
    kernel.CloseHandle(ctypes.c_void_p(handle))
    return False


def _idle_install(folder):
    """只有完整、未改动且无人使用的发行目录才可删除。"""
    manifest = data_path(folder, "MANIFEST.json")
    if manifest.stat().st_size > 8 * 1024**2:
        return False
    hashes = _compatible(json.loads(manifest.read_bytes(), object_pairs_hook=unique_keys), folder.name)
    if not _REQUIRED <= hashes.keys():
        return False
    def fail(error):
        raise error
    seen = set()
    for parent, dirs, files in folder.walk(on_error=fail):
        if _busy(parent, directory=True):
            raise PermissionError
        for name in dirs + files:
            path = parent / name
            info = path.lstat()
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return False
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return False
            if _busy(path):
                raise PermissionError
            relative = path.relative_to(folder).as_posix()
            if relative != "MANIFEST.json":
                if relative not in hashes or hashes[relative] != _checksum(path):
                    return False
                seen.add(relative)
    return seen == hashes.keys()


def cleanup_versions(paths):
    paths = runtime(paths)
    result = dict(busy=False, removed=[], message="")
    base = desktop_root(paths.install_root)
    if not base or overlaps(base, paths.user_root) or paths.isolated and not base.is_relative_to(paths.sandbox):
        return result
    try:
        # 与独立安装器/更新器的 FileShare.None 互斥，切换中直接等下次巡检。
        with file_lock(base / ".update.lock", timeout=0):
            pointer = json.loads(data_path(base, "active.json").read_bytes(), object_pairs_hook=unique_keys)
            if (not isinstance(pointer, dict) or "previous" not in pointer
                    or pointer.get("pending_health", False) is not False):
                return result
            active, previous = pointer.get("active"), pointer["previous"]
            if (not _version(active) or paths.install_root.name != active
                    or previous is not None and not _version(previous)):
                return result
            for folder in data_path(base, "versions").iterdir():
                if not _version(folder.name) or _version(folder.name) >= _version(active):
                    continue
                try:
                    if not checked_path(folder).is_dir():
                        continue
                    python = data_path(folder, "runtime/python.exe")
                    if python.is_file() and _busy(python):
                        result["busy"] = True
                        continue
                    if folder.name == previous or not _idle_install(folder):
                        continue
                    shutil.rmtree(folder)
                    result["removed"].append(folder.name)
                except PermissionError:
                    result["busy"] = True
                except (OSError, ValueError, HubError, TypeError, RecursionError):
                    continue
    except (OSError, ValueError, HubError, RecursionError):
        pass
    if result["busy"]:
        result["message"] = "检测到仍有宿主运行旧版 MCP，重启对应客户端即可生效"
    return result
