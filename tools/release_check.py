"""忆桥 MemoBridge 本地发行预演。无参数时自动清理，--output 只接受仓库内 .test-* 目录下的新 ZIP。"""
import argparse
from collections import defaultdict
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from memhub.roundtable.web_api import AVATAR_FILES
from memhub.coordination import check_schema
from memhub.models import HubError
from runpy import run_path
_version = run_path(str(ROOT / "memhub/version.py"))
VERSION, CHANNEL = _version["VERSION"], _version["CHANNEL"]
COMPATIBILITY = dict(data_schema_min=5, data_schema_max=5, requires_exclusive_upgrade=False,
                     schema_version=5, archive_schema_version=1)
# 源码清单也检查本文件，避免定义本身含有完整哨兵。运行时仍逐字节拒绝同一标记。
CANARY = b"MEMHUB_PRIVATE_" + b"RELEASE_CANARY"
_MAX = 8 * 1024 * 1024
# 四套获确认的内置形象使用相同的姿态集合。个人导入、新文件及其他目录不自动入包。
_PET_PARTS = """annoyed asking coaxed delegating desk dizzy edge_left edge_left_peek edge_right edge_right_peek
    forgiven happy hectic-2 hectic idle-blink idle oops pat proud puffed reading redhot relief-2 relief
    running searching sleeping sprint_sweat-2 sprint_sweat sulk surprised thinking tired walk-1 walk-2
    walk-3 walk-4 writing-2 writing""".split()
# 圆桌头像、应用图标、通用 SVG、四套角色和办公场景。按路径顺序汇总，SVG 统一 LF。
_ART = "af8b7a8c63e936a6480644db851d6a7c33440763554f8cd0a5dbba24206ea6dd"


def _py(directory, modules):
    return {f"{directory}/{name}.py" for name in modules.split()}


# 不从工作树递归选包。增加模块时须明确加入此处，包括还未提交的本轮源文件。
FILES = frozenset({
    "hub.py", "README.md", "LICENSE", "THIRD-PARTY.md", "HISTORY.md", "创建管理台快捷方式.ps1", "memhub/schema.sql",
    "docs/DESIGN.md", "docs/USAGE.md", "docs/STEWARD_PLAYBOOK.md", "docs/V1-GUIDE.md", "docs/V1-NOTES.md",
    "memhub/archive_schema.sql", "tools/mb_agent_bridge.py",
    *_py("memhub", """__init__ about_me archive archive_backup archive_collectors archive_index briefing dreaming title_patrol
        budget catalog cli cloud cloud_devices cloud_history config consolidation context_pack
        coordination db evidence external_agent history history_sources importer inbox installation launcher lineage local_state
        markdown mcp_server migration migration_db migration_files migration_snippets models platforms
        model_catalog patrols platform_sync rules_writer skills skill_validation
        portable prompt_drift prompts receipts retention scope search service steward sync tunnel_manager updates version web"""),
    *_py("memhub/roundtable", "__init__ adapters clipboard_relay engine participant protocol store web_api win_job"),
    *("memhub/web_assets/" + name for name in ("app.css", "app.js", "icon.ico", "index.html",
        "roundtable.css", "roundtable.js", "rt_avatars.json", "rt_avatars/CREDITS.md")),
    *("memhub/web_assets/" + name for name in AVATAR_FILES),
    *_py("addons/pet", """__init__ _windows_probe animation_spec cli collectors crosspet_import crosspet_pack
        daemon dialogue hooks llm_chat model_router packs protocol provider_runner web_api workload"""),
    *_py("addons/pet/desktop", "art interface layout manager physics wic_loader win32_api win32_graphics win32_pet"),
    *_py("addons/pet/providers", "_codex_metadata _common agy_cli codex_cli qoder_cn_cli workbuddy_cli"),
    *("addons/pet/" + name for name in ("README.md", "AI_SETUP.md", "DIALOGUE-LICENSE.txt", "animation_spec.json",
        "web_crosspet.js", "web_dialogue.js", "web_player.js", "web_stage.css", "web_stage.js")),
    *(f"addons/pet/packs/default/{key}/{name}" for key in ("claude", "deepseek", "gemini", "gpt")
      for name in ("pack.json", "character.json", *(part + ".webp" for part in _PET_PARTS))),
    *(f"addons/pet/assets/studio/studio_{part}.webp" for part in ("day", "night", "desk", "desk_claude")),
    *("addons/pet/packs/default/generic/" + name for name in ("actions.svg", "avatar.svg", "pack.json")),
})

_CREDENTIAL = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----|(?:github_pat_|gh[pousr]_|sk-(?:proj-)?|Bearer )[\w-]{24,}"
    rb'|"(?:access_token|refresh_token|api_key|client_secret|password)"\s*:\s*"[^"]{12,}"', re.I)
_PRIVATE = re.compile(r"(^|/)(?:data|views|\.venv|\.codex|\.git|backups|sessions|__pycache__|\.test-[^/]+)(/|$)"
                      r"|(^|/)(?:\.env[^/]*|auth\.json|local_state\.json|skill_trials\.json|ui_prefs\.json|platforms\.json)$"
                      r"|\.(?:sqlite3?|db|db3|bak|jsonl|lnk|key|pem|log|tmp|pyc|lock|recovery)(?:-.+)?$", re.I)


def _require(ok, reason, name):
    if not ok:
        raise ValueError(f"{reason} {name}")


def _local(path, *, workspace=False, test_file=False):
    """只准访问本仓库的临时树和正清单，打开之前逐级拒绝链接及重解析点。"""
    path = Path(path)
    if not path.is_absolute():
        path = ROOT / path
    _require(path.is_relative_to(ROOT) and ".." not in path.parts, "路径越界", path.name)
    parts = path.relative_to(ROOT).parts
    _require((len(parts) > 1 and parts[0].startswith(".test-")) or (workspace and "/".join(parts) in FILES)
             or (test_file and len(parts) == 2 and parts[0] == "tests" and path.suffix == ".py"),
             "非隔离目录", path.name)
    current = ROOT
    for part in parts:
        _require(":" not in part and not part.endswith((" ", ".")) and not Path(part).is_reserved(),
                 "路径无效", part)
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        _require(not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                 and (stat.S_ISDIR(info.st_mode) or
                      current == path and stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
                 "路径重定向", part)
    return path


def _inspect(name, data, depth=0):
    _require(CANARY not in data and CANARY.decode().encode("utf-16le") not in data, "本机标记", name)
    _require(not data.startswith(b"SQLite format 3\x00"), "数据库", name)
    _require(not _CREDENTIAL.search(data), "疑似凭据", name)
    _require(not (re.search(rb'"mid"\s*:\s*"[0-9a-f]{32}"', data) and b'"body"' in data and b'"vuid"' in data),
             "记忆记录", name)
    _require(not data.startswith(b"version https://git-lfs.github.com/spec/"), "未核对大文件", name)
    if zipfile.is_zipfile(io.BytesIO(data)):
        _require(depth < 2, "嵌套过深", name)
        with zipfile.ZipFile(io.BytesIO(data)) as inner:
            _members(inner)
            for info in inner.infolist():
                _inspect(info.filename, inner.read(info), depth + 1)
        raise ValueError(f"未经批准的嵌套压缩包 {name}")
    _require(not data.startswith((b"PK\x03\x04", b"\x1f\x8b", b"Rar!", b"7z\xbc\xaf", b"BZh", b"\xfd7zXZ"))
             and data[257:262] != b"ustar", "未知或损坏的压缩包", name)


def _members(archive):
    seen = set()
    _require(not archive.comment and sum(i.file_size for i in archive.infolist()) <= 64 * 1024**2,
             "压缩包附加信息或大小异常", "ZIP")
    for entry in archive.infolist():
        name = entry.filename
        _require(not _PRIVATE.search(name) and not name.startswith("integrations/")
                 and "\\" not in name and ":" not in name and name == entry.orig_filename
                 and not {"", ".", ".."}.intersection(name.split("/"))
                 and name.casefold() not in seen and not entry.comment and not entry.extra
                 and not stat.S_ISLNK(entry.external_attr >> 16) and not entry.flag_bits & 1
                 and entry.file_size <= _MAX, "异常归档项", name)
        seen.add(name.casefold())


def verify(path):
    """不执行归档代码，逐项解压、检查 CRC、内容、名称、摘要和相对文档链接。"""
    path = _local(path)
    links = set()
    with zipfile.ZipFile(path) as archive:
        _members(archive)
        _require(set(archive.namelist()) == FILES | {"MANIFEST.json"}, "文件清单不匹配", path.name)
        hashes, art = {}, sha256()
        for name in sorted(FILES):
            data = archive.read(name)
            _inspect(name, data)
            if name.endswith((".ico", ".webp", ".svg")):
                art.update(sha256(data.replace(b"\r\n", b"\n") if name.endswith(".svg") else data).digest())
            if name.endswith(".webp"):
                _require(data.startswith(b"RIFF") and data[8:12] == b"WEBP" and b"EXIF" not in data
                         and b"XMP " not in data, "图像或附加信息待复核", name)
            elif name.endswith(".ico"):
                _require(data.startswith(b"\0\0\1\0"), "非图标", name)
            else:
                text = data.decode("utf-8-sig")
                # 检查归档内的实际版本声明，不执行待发布的 Python 或 SQL。
                if name == "memhub/db.py":
                    _require(re.findall(r"(?m)^SCHEMA_VERSION\s*=\s*(\d+)\s*$", text) == ["5"],
                             "主库 Schema 必须保持 5", name)
                elif name == "memhub/archive_schema.sql":
                    _require(re.findall(r"(?i)\bPRAGMA\s+user_version\s*=\s*(\d+)\s*;", text) == ["1"],
                             "档案库 Schema 必须保持 1", name)
                if name.endswith(".json"):
                    json.loads(text)
                if name.endswith(".md"):
                    for link in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", text):
                        if ":" not in link and posixpath.normpath(posixpath.join(posixpath.dirname(name), link)) not in FILES:
                            links.add(name)
            hashes[name] = sha256(data).hexdigest()
        _require(art.hexdigest() == _ART, "素材已变化，须重新核验", "images")
        manifest = archive.read("MANIFEST.json")
        _require(manifest == _manifest({"version": VERSION, "files": hashes}), "版本或摘要不匹配", "MANIFEST.json")
    return dict(version=VERSION, files=len(hashes), broken_link_files=sorted(links),
                manifest_sha256=sha256(manifest).hexdigest(), sha256=sha256(path.read_bytes()).hexdigest())


def _manifest(value):
    value = dict(value, channel=CHANNEL, **COMPATIBILITY)
    try:
        check_schema(value, package=True)
    except HubError as exc:
        raise ValueError("Schema 声明与兼容准备版不符") from exc
    _require((value["data_schema_min"], value["data_schema_max"], value.get("schema_version"),
              value.get("archive_schema_version")) == (5, 5, 5, 1), "Schema 冻结范围不符", "MANIFEST.json")
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode()


def build(output, *, source=ROOT):
    """从已选工作树构建并验包。仅成功时保留指定的新文件，不覆盖先前预演。"""
    output = _local(output)
    _require(output.suffix == ".zip" and not output.exists(), "须指定新的 ZIP 文件", output.name)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".test-bundle-") as folder:
        temp = Path(folder) / "candidate.zip"
        hashes = {}
        with zipfile.ZipFile(temp, "x") as archive:
            for name in sorted(FILES):
                file = _local(Path(source) / name, workspace=True)
                _require(file.is_file() and file.stat().st_size <= _MAX, "缺失或过大", name)
                data = file.read_bytes()
                _inspect(name, data)
                hashes[name] = sha256(data).hexdigest()
                archive.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
            archive.writestr(zipfile.ZipInfo("MANIFEST.json"), _manifest({"version": VERSION, "files": hashes}))
        report = verify(temp)
        temp.rename(output)
        return report


def _git(*args, data=None):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH="1",
               GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "--no-optional-locks", *args], cwd=ROOT, env=env, input=data,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=60).stdout


def audit_git():
    """只读索引和分支/标签可达对象。不读取工作树的个人目录，命中不输出正文。"""
    findings, blobs = defaultdict(set), defaultdict(set)
    tracked, historical = set(), set()
    commits = _git("rev-list", "--branches", "--remotes", "--tags").splitlines()

    def inventory(raw, paths):
        for entry in raw.split(b"\0"):
            if not entry:
                continue
            meta, name = entry.decode("utf-8").split("\t", 1)
            mode, middle, last = meta.split()
            paths.add(name)
            if _PRIVATE.search(name):
                findings["私人目录或文件"].add(name)
                continue
            if mode not in ("100644", "100755"):
                findings["链接或子模块"].add(name)
                continue
            if name.startswith("integrations/"):
                findings["历史接入片段"].add(name)
            blobs[last if middle == "blob" else middle].add(name)

    inventory(_git("ls-files", "--stage", "-z"), tracked)
    for commit in commits:
        inventory(_git("ls-tree", "-r", "-z", commit.decode()), historical)
    sizes = _git("cat-file", "--batch-check", data=("\n".join(blobs) + "\n").encode()).splitlines()
    small = []
    for row in sizes:
        oid, kind, size = row.decode().split()
        if kind != "blob" or int(size) > _MAX:
            findings["大文件待复核"].update(blobs[oid])
        else:
            small.append(oid)
    stream = io.BytesIO(_git("cat-file", "--batch", data=("\n".join(small) + "\n").encode()))
    for oid in small:
        actual, kind, size = stream.readline().decode().split()
        _require(actual == oid and kind == "blob", "对象不匹配", "Git")
        data = stream.read(int(size))
        _require(stream.read(1) == b"\n", "对象不完整", "Git")
        try:
            _inspect("Git", data)
        except (ValueError, zipfile.BadZipFile) as exc:
            findings[str(exc).split(" ", 1)[0] if type(exc) is ValueError else "压缩包待复核"].update(blobs[oid])

    # 新增的源文件若未进正清单，提醒集成人核对。测试单独检查，不随运行包分发。
    names = _git("ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "memhub", "addons/pet", "tests")
    candidates = set(filter(None, names.decode().split("\0")))
    for name in candidates:
        if _PRIVATE.search(name):
            findings["私人目录或文件"].add(name)
        elif name.startswith("tests/") and name.endswith(".py"):
            try:
                path = _local(name, test_file=True)
                _require(path.stat().st_size <= _MAX, "大文件", name)
                _inspect(name, path.read_bytes())
            except (OSError, ValueError):
                findings["测试样例待复核"].add(name)
        elif name not in FILES and name.endswith((".py", ".sql", ".js", ".css", ".html")):
            findings["未列入运行包的源码"].add(name)
    # Git 自动生成的源码压缩包与运行包是两个发布面。只报数量，不列出私人素材名。
    def excluded_art(paths):
        return sum(name.lower().endswith((".webp", ".png", ".svg", ".jpg", ".jpeg", ".ico"))
                   for name in paths - FILES)

    return dict(commits=len(commits), tracked_files=len(tracked), historical_names=len(historical),
                excluded_art=dict(index=excluded_art(tracked), untracked=excluded_art(candidates - tracked),
                                  history=excluded_art(historical)),
                objects=len(blobs), findings={k: sorted(v) for k, v in sorted(findings.items())})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="项目内 .test-* 目录下尚不存在的预演包路径")
    args = parser.parse_args()
    report = {"public_ready": False}
    try:
        report["git"] = audit_git()
        with tempfile.TemporaryDirectory(dir=ROOT, prefix=".test-release-") as folder:
            report["preview"] = build(args.output or Path(folder) / f"MemoBridge-{VERSION}-{CHANNEL}.zip")
    except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        report["error"] = str(exc) if type(exc) is ValueError else type(exc).__name__
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 2 if "error" in report else 0


if __name__ == "__main__":
    raise SystemExit(main())
