"""正式版检查、只读 Git 预检、桌面更新暂存与闲置版本回收。"""
from concurrent.futures import Future, wait
from contextlib import suppress
from datetime import UTC, datetime, timedelta
import ctypes
from ctypes import wintypes
from functools import cache, partial
from hashlib import file_digest, sha256
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import stat
import subprocess
from threading import Lock, Thread, Timer
from time import monotonic, sleep
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from uuid import uuid4
from urllib import request
import zipfile
import zlib

from .config import checked_path, data_path, desktop_root, ensure_pet_importable, overlaps, pet_installed, runtime, test_host
from .coordination import check_schema, save_state
from .db import file_lock
from .local_state import unique_keys
from .models import HubError, invalid
from .version import VERSION as CURRENT, CHANNEL


def semantic_manifest(doc):
    """独立路线 B 清单，仅校验元数据，不授予加载或下载权限。"""
    fields = {"component_version", "backend", "model_id", "model_revision", "model_sha256",
              "tokenizer_sha256", "runtime_sha256", "dimension", "pooling", "normalization",
              "distance_metric", "projection_version", "minimum_core_version", "license_manifest"}
    if (type(doc) is not dict or doc.keys() != fields
            or any(not isinstance(doc[k], str) or not 0 < len(doc[k]) <= 256
                   or doc[k].strip() != doc[k] or not doc[k].isprintable() for k in fields - {"dimension"})
            or type(doc["dimension"]) is not int or not 1 <= doc["dimension"] <= 65536
            or not _version(doc["component_version"])
            or not () < _version(doc["minimum_core_version"]) <= _version(CURRENT)
            or not re.fullmatch(r"[A-Za-z0-9_-]+", doc["backend"])
            or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)?", doc["model_id"])
            or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", doc["model_revision"])
            or any(not re.fullmatch("[0-9a-f]{64}", doc[k]) for k in fields if k.endswith("_sha256"))
            or doc["pooling"] != "cls" or doc["normalization"] != "l2"
            or doc["distance_metric"] not in ("cosine", "dot", "l2")
            or not re.fullmatch(r"[A-Za-z0-9_-]+\.json", doc["license_manifest"])
            or any(part.endswith(".") or Path(part).is_reserved()
                   for part in (*doc["model_id"].split("/"), doc["backend"], doc["license_manifest"]))):
        raise ValueError("语义组件元数据无效或与当前核心不兼容")
    return doc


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


def _published(row, tag):
    if (row.get("draft") is not False or row.get("prerelease") is not False
            or not row.get("published_at")):
        return False
    if (datetime.fromisoformat(row["published_at"]).tzinfo is None
            or row.get("html_url", _PAGE + tag).casefold() not in (_PAGE + tag, _PAGE.replace("/tag/", "/") + tag)
            or "url" in row and not re.fullmatch(re.escape(_API) + r"/[0-9]+", row["url"], flags=re.I)):
        raise ValueError
    return True


def _release(row):
    tag = row.get("tag_name")
    if (not _version(tag) or not _published(row, tag)
            or sum(a.get("name") == "MemoBridge-portable.zip" for a in row.get("assets") or []) != 1):
        return None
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
    return dict(version=tag, body=text, summary=summary[:280], source_versions=heading("适用源版本", "请核对发布说明"),
                commit=commit if re.fullmatch("[0-9a-f]{40}", commit) else None,
                risk=heading("兼容风险", "跨主版本需单独迁移" if _version(tag)[0] > _version(CURRENT)[0]
                             else "升级前检查本机改动与数据兼容性"),
                package_sha256=digest("MemoBridge-portable.zip"), manifest_sha256=digest("MANIFEST.json"))


_PAGE_LIMIT_MESSAGE = "已达到核心与桌宠共用的发布列表分页上限（10 页，1000 条），未能核实更早的发布。"


def _release_rows(open_http):
    # GitHub List releases。只请求固定仓库的公开元数据，分页地址不取自远端文本。
    for page in range(1, 11):
        req = request.Request(f"{_API}?per_page=100&page={page}", headers={
            "Accept": "application/vnd.github+json", "User-Agent": "MemoBridge",
            "X-GitHub-Api-Version": "2026-03-10"})
        with open_http(req, timeout=5) as response:
            if response.status != 200:
                raise ValueError
            data = response.read(4_194_305)
            link = getattr(response, "headers", {}).get("Link", "")
        if len(data) > 4_194_304:
            raise ValueError
        rows = json.loads(data, object_pairs_hook=unique_keys)
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError
        yield from rows
        if len(rows) < 100:
            return
    # 满页仅在 GitHub 明确给出末页关系时视为完整。绝不请求响应头中的地址。
    if 'rel="prev"' not in link or 'rel="next"' in link:
        raise HubError("UPDATE_PAGE_LIMIT", _PAGE_LIMIT_MESSAGE)


def _latest(open_http):
    best = current = None
    for row in _release_rows(open_http):
        release = _release(row)
        if not release:
            continue
        if release["version"] == CURRENT and CHANNEL == "stable":
            current = release
        if _newer(release["version"]) and (not best or _version(release["version"]) > _version(best["version"])):
            best = release
    return best, current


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


def _report(state, at, previous=None):
    status = state.get("status", "unknown") if _same_build(state) and not state.get("checking") else "unknown"
    release = state.get("release") if _same_build(state) else None
    if release and _newer(release["version"]):
        tag = release["version"]
        release = dict(release, url=_PAGE + tag, release_url=_PAGE + tag,
                       asset_url=_DOWNLOAD + tag + "/" + _PACKAGE, body=release.get("body", ""))
    else:
        release = None
    deferred = bool(release and state.get("deferred") == release["version"])
    skipped = bool(release and state.get("skipped") == release["version"])
    count = state.get("defer_count", 1 if state.get("deferred_until") else 0) if deferred else 0
    until = state.get("deferred_until") if deferred else None
    if not until or at >= datetime.fromisoformat(until):
        until = None
    # 渠道来自本机，是否已有同号正式 Release 只能由最近一次成功的完整枚举证明。
    published = state.get("published") if status in ("available", "current") else None
    limited = status == "unknown" and _same_build(state) and not state.get("checking") and state.get("page_limit")
    return dict(current=CURRENT, channel=CHANNEL, published=published if type(published) is bool else None,
                mcp=state.get("mcp") is True, enabled=state["enabled"], release=release,
                status=status, check_error=(dict(code="UPDATE_PAGE_LIMIT", message=_PAGE_LIMIT_MESSAGE)
                                            if limited else None),
                last_attempt=state.get("last_attempt"), last_success=state.get("last_success"),
                notify=bool(release and not skipped and count < 2 and until is None
                            and release["version"] not in state.get("announced", [])),
                deferred_until=until, defer_count=count, skipped=skipped, cockpit=_version(CURRENT) >= (1, 2, 0),
                welcome=_welcome(state, previous), last_seen_version=state.get("last_seen_version"))


def _welcome(state, previous=None):
    previous = _version(state.get("last_seen_version", state.get("current", previous)))
    return CURRENT if previous and previous < _version(CURRENT) and _version(CURRENT) >= (1, 2, 0) else None


def _previous_version(base, install):
    if base is None or install.name != CURRENT:
        return None
    try:
        path = data_path(base, "active.json")
        with path.open("rb") as source:
            raw = source.read(4097)
        pointer = json.loads(raw, object_pairs_hook=unique_keys) if len(raw) <= 4096 else {}
        if isinstance(pointer, dict) and pointer.get("active") == CURRENT:
            return pointer.get("previous")
    except (HubError, OSError, ValueError, RecursionError):
        pass
    return None


def _current_notes(paths, state):
    try:
        path = data_path(paths.install_root, "docs", "V1-NOTES.md")
        with path.open(encoding="utf-8") as source:
            text = source.read(256 * 1024 + 1)
        if len(text) <= 256 * 1024:
            heading = re.search(r"^##? .*?\b" + re.escape(CURRENT) + r"(?![\w.]).*$", text, re.I | re.M)
            if heading:
                if heading[0].startswith("# "):
                    return text
                following = text[heading.end():]
                return heading[0] + re.split(r"(?m)^#{1,2} ", following, maxsplit=1)[0].rstrip()
    except (HubError, OSError, UnicodeError):
        pass
    for release in (state.get("current_release"), state.get("release")):
        if isinstance(release, dict) and release.get("version") == CURRENT and isinstance(release.get("body"), str):
            return release["body"]
    return ""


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
    # 新候选必须完整声明目标库版本。旧的本机源码清单可能没有兼容字段。
    check_schema(manifest, package=target)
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
    except HubError as exc:
        if exc.code == "SCHEMA_MISMATCH":
            report["blockers"].append("schema_mismatch")
            report.update(status="blocked", message=exc.message)
            return report
        report["blockers"].append("inspection_failed")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RecursionError):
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
    base = desktop_root(paths.install_root)
    prior_version = _previous_version(base, paths.install_root)
    mode = ("desktop" if base else
            "git" if (paths.install_root / ".git").is_dir() else "archive")
    def report():
        result = _report(state, at, prior_version)
        notes = _current_notes(paths, state)
        return dict(result, mode=mode, current_notes=notes, welcome_notes=notes if result["welcome"] else "")
    if action == "preflight":
        return _preflight(paths, version, target, state)
    automatic = action in ("auto", "mcp_auto")
    key = "mcp" if action.startswith("mcp_") else "enabled"
    if action == "status" or automatic and state.get(key) is not True:
        return report()
    if action not in ("enable", "disable", "mcp_enable", "mcp_disable", "mcp_auto",
                      "shown", "defer", "skip", "welcome_seen", "check", "auto"):
        invalid("未知版本检查动作")
    if action in ("enable", "mcp_enable", "defer", "skip") and confirm is not True:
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
            result = dict(current=CURRENT, channel=CHANNEL, status="unknown", page_limit=False, last_attempt=at.isoformat(),
                          release=state.get("release") if _same_build(state) else None)
            try:
                if isolated and opener is None:
                    raise OSError
                release, current = _latest(opener if isolated else request.build_opener(_NoRedirect()).open)
                result.update(release=release, published=current is not None, status="available" if release else "current",
                              failures=0, last_success=at.isoformat())
                if current:
                    result["current_release"] = dict(version=CURRENT, body=current["body"])
            except HubError as exc:
                if exc.code != "UPDATE_PAGE_LIMIT":
                    raise
                result.update(page_limit=True, failures=0)
            except (OSError, HTTPException, ValueError, TypeError, AttributeError, RecursionError):
                result.update(failures=min(6, failures + 1) if type(failures) is int else 1)
            with file_lock(path.with_suffix(".lock")):
                state = _read(path)
                if state.get("checking") == token:
                    state.pop("checking")
                    state.pop("requester", None)
                    seen = state.get("current") if _version(state.get("current")) else prior_version
                    if _version(seen):
                        state.setdefault("last_seen_version", seen)
                    cached = state.get("release") or {}
                    if cached.get("version") == CURRENT and isinstance(cached.get("body"), str):
                        result.setdefault("current_release", dict(version=CURRENT, body=cached["body"]))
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
        elif action == "skip":
            release = report()["release"]
            if not release or version != release["version"]:
                invalid("仅能跳过当前发现的新版")
            state["skipped"] = version
            if state.get("deferred") == version:
                for field in ("deferred", "defer_count", "deferred_until"):
                    state.pop(field, None)
        elif action == "welcome_seen":
            claimed = _welcome(state, prior_version)
            if state.get("last_seen_version") != CURRENT:
                state["last_seen_version"] = CURRENT
                save_state(path, state)
            return dict(report(), welcomed=claimed, welcome_notes=_current_notes(paths, state) if claimed else "")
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
_BLOCK = 256 * 1024
_READ_TIMEOUT = 30
_DOWNLOAD_LIMIT = 1800
_ATTEMPTS = 5


class _TransferError(HubError):
    def __init__(self, code, message, *, retry=False):
        super().__init__(code, message)
        self.retry = retry


def progress_state():
    return dict(downloaded_bytes=0, total_bytes=None, percent=None, speed_bps=0,
                stage=None, error_detail=None, asset_url=None, release_url=None)


class _DownloadDeadline:
    def __init__(self, deadline):
        self.deadline = deadline
        self.expired = False
        self.closed = False
        self.socket = None
        self.lock = Lock()
        self.timer = Timer(max(0, deadline - monotonic()), self._expire)
        self.timer.daemon = True

    def __enter__(self):
        self.timer.start()
        return self

    def __exit__(self, *exc):
        self.timer.cancel()
        with self.lock:
            self.closed = True
            if self.socket is not None:
                self.socket.close()
                self.socket = None

    def _expire(self):
        with self.lock:
            if not self.closed:
                self.expired = True
                if self.socket is not None:
                    with suppress(OSError):
                        self.socket.shutdown(socket.SHUT_RDWR)

    def remaining(self):
        remaining = self.deadline - monotonic()
        if self.expired or remaining <= 0:
            raise TimeoutError
        return remaining

    def connection(self, factory, *args, **kwargs):
        conn = factory(*args, **kwargs)
        connect = conn._create_connection

        def track(*args, **kwargs):
            sock = connect(*args, **kwargs)
            try:
                with self.lock:
                    self.remaining()
                    if self.closed:
                        raise TimeoutError
                    # TLS 会接管原句柄，HTTP 响应也可能通过 makefile 持有连接。
                    # 复制句柄后，shutdown 仍作用于同一底层连接。
                    if self.socket is not None:
                        self.socket.close()
                    self.socket = sock.dup()
                return sock
            except BaseException:
                sock.close()
                raise

        conn._create_connection = track
        return conn

    def open(self, http, req):
        timeout = min(_READ_TIMEOUT, self.remaining())
        reply = Future()

        def read_headers():
            try:
                response = http.open(req, timeout=timeout)
            except Exception as exc:
                reply.set_exception(exc)
            else:
                reply.set_result(response)

        def discard(completed):
            try:
                completed.result().close()
            except HTTPError as exc:
                exc.close()
            except Exception:
                pass

        # 系统 DNS 解析没有可供关闭的 socket。等待线程只负责联网，超时后不持有下载锁。
        Thread(target=read_headers, name="MemoBridge-update-headers", daemon=True).start()
        if not wait((reply,), timeout=max(0, self.deadline - monotonic())).done:
            self._expire()
            reply.add_done_callback(discard)
            raise TimeoutError
        return reply.result()


class _DownloadHTTP(request.HTTPHandler):
    def __init__(self, watch):
        super().__init__()
        self.connection = partial(watch.connection, HTTPConnection)

    def http_open(self, req):
        return self.do_open(self.connection, req)


class _DownloadHTTPS(request.HTTPSHandler):
    def __init__(self, watch):
        super().__init__()
        self.connection = partial(watch.connection, HTTPSConnection)

    def https_open(self, req):
        return self.do_open(self.connection, req, context=self._context)


def _open_asset(http, url, headers, loopback, watch, download_prefix=_DOWNLOAD):
    # 每次重试从发布页地址出发，重新取得可能已过期的 CDN 重定向地址。
    for _ in range(5):
        try:
            parsed = urlsplit(url)
        except ValueError as exc:
            raise _TransferError("UPDATE_HTTP", "更新下载重定向地址无效。") from exc
        if loopback:
            allowed = parsed.scheme == "http" and parsed.netloc == loopback
        else:
            allowed = (parsed.scheme == "https" and (parsed.netloc in _ASSET_HOSTS or
                       parsed.netloc == "github.com" and url.startswith(download_prefix)))
        if not allowed or "\\" in url or parsed.fragment:
            raise _TransferError("UPDATE_HTTP", "更新下载重定向到不允许的地址。")
        try:
            return watch.open(http, request.Request(url, headers=headers))
        except HTTPError as exc:
            if exc.code == 416 and "Range" in headers:
                return exc
            with exc:
                if exc.code in (301, 302, 303, 307, 308) and exc.headers.get("Location"):
                    url = urljoin(url, exc.headers["Location"])
                else:
                    hint = "，请核对代理认证" if exc.code == 407 else ""
                    raise _TransferError("UPDATE_HTTP", f"更新下载请求失败（HTTP {exc.code}）{hint}。",
                                         retry=exc.code in (408, 429, 500, 502, 503, 504)) from exc
        except (URLError, TimeoutError):
            raise
        except (OSError, HTTPException) as exc:
            raise _TransferError("UPDATE_CONNECTION", "无法建立下载连接，请检查网络或代理设置。",
                                 retry=True) from exc
    raise _TransferError("UPDATE_HTTP", "更新下载重定向次数过多。")


def _response_header(response, name):
    values = response.headers.get_all(name, [])
    if len(values) > 1:
        raise _TransferError("UPDATE_HTTP", f"下载响应包含重复的 {name}。")
    return values[0].strip() if values else None


def _download_span(response, offset, etag, total):
    """返回本次响应结束偏移及整包大小。None 表示服务器未提供大小。"""
    length = _response_header(response, "Content-Length")
    actual_etag = _response_header(response, "ETag")
    content_range = _response_header(response, "Content-Range")
    if (length is not None and (not re.fullmatch(r"[0-9]{1,10}", length) or not 0 < int(length) <= _MAX_DOWNLOAD)
            or _response_header(response, "Content-Encoding") not in (None, "identity")):
        raise _TransferError("UPDATE_HTTP", "下载响应的长度或编码无效。")
    size = int(length) if length is not None else None
    if response.status == 200 and content_range is None:
        return size, size, actual_etag
    match = re.fullmatch(r"bytes ([0-9]{1,10})-([0-9]{1,10})/([0-9]{1,10})", content_range or "")
    if response.status == 206 and offset and match:
        first, last, whole = map(int, match.groups())
        if (first == offset <= last < whole <= _MAX_DOWNLOAD and total in (None, whole)
                and (size is None or size == last - first + 1) and actual_etag == etag):
            return last + 1, whole, actual_etag
    raise _TransferError("UPDATE_HTTP", "续传响应的 ETag、Content-Range 或 Content-Length 不一致。")


def _download(url, destination, receipt, expected, loopback, progress, *, download_prefix=_DOWNLOAD, opener=None):
    started = monotonic()
    with _DownloadDeadline(started + _DOWNLOAD_LIMIT) as watch:
        handlers = [_NoRedirect(), _DownloadHTTP(watch), _DownloadHTTPS(watch)]
        if loopback:
            handlers.append(request.ProxyHandler({}))
        http = opener or request.build_opener(*handlers)
        _transfer(http, url, destination, receipt, expected, loopback, progress, watch, started, download_prefix)


def _transfer(http, url, destination, receipt, expected, loopback, progress, watch, started, download_prefix=_DOWNLOAD):
    deadline = watch.deadline
    downloaded = transferred = 0
    speed = 0.0
    total = etag = None

    def reset():
        nonlocal downloaded, total, etag
        destination.unlink(missing_ok=True)
        receipt.unlink(missing_ok=True)
        downloaded, total, etag = 0, None, None

    try:
        saved = json.loads(receipt.read_bytes()) if receipt.stat().st_size <= 4096 else {}
        size = destination.stat().st_size
        saved_total, saved_etag = saved.get("total"), saved.get("etag")
        if (saved.get("sha256") != expected or saved.get("url") != url or not 0 < size <= _MAX_DOWNLOAD
                or saved_total is not None and (type(saved_total) is not int or not size <= saved_total <= _MAX_DOWNLOAD)
                or saved_etag is not None and not isinstance(saved_etag, str)):
            raise ValueError
        downloaded, total, etag = size, saved_total, saved_etag
    except (FileNotFoundError, ValueError, AttributeError, RecursionError):
        reset()

    def publish(stage, error=None):
        progress(stage, downloaded_bytes=downloaded, total_bytes=total,
                 percent=round(100 * downloaded / total, 1) if total else None,
                 speed_bps=round(speed) if error is None else 0, error_detail=error)

    for attempt in range(_ATTEMPTS):
        speed = 0.0
        publish("downloading")
        headers = {"User-Agent": "MemoBridge", "Accept-Encoding": "identity"}
        if downloaded and downloaded != total:
            headers["Range"] = f"bytes={downloaded}-"
            if re.fullmatch(r'"[^"\x00-\x20\x7f]*"', etag or ""):
                headers["If-Range"] = etag
        try:
            if not downloaded or downloaded != total:
                with _open_asset(http, url, headers, loopback, watch, download_prefix) as response:
                    watch.remaining()
                    try:
                        end, whole, validator = _download_span(response, downloaded, etag, total)
                    except _TransferError:
                        if not downloaded:
                            raise
                        reset()
                        raise _TransferError("UPDATE_HTTP", "续传响应不一致，需重新下载整包。", retry=True)
                    if response.status == 200:
                        reset()
                    total, etag = whole, validator
                    save_state(receipt, dict(sha256=expected, url=url, total=total, etag=etag))
                    publish("downloading")
                    sampled_at = monotonic()
                    with destination.open("ab") as output:
                        while True:
                            watch.remaining()
                            try:
                                chunk = response.read1(_BLOCK)
                            except TimeoutError:
                                raise
                            except (HTTPException, OSError) as exc:
                                raise _TransferError("UPDATE_CONNECTION", "下载连接中断，请检查网络或代理。",
                                                     retry=True) from exc
                            watch.remaining()
                            if not chunk:
                                break
                            if downloaded + len(chunk) > (end if end is not None else _MAX_DOWNLOAD):
                                raise _TransferError("UPDATE_HTTP", "下载内容超过声明长度或大小上限。")
                            output.write(chunk)
                            downloaded += len(chunk)
                            transferred += len(chunk)
                            now = monotonic()
                            sample = len(chunk) / max(0.001, now - sampled_at)
                            speed = 0.8 * speed + 0.2 * sample if speed else sample
                            sampled_at = now
                            publish("downloading")
                    if end is not None and downloaded < end or total is not None and downloaded < total:
                        raise _TransferError("UPDATE_CONNECTION", "下载连接提前关闭，更新包尚未传完。", retry=True)
            total = downloaded
            publish("verifying")
            if not downloaded or _checksum(destination) != expected:
                raise _TransferError("UPDATE_CHECKSUM", "更新包 SHA-256 与发布摘要不一致，请重新下载。")
            return
        except URLError as exc:
            timed_out = isinstance(exc.reason, TimeoutError)
            if not timed_out:
                error = _TransferError("UPDATE_CONNECTION", "无法连接下载服务器，请检查网络或代理设置。", retry=True)
        except TimeoutError:
            timed_out = True
        except _TransferError as exc:
            timed_out, error = False, exc
        except (ConnectionError, HTTPException):
            timed_out = False
            error = _TransferError("UPDATE_CONNECTION", "下载连接中断，请检查网络或代理。", retry=True)
        expired = watch.expired or monotonic() >= deadline
        if expired:
            watch._expire()
        if timed_out or expired:
            average = transferred / max(0.001, monotonic() - started)
            error = _TransferError("UPDATE_TIMEOUT", f"下载超时，已下载 {downloaded / 1024**2:.2f} MB，"
                                   f"平均速度 {average / 1024:.1f} KB/s。", retry=True)
        if not error.retry or attempt == _ATTEMPTS - 1 or expired:
            if not error.retry:
                reset()
            raise error
        publish("downloading", error.message)
        sleep(min(0.25 * 2**attempt, max(0, deadline - monotonic())))


_PET_ZIP = "MemoBridge-pet.zip"
_PET_SCAN_LIMIT = 30


def _pet_release_tag(tag):
    if isinstance(tag, str) and tag.startswith("pet-") and _version(tag[4:]):
        return tag[4:]


def _pet_candidate(row, ver, opener):
    tag = row["tag_name"]
    prefix = _DOWNLOAD + tag + "/"
    for name in (_PET_ZIP, "SHA256SUMS.txt", "BUILD.json"):
        assets = [a for a in row.get("assets") or [] if a.get("name") == name]
        if len(assets) != 1 or assets[0].get("browser_download_url") != prefix + name:
            raise HubError("UPDATE_CHECKSUM", "官方桌宠包、构建记录或摘要缺失、重复或来源异常。")

    def read_asset(name):
        with _DownloadDeadline(monotonic() + _READ_TIMEOUT) as watch:
            http = opener or request.build_opener(_NoRedirect(), _DownloadHTTPS(watch))
            with _open_asset(http, prefix + name, {"User-Agent": "MemoBridge"}, None, watch, prefix) as response:
                if response.status != 200:
                    raise ValueError
                raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError
        return raw

    sums = read_asset("SHA256SUMS.txt").decode("utf-8-sig").splitlines()

    def digest(name):
        lines = [line for line in sums if line.rstrip().endswith(name)]
        if len(sums) != 2 or len(lines) != 1 or not re.fullmatch(r"[a-fA-F0-9]{64} [ *]" + re.escape(name), lines[0]):
            raise HubError("UPDATE_CHECKSUM", "官方 SHA256SUMS.txt 中的组件或构建摘要缺失或无效。")
        return lines[0][:64].lower()

    expected = digest(_PET_ZIP)
    raw = read_asset("BUILD.json")
    if sha256(raw).hexdigest() != digest("BUILD.json"):
        raise HubError("UPDATE_CHECKSUM", "桌宠构建记录与官方 SHA-256 不一致。")
    build = json.loads(raw, object_pairs_hook=unique_keys)
    outputs = build.get("outputs") if isinstance(build, dict) else None
    if (not isinstance(outputs, dict) or build.get("product") != "MemoBridge"
            or build.get("component") != "pet" or build.get("channel") != "stable"
            or build.get("version") != ver or build.get("release_tag") != tag
            or outputs.get(_PET_ZIP) != expected or not isinstance(outputs.get("MANIFEST.json"), str)
            or not re.fullmatch("[0-9a-fA-F]{64}", outputs["MANIFEST.json"])):
        raise HubError("UPDATE_CHECKSUM", "桌宠构建记录与官方版本、标签或包摘要不一致。")
    bounds = {key: build["pet_component"][key] for key in ("api_version", "core_min", "core_max")}
    return dict(version=ver, release_tag=tag, package_sha256=expected, asset_url=prefix + _PET_ZIP,
                release_url=_PAGE + tag, pet_component=bounds, manifest_sha256=outputs["MANIFEST.json"].lower())


def pet_release(paths, *, opener=None):
    """独立检查正式桌宠标签。只有已核实且明确不兼容的候选允许跳过。"""
    from .pet_component import incompatibility, incompatibility_message
    if paths.isolated != (opener is not None):
        invalid("隔离检查须使用模拟发布服务，正式检查不接受自定义来源。")
    http = opener or request.build_opener(_NoRedirect())
    try:
        candidates = {}
        for row in _release_rows(http.open):
            ver = _pet_release_tag(row.get("tag_name"))
            if ver and _published(row, row["tag_name"]):
                candidates.setdefault(ver, row)
        if not candidates:
            raise HubError("NOT_FOUND", "官方仓库尚无独立桌宠正式版。")
        higher = None
        for ver in sorted(candidates, key=_version, reverse=True)[:_PET_SCAN_LIMIT]:
            release = _pet_candidate(candidates[ver], ver, opener)
            bounds = release["pet_component"]
            reason = incompatibility(bounds, ver)
            if reason is None:
                return dict(release, latest_incompatible=higher)
            if higher is None:
                higher = dict(version=ver, reason=reason, **bounds)
        if len(candidates) > _PET_SCAN_LIMIT:
            raise HubError("PET_SCAN_LIMIT", f"最近 {_PET_SCAN_LIMIT} 个桌宠发布均不兼容当前核心，未能检查更早版本。")
        raise HubError("PET_INCOMPATIBLE", "没有兼容当前核心的桌宠发布。"
                       + higher["version"] + " " + incompatibility_message(higher["reason"]))
    except (OSError, HTTPException, ValueError, AttributeError, KeyError, TypeError, RecursionError) as exc:
        raise HubError("UPDATE_HTTP", "无法核实官方桌宠版本或摘要，请检查网络和代理。") from exc


def _compatible(doc, version):
    if not isinstance(doc, dict) or doc.get("version") != version or doc.get("channel") != "stable":
        raise ValueError("清单与发布版本不一致")
    check_schema(doc, package=True)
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


def _unpack(package, work, current, *, version=None, expected=None, cached=None, progress):
    with zipfile.ZipFile(package) as archive:
        items = archive.infolist()
        if (len(items) > 12000 or sum(info.file_size for info in items) > _MAX_EXPANDED
                or len({i.filename.casefold() for i in items}) != len(items)):
            raise ValueError("更新包重复或异常膨胀")
        manifest = archive.getinfo("MANIFEST.json")
        _member(manifest)
        if manifest.file_size > 8 * 1024**2:
            raise ValueError("清单过大")
        raw = archive.read(manifest)
        if expected is not None and sha256(raw).hexdigest() != expected:
            raise HubError("UPDATE_CHECKSUM", "更新包 MANIFEST 的 SHA-256 与发布摘要不一致。")
        doc = json.loads(raw, object_pairs_hook=unique_keys)
        tag = doc.get("version") if isinstance(doc, dict) else None
        if (not _version(tag) or _version(tag)[0] != _version(current)[0] or _version(tag) <= _version(current)
                or version is not None and tag != version):
            raise HubError("VERSION_CONFLICT", "离线或在线更新包必须是同一主版本的更新正式版。")
        if cached and cached.get("version") == tag:
            for key, checksum in (("manifest_sha256", lambda: sha256(raw).hexdigest()),
                                  ("package_sha256", lambda: _checksum(package))):
                digest = cached.get(key)
                if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) and checksum() != digest:
                    raise HubError("UPDATE_CHECKSUM", "离线更新包或清单的 SHA-256 与已缓存的发布摘要不一致。")
        version = tag
        files = _compatible(doc, version)
        prefix = f"versions/{version}/"
        for info in items:
            name = _member(info)
            if name == "MANIFEST.json":
                continue
            if name.startswith(prefix):
                relative = name[len(prefix):]
                if relative != "MANIFEST.json":
                    _program_name(relative)
            elif name not in _ENTRIES:
                raise ValueError("未知的更新包成员")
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
        progress("extracting")
        # 只把当前版本写入刚创建的目录，稳定入口也须核对摘要，但不覆盖正在运行的程序。
        for name, digest in files.items():
            content = archive.read(name)
            if sha256(content).hexdigest() != digest:
                raise HubError("UPDATE_CHECKSUM", "更新包内文件的 SHA-256 与 MANIFEST 不一致。")
            if name.startswith(prefix):
                target = work / name
                target.parent.mkdir(exist_ok=True, parents=True)
                if target.parent.resolve() != target.parent:
                    raise ValueError("暂存目录重定向")
                with target.open("xb") as output:
                    output.write(content)
    return dict(stage=str(work / "versions" / version), version=version, digest=sha256(inner).hexdigest())


def _update_base(paths):
    base = desktop_root(paths.install_root)
    if (not base or not _version(paths.install_root.name) or overlaps(base, paths.user_root)
            or test_host() is not None and not paths.isolated
            or paths.isolated and not base.is_relative_to(paths.sandbox)):
        invalid("仅版本化桌面安装支持原地更新。")
    return base


def _stage(paths, base, acquire, callback, *, version=None, expected=None, release=None, cached=None):
    state = progress_state()
    if release:
        state.update(asset_url=release.get("asset_url"), release_url=release.get("release_url"))

    def progress(stage, **fields):
        state.update(fields, stage=stage)
        if stage != "downloading":
            state.update(speed_bps=0, error_detail=None)
        callback(dict(state))

    staging = data_path(base, "staging")
    work = data_path(staging, uuid4().hex)
    created = success = False
    try:
        work.mkdir(parents=True)
        created = True
        package = acquire(work, progress)
        progress("verifying")
        result = _unpack(package, work, paths.install_root.name, version=version, expected=expected,
                         cached=cached, progress=progress)
        package.unlink()
        success = True
        return result
    except (zipfile.BadZipFile, zlib.error, ValueError, KeyError, TypeError, RecursionError) as exc:
        reason = exc.args[0] if type(exc) is ValueError and exc.args and exc.args[0] in (
            "更新包重复或异常膨胀", "清单过大", "未知的更新包成员", "包内容与清单不一致", "版本清单不完整",
            "清单与发布版本不一致", "文件摘要缺失", "压缩成员不安全", "暂存目录重定向") else None
        raise HubError("UPDATE_EXTRACT", f"更新包校验或解压失败（{reason or 'ZIP 或 MANIFEST 结构无效'}）。") from exc
    except OSError as exc:
        raise HubError("UPDATE_EXTRACT" if state["stage"] == "extracting" else "IO_ERROR",
                       "解压更新包失败，请检查磁盘空间和暂存目录权限。" if state["stage"] == "extracting" else
                       "无法读取或写入更新包，请检查本地文件、磁盘空间和暂存目录权限。") from exc
    finally:
        if created and not success:
            shutil.rmtree(work, ignore_errors=True)


def stage_update(paths, version, *, test_origin=None, progress=lambda snapshot: None):
    paths = runtime(paths)
    base = _update_base(paths)
    report = run(paths)
    release = report.get("release") or {}
    if (report["status"] != "available" or release.get("version") != version
            or _version(version) <= _version(paths.install_root.name) or _version(version)[0] != _version(CURRENT)[0]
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

    def acquire(work, report_progress):
        package = work / _PACKAGE
        with file_lock(base / ".download.lock", timeout=0):
            partial = data_path(work.parent, ".download.part")
            receipt = data_path(work.parent, ".download.json")
            _download(url, partial, receipt, release["package_sha256"], loopback, report_progress)
            partial.replace(package)
            receipt.unlink(missing_ok=True)
        return package

    return _stage(paths, base, acquire, progress, version=version, expected=release["manifest_sha256"], release=release)


def stage_local_update(paths, source, *, sha256_digest=None, progress=lambda snapshot: None):
    paths = runtime(paths)
    base = _update_base(paths)
    if not isinstance(source, str) or not source or "\x00" in source or len(source) > 1024:
        invalid("请选择本机的 MemoBridge-portable.zip。")
    source = checked_path(paths.external(source))
    if (source.suffix.lower() != ".zip" or overlaps(source, base) or overlaps(source, paths.user_root)
            or not source.is_file()):
        invalid("请选择安装目录和应用数据目录之外的本地 ZIP 更新包。")
    if sha256_digest is not None and (not isinstance(sha256_digest, str)
                                      or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256_digest)):
        invalid("发布页 SHA-256 应为 64 位十六进制字符串。")
    cached = None
    try:
        cached = _read(data_path(paths.user_root, "updates", "state.json")).get("release")
    except (HubError, OSError):
        pass  # 离线入口可以在版本检查状态不可读时使用。

    def acquire(work, report_progress):
        package = work / _PACKAGE
        report_progress("verifying")
        with source.open("rb") as stream, package.open("xb") as output:
            size = os.fstat(stream.fileno()).st_size
            if not 0 < size <= _MAX_DOWNLOAD:
                invalid("离线更新包为空或超过大小上限。")
            count = 0
            while block := stream.read(_BLOCK):
                count += len(block)
                if count > size:
                    raise HubError("UPDATE_CHECKSUM", "复制期间离线更新包大小发生变化。")
                output.write(block)
            if count != size:
                raise HubError("UPDATE_CHECKSUM", "复制期间离线更新包大小发生变化。")
        report_progress("verifying", downloaded_bytes=size, total_bytes=size, percent=100)
        if sha256_digest and _checksum(package) != sha256_digest.lower():
            raise HubError("UPDATE_CHECKSUM", "离线更新包 SHA-256 与提供的发布摘要不一致。")
        return package

    return _stage(paths, base, acquire, progress, cached=cached)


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


class _OldProcess(NamedTuple):
    version: str
    kind: str
    pid: int
    birth: str
    root: Path | None


def _process_rows(paths):
    if paths.isolated or test_host() is not None:
        return []
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = """
    $ErrorActionPreference = 'Stop'
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
    $rows = @(Get-CimInstance Win32_Process -Filter "Name LIKE 'python%.exe'" |
        Where-Object { $_.ExecutablePath -and $_.CommandLine -and $_.CreationDate } |
        ForEach-Object { @{
            pid = $_.ProcessId
            image = $_.ExecutablePath
            command = $_.CommandLine
            birth = [string]$_.CreationDate.ToUniversalTime().ToFileTimeUtc()
        } })
    ConvertTo-Json -InputObject $rows -Compress
    """
    result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                            cwd=paths.install_root, capture_output=True, encoding="utf-8-sig",
                            creationflags=subprocess.CREATE_NO_WINDOW, check=True, timeout=5)
    return json.loads(result.stdout)


def _command_args(command):
    parse = ctypes.WinDLL("shell32").CommandLineToArgvW
    parse.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    parse.restype = ctypes.POINTER(wintypes.LPWSTR)
    release = ctypes.WinDLL("kernel32").LocalFree
    release.argtypes, release.restype = [wintypes.HLOCAL], wintypes.HLOCAL
    count = ctypes.c_int()
    argv = parse(command, ctypes.byref(count))
    if not argv:
        return []
    try:
        return argv[:count.value]
    finally:
        release(ctypes.cast(argv, ctypes.c_void_p))


def _old_processes(paths, folders):
    runtimes = {folder / "runtime": folder for folder in folders}
    if not runtimes:
        return []
    matches = []
    for row in _process_rows(paths):
        image = Path(row["image"])
        folder = runtimes.get(image.parent)
        if folder is None or not re.fullmatch(r"python[^\\/]*\.exe", image.name, re.I):
            continue
        try:
            checked_path(image)
        except (HubError, OSError):
            continue
        args = _command_args(row["command"])[1:]
        while args:
            if args[0] in ("-B", "-u", "-Xutf8"):
                args = args[1:]
            elif args[:2] == ["-X", "utf8"]:
                args = args[2:]
            else:
                break
        if not args or Path(args[0]) not in (folder / "hub.py", Path("hub.py")):
            continue
        args, root = args[1:], None
        while args and args[0] in ("--root", "--isolated"):
            if args[0] == "--isolated":
                args = args[1:]
            elif len(args) >= 2:
                root, args = Path(args[1]), args[2:]
            else:
                args = []
        if args[:1] == ["mcp"]:
            kind = "mcp"
        elif args[:1] == ["pet"] and args[1:3] in (["desktop", "run"], ["daemon", "run"]):
            kind = args[1]
        else:
            continue
        pid = row["pid"]
        try:
            can_stop = kind != "mcp" and ensure_pet_importable()
        except HubError:
            can_stop = False
        if not can_stop:
            # 仅阻止回收，不向这些进程发停止请求，因而不签发停止票据。
            matches.append(_OldProcess(folder.name, kind, pid, "", root))
            continue
        from addons.pet.daemon import _birth
        birth = _birth(pid)
        # CIM 的时间精度为微秒。用同一创建时刻的原生 FILETIME 校验停止票据。
        if birth and int(birth) // 10 == int(row["birth"]) // 10:
            matches.append(_OldProcess(folder.name, kind, pid, birth, root))
    return matches


def _close_pet_window(pid, birth):
    if not ensure_pet_importable():
        return
    from addons.pet.daemon import _birth
    from addons.pet.desktop.win32_api import _bind

    user = ctypes.WinDLL("user32", use_last_error=True)
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    enumerate_windows = _bind(user, "EnumWindows", wintypes.BOOL, callback, wintypes.LPARAM)
    owner = _bind(user, "GetWindowThreadProcessId", wintypes.DWORD, wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    window_class = _bind(user, "GetClassNameW", ctypes.c_int, wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    post = _bind(user, "PostMessageW", wintypes.BOOL, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    @callback
    def close(hwnd, _):
        actual = wintypes.DWORD()
        name = ctypes.create_unicode_buffer(100)
        if (owner(hwnd, ctypes.byref(actual)) and actual.value == pid
                and window_class(hwnd, name, len(name)) and name.value.startswith(f"MemHubDesktopPet.{pid}.")
                and _birth(pid) == birth):
            post(hwnd, 0x0010, 0, 0)  # WM_CLOSE 走旧桌宠自身的退出流程。
        return True

    enumerate_windows(close, 0)
    deadline = monotonic() + 1
    while _birth(pid) == birth and monotonic() < deadline:
        sleep(0.025)


def _stop_old_pet(paths, process):
    if not ensure_pet_importable():
        return False
    from addons.pet.daemon import _birth, stop_daemon
    from addons.pet.desktop.manager import stop_desktop

    if _birth(process.pid) != process.birth:
        return True
    if process.root is not None and process.root != paths.user_root:
        return False
    try:
        stop = stop_desktop if process.kind == "desktop" else stop_daemon
        stop(paths.user_root, expected=(process.pid, process.birth))
        if process.kind == "desktop" and process.root == paths.user_root and _birth(process.pid) == process.birth:
            _close_pet_window(process.pid, process.birth)
    except (OSError, HubError, RuntimeError):
        pass
    return _birth(process.pid) != process.birth


def cleanup_versions(paths):
    paths = runtime(paths)
    result = dict(busy=False, busy_sources=[], removed=[], message="", deferred=False,
                  active=False, pet_detected=False, pet_restarted=False, retry_pet=False)
    base = desktop_root(paths.install_root)
    if not base or overlaps(base, paths.user_root) or paths.isolated and not base.is_relative_to(paths.sandbox):
        return result
    try:
        # 与独立安装器/更新器的 FileShare.None 互斥，切换中直接等下次巡检。
        with file_lock(base / ".update.lock", timeout=0):
            pointer = json.loads(data_path(base, "active.json").read_bytes(), object_pairs_hook=unique_keys)
            if not isinstance(pointer, dict) or "previous" not in pointer:
                return result
            active, previous = pointer.get("active"), pointer["previous"]
            if (not _version(active) or paths.install_root.name != active
                    or previous is not None and not _version(previous)):
                return result
            if pointer.get("pending_health", False) is not False:
                return dict(result, deferred=True)
            result["active"] = True
            folders = []
            for folder in sorted(data_path(base, "versions").iterdir()):
                if _version(folder.name) and _version(folder.name) < _version(active):
                    try:
                        if checked_path(folder).is_dir():
                            folders.append(folder)
                    except (HubError, OSError):
                        continue
            try:
                processes = _old_processes(paths, folders)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                processes = []  # 继续依靠文件占用探测，未知来源保持未知。
            pets = [process for process in processes if process.kind != "mcp"]
            result["pet_detected"] = bool(pets)
            blocked = {process.version: {"mcp"} for process in processes if process.kind == "mcp"}
            restart = own_daemon_busy = own_desktop_busy = False
            for process in sorted(pets, key=lambda item: item.kind):  # 先停采样器，再停窗口。
                if not process.birth:
                    blocked.setdefault(process.version, set()).add("pet")
                    continue
                own = process.root in (None, paths.user_root)
                wait_for_daemon = own and process.kind == "desktop" and own_daemon_busy
                if not wait_for_daemon and _stop_old_pet(paths, process):
                    restart |= process.kind == "desktop"
                else:
                    blocked.setdefault(process.version, set()).add("pet")
                    own_daemon_busy |= own and process.kind == "daemon"
                    own_desktop_busy |= own and process.kind == "desktop"
            busy = set().union(*blocked.values())
            for folder in folders:
                if folder.name in blocked:
                    continue
                try:
                    programs = data_path(folder, "runtime")
                    if any(_busy(checked_path(exe)) for exe in programs.glob("python*.exe") if exe.is_file()):
                        busy.add("unknown")
                        continue
                    if folder.name == previous or not _idle_install(folder):
                        continue
                    shutil.rmtree(folder)
                    result["removed"].append(folder.name)
                except PermissionError:
                    busy.add("unknown")
                except (OSError, ValueError, HubError, TypeError, RecursionError):
                    continue
            result.update(busy=bool(busy), busy_sources=sorted(busy), retry_pet=own_daemon_busy or own_desktop_busy)
            if restart and not own_desktop_busy and ensure_pet_importable():
                from addons.pet.desktop.manager import start_desktop
                try:
                    # 启动方会绑定本版 runtime 和同一用户目录，并与并发启动请求互斥。
                    start_desktop(paths)
                    result["pet_restarted"] = True
                except (HubError, OSError, RuntimeError, ValueError):
                    result["message"] = "旧版桌宠已退出，新版桌宠未能启动，可在办公区重试。"
    except (PermissionError, HubError):
        result["deferred"] = not result["active"]
    except (OSError, ValueError, RecursionError):
        pass
    sources = set(result["busy_sources"])
    messages = []
    if {"mcp", "pet"} <= sources and pet_installed():
        messages.append("旧版 MCP 宿主与旧版桌宠仍在运行。请重启对应客户端，桌宠将在下次巡检时重试切换。")
    else:
        if "mcp" in sources:
            messages.append("检测到仍有宿主运行旧版 MCP，重启对应客户端即可生效。")
        if "pet" in sources:
            messages.append("检测到旧版桌宠仍在运行，将在下次巡检时重试切换。" if pet_installed()
                            else "旧版桌宠仍在运行，本版桌宠组件不可用，退出旧版桌宠后可清理。")
    if "unknown" in sources:
        messages.append("有旧版本文件仍被占用，将在下次巡检时重试清理。")
    if result["message"]:
        messages.append(result["message"])
    result["message"] = "".join(messages)
    return result
