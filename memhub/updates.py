"""稳定版提醒与本机升级预检。此模块不下载发布物，不修改安装目录或版本库。"""
from datetime import UTC, datetime, timedelta
from hashlib import file_digest, sha256
from http.client import HTTPException
import json
import os
from pathlib import PurePosixPath
import re
import subprocess
from uuid import uuid4
from urllib import request

from .config import checked_path, data_path, overlaps, runtime, test_host
from .coordination import save_state
from .db import file_lock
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

    asset = next((a for a in row.get("assets", []) if a.get("name") == "MANIFEST.json"), {})
    digest = asset.get("digest") or ""
    commit = heading("候选提交", "")
    return dict(version=tag, summary=summary[:280], source_versions=heading("适用源版本", "请核对发布说明"),
                commit=commit if re.fullmatch("[0-9a-f]{40}", commit) else None,
                risk=heading("兼容风险", "跨主版本需单独迁移" if _version(tag)[0] > _version(CURRENT)[0]
                             else "升级前检查本机改动与数据兼容性"),
                manifest_sha256=digest[7:] if re.fullmatch("sha256:[0-9a-f]{64}", digest) else None)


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
        if state.get("consent") != 2:
            state.update(enabled=False, mcp=False, announced=[], consent=2)
        return state
    except FileNotFoundError:
        return dict(enabled=False, consent=2, status="unknown")
    except (ValueError, TypeError, RecursionError) as exc:
        raise HubError("INVALID_STATE", "更新设置损坏，已保留原文件") from exc


def _report(state, at):
    status = state.get("status", "unknown") if _same_build(state) and not state.get("checking") else "unknown"
    release = state.get("release") if _same_build(state) else None
    if release and _newer(release["version"]):
        release = dict(release, url=_PAGE + release["version"])
    else:
        release = None
    until = state.get("deferred_until")
    if not release or state.get("deferred") != release["version"] or not until or at >= datetime.fromisoformat(until):
        until = None
    # 渠道来自本机，是否已有同号正式 Release 只能由最近一次成功的完整枚举证明。
    published = state.get("published") if status in ("available", "current") else None
    return dict(current=CURRENT, channel=CHANNEL, published=published if type(published) is bool else None,
                mcp=state.get("mcp") is True, enabled=state["enabled"], release=release,
                status=status,
                last_attempt=state.get("last_attempt"), last_success=state.get("last_success"),
                notify=bool(release and until is None and release["version"] not in state.get("announced", [])), deferred_until=until)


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
    return report


def run(paths, action="status", *, version=None, target=None, confirm=False, at=None, opener=None):
    paths = runtime(paths)
    isolated = paths.isolated or test_host() is not None
    if at is not None and (not isolated or not isinstance(at, datetime) or at.tzinfo is None):
        invalid("仅隔离测试可指定带时区的时钟")
    at = (at or datetime.now(UTC)).astimezone(UTC)
    path = data_path(paths.user_root, "updates", "state.json")
    state = _read(path)
    if action == "preflight":
        return _preflight(paths, version, target, state)
    automatic = action in ("auto", "mcp_auto")
    key = "mcp" if action.startswith("mcp_") else "enabled"
    if action == "status" or automatic and state.get(key) is not True:
        return _report(state, at)
    if action not in ("enable", "disable", "mcp_enable", "mcp_disable", "mcp_auto", "shown", "defer", "check", "auto"):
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
                if automatic and (state.get(key) is not True or
                                  previous and at < datetime.fromisoformat(previous) + _WEEK):
                    return _report(state, at)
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
                              last_success=at.isoformat())
            except (OSError, HTTPException, ValueError, TypeError, AttributeError, RecursionError):
                pass
            with file_lock(path.with_suffix(".lock")):
                state = _read(path)
                if state.get("checking") == token:
                    state.pop("checking")
                    state.pop("requester", None)
                    state.update(result)
                    save_state(path, state)
                return _report(state, at)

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
                return _report(state, at)
        elif action == "defer":
            if not _version(version) or version != (state.get("release") or {}).get("version"):
                invalid("仅能暂缓当前已核实的新版")
            state.update(deferred=version, deferred_until=(at + _WEEK).isoformat(),
                         announced=[v for v in state.get("announced", []) if v != version])
        save_state(path, state)
        return _report(state, at)
