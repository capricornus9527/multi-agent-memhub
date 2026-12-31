"""显式、只读的证据核验。行段从 1 开始，含两端，按 LF 拼接，不含末尾换行。"""
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess

from .models import compact, meta_revision, now
from .scope import normalize_workspace_path

MATCH = "MATCH"
MISMATCH = "MISMATCH"
NOT_FOUND = "NOT_FOUND"
UNVERIFIABLE = "UNVERIFIABLE"
INVALID_REFERENCE = "INVALID_REFERENCE"
_COMMIT = re.compile(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})")
_HASH = re.compile(r"(?:sha256:)?([a-fA-F0-9]{64})")
_MAX_FILE = 8 * 1024 * 1024


def _git(root, *args, data=b""):
    # 不向上搜索父仓库，不刷新索引或按需拉取缺失对象。
    if not root or not normalize_workspace_path(str(Path(root) / ".git")):
        return None
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_NO_LAZY_FETCH="1",
               GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1")
    try:
        return subprocess.run(["git", "--git-dir=.git", *args], cwd=root, env=env, timeout=2,
                              input=data, capture_output=True, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def git_freshness(workspace_path, expected_commit=None):
    """用 HEAD 变化作为复查提示，不据此判定历史提交失效。"""
    root = normalize_workspace_path(str(workspace_path))
    result = _git(root, "rev-parse", "--verify", "HEAD")
    head = result.stdout.strip().decode("ascii", "replace") if result and not result.returncode else None
    if not head or not _COMMIT.fullmatch(head):
        return dict(head=None, changed=None)
    return dict(head=head, changed=None if not expected_commit else head != expected_commit.lower())


def _file(item, root):
    ref = item["ref"]
    match = re.fullmatch(r"(.+?)#L(\d+)(?:-L?(\d+))?", ref)
    start, end = item.get("start_line"), item.get("end_line")
    if match:
        if start is not None or end is not None:
            return INVALID_REFERENCE
        ref, first, last = match.groups()
        start, end = int(first), int(last or first)
    elif "#L" in ref:
        return INVALID_REFERENCE
    if start is not None and end is None:
        end = start
    if (start is not None or end is not None) and not (
            type(start) is int and type(end) is int and 1 <= start <= end):
        return INVALID_REFERENCE
    path = PureWindowsPath(ref)
    if (path.anchor or not path.parts or ".." in path.parts or ":" in ref
            or any(p.endswith((" ", ".")) or PureWindowsPath(p).is_reserved() for p in path.parts)):
        return INVALID_REFERENCE
    if item["kind"] in ("lines", "snippet") and start is None:
        return INVALID_REFERENCE
    for key in ("digest", "snippet_hash"):
        if key in item and (not isinstance(item[key], str) or not _HASH.fullmatch(item[key])):
            return INVALID_REFERENCE
    if not root:
        return UNVERIFIABLE
    try:
        target = Path(root)
        for part in path.parts:
            target /= part
            info = target.lstat()
            if target.is_symlink() or target.is_junction() or getattr(info, "st_file_attributes", 0) & 1024:
                return INVALID_REFERENCE
        if not target.is_file() or info.st_nlink > 1 or not target.resolve().is_relative_to(root):
            return INVALID_REFERENCE
        if info.st_size > _MAX_FILE:
            return UNVERIFIABLE
        with target.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                return UNVERIFIABLE
            data = stream.read(_MAX_FILE + 1)
            if len(data) != info.st_size or os.fstat(stream.fileno()).st_mtime_ns != info.st_mtime_ns:
                return UNVERIFIABLE
    except FileNotFoundError:
        return NOT_FOUND
    except (OSError, ValueError):
        return UNVERIFIABLE
    snippet = data
    if start is not None:
        lines = data.splitlines()
        if end > len(lines):
            return NOT_FOUND
        snippet = b"\n".join(lines[start - 1:end])
    if not ("digest" in item or "snippet_hash" in item):
        return UNVERIFIABLE
    # 同时提供时 digest 指整文件，单独提供时指引用本身。
    for key, value in (("digest", data if "snippet_hash" in item else snippet), ("snippet_hash", snippet)):
        if key in item and _HASH.fullmatch(item[key]).group(1).lower() != sha256(value).hexdigest():
            return MISMATCH
    return MATCH


def _session(item, revisions):
    """旧映射只能核验会话修订。核验发言时，值须为获准读取的完整回合页。"""
    ref = item["ref"]
    expected = item.get("source_revision", item.get("revision", item.get("digest")))
    if any(not isinstance(item[k], str) or not item[k].strip() or item[k] != expected
           for k in ("revision", "source_revision", "digest") if k in item):
        return INVALID_REFERENCE
    seq, role = item.get("seq"), item.get("role")
    if "role" in item and role not in ("user", "assistant"):
        return INVALID_REFERENCE
    if "seq" in item and (type(seq) is not int or not 1 <= seq <= 2**31 - 1):
        return INVALID_REFERENCE
    if "snippet_hash" in item and (not isinstance(item["snippet_hash"], str)
                                   or not _HASH.fullmatch(item["snippet_hash"])):
        return INVALID_REFERENCE
    if item.get("match_source", "raw") != "raw" or item.get("match_kind", "literal") != "literal":
        return UNVERIFIABLE
    if revisions is None or not expected:
        return UNVERIFIABLE
    if ref not in revisions:
        return NOT_FOUND
    page = revisions[ref]
    source = page.get("conversation", page) if isinstance(page, dict) else {}
    if not isinstance(source, dict) or ("cid" in source and source["cid"] != ref):
        return MISMATCH
    actual = page if isinstance(page, str) else source.get("revision")
    if not isinstance(actual, str) or not actual:
        return UNVERIFIABLE
    if actual != expected:
        return MISMATCH
    if item["kind"] == "session_revision" and not any(
            k in item for k in ("seq", "role", "snippet_hash", "match_source")):
        return MATCH
    if not seq or not role or not isinstance(page, dict) or not source.get("full_text_available", True):
        return UNVERIFIABLE
    if "conversation" not in page or source.get("cid") != ref:
        return UNVERIFIABLE
    turns = page.get("turns")
    if not isinstance(turns, list):
        return UNVERIFIABLE
    found = [t for t in turns if isinstance(t, dict) and type(t.get("seq")) is int and t["seq"] == seq]
    if len(found) != 1:
        return UNVERIFIABLE
    turn = found[0]
    if turn.get("role") != role:
        return MISMATCH
    text = turn.get("text")
    if not isinstance(text, str) or turn.get("partial") or turn.get("text_offset"):
        return UNVERIFIABLE
    # 对齐 archive._index 中 turns.snippet_hash 的既有规范，原文不做 NFKC。
    digest = sha256(compact(text).encode()).hexdigest()
    if turn.get("snippet_hash") != digest:
        return MISMATCH if "snippet_hash" in turn else UNVERIFIABLE
    if "snippet_hash" in item and _HASH.fullmatch(item["snippet_hash"]).group(1).lower() != digest:
        return MISMATCH
    if "confirmed_by_seq" in item or "confirmed_by_role" in item:
        if type(item.get("confirmed_by_seq")) is not int or item["confirmed_by_seq"] <= seq:
            return INVALID_REFERENCE
        confirmation = dict(kind="session", ref=ref, revision=expected,
                            seq=item.get("confirmed_by_seq"), role=item.get("confirmed_by_role"))
        return _session(confirmation, revisions)
    return MATCH


def verify_evidence(item, workspace_path=None, *, session_revisions=None):
    """一次仅核验一个引用。会话只接受调用方已经获准取得的修订映射。"""
    if not isinstance(item, dict):
        return INVALID_REFERENCE
    ref, kind = item.get("ref"), item.get("kind")
    if not isinstance(ref, str) or not ref.strip() or len(ref) > 1024 or any(c in ref for c in "\0\r\n"):
        return INVALID_REFERENCE
    if kind in ("session", "session_revision"):
        return _session(item, session_revisions)
    root = normalize_workspace_path(str(workspace_path))
    if kind in ("file", "lines", "snippet"):
        return _file(item, root)
    if kind in ("git", "commit", "git_commit"):
        expected = item.get("digest")
        if ((ref != "HEAD" and not _COMMIT.fullmatch(ref))
                or expected is not None and (not isinstance(expected, str) or not _COMMIT.fullmatch(expected))):
            return INVALID_REFERENCE
        if ref == "HEAD":
            ref = git_freshness(root)["head"]
            if not ref or not expected:
                return UNVERIFIABLE
        proc = _git(root, "cat-file", "--batch-check=%(objecttype)", data=(ref + "\n").encode())
        if not proc or proc.returncode:
            return UNVERIFIABLE
        if proc.stdout.strip().endswith(b" missing"):
            return NOT_FOUND
        if proc.stdout.strip() != b"commit":
            return INVALID_REFERENCE
        return MISMATCH if expected and ref.lower() != expected.lower() else MATCH
    return INVALID_REFERENCE


def verify_evidence_json(raw, workspace_path=None, *, session_revisions=None):
    try:
        items = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return [INVALID_REFERENCE]
    if not isinstance(items, list):
        return [INVALID_REFERENCE]
    return [verify_evidence(item, workspace_path, session_revisions=session_revisions) for item in items]


def skill_sources(hub, scope, refs):
    """只读绑定当前项目的原始版本。重新核对撤回、派生链、元数据及文件证据。"""
    from .lineage import source_edges
    from .local_state import project_binding

    local = hub.local_state.project_snapshot()
    if scope in local["archived_scopes"]:
        return None
    workspace = project_binding(local, scope)["workspace_path"]
    sources = []
    with hub.db.read_strict() as db:
        active = hub._active_sql(db)
        for ref in refs:
            row = db.execute(f"""SELECT m.*,v.title,v.vuid,v.evidence_json
                FROM memory m JOIN current_version v USING(mid)
                WHERE m.mid=? AND v.vuid=? AND m.scope=? AND m.state='active' AND {active}""",
                             (ref["mid"], ref["vuid"], scope, now())).fetchone()
            if not row:
                return None
            chain = set()
            for _, raw in source_edges(db, row["mid"]):
                parent = json.loads(raw)
                chain.update((parent["mid"], parent["vuid"]))
            evidence = json.loads(row["evidence_json"])
            chain.update(item["ref"] for item in evidence)
            sources.append(dict(mid=row["mid"], vuid=row["vuid"], title=row["title"],
                                meta=meta_revision(row), evidence=evidence, source_refs=sorted(chain)))
    for source in sources:
        for item in source["evidence"]:
            if not workspace or verify_evidence(item, hub.runtime.external(workspace)) != MATCH:
                return None
    return sources
