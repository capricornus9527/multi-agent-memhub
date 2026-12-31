"""仅供用户打开的个人摘要。唯一输出是可丢弃的本地展示缓存。"""
from hashlib import sha256
import json

from .archive import TombstoneFilter
from .config import data_path
from .coordination import read_state, save_state
from .db import file_lock
from .dreaming import Dreaming
from .models import HubError, compact, now


def _sources(hub):
    # 主库 actor 是代写入口，来源类别按关联的会话逐一核验。
    with hub.db.read() as db:
        allowed = hub._active_sql(db)
        rows = db.execute(f"""
            SELECT m.mid,m.slot,m.visibility,v.vuid,v.title,v.body,v.evidence_json
            FROM memory m JOIN current_version v USING(mid)
            WHERE m.scope='global' AND m.archived_at IS NULL AND m.state='active'
              AND m.kind IN ('preference','fact','decision')
              AND coalesce(m.slot,'') NOT GLOB 'prompt.*'
              AND coalesce(m.slot,'') NOT GLOB 'portfolio.*'
              AND lower(v.actor) NOT IN ('machine','subagent','relay','unknown','steward')
              AND {allowed}
            ORDER BY m.slot IS 'user_card' DESC, m.slot GLOB 'profile.*' DESC,
                     v.importance DESC,v.created_at DESC,m.mid""", (now(),)).fetchall()
    evidence = {row["vuid"]: {item["ref"] for item in json.loads(row["evidence_json"])
                              if item["kind"] in ("conversation", "cid", "archive", "chat")}
                for row in rows}
    archive = hub.archive
    allowed, blocked = set(), set()
    tombstones = TombstoneFilter(())
    if archive.path.exists():
        grants = archive.grants()
        with archive._read() as db:
            allowed = {cid for cid, platform in db.execute("""
                SELECT cid,platform FROM conversations WHERE cid IN (SELECT value FROM json_each(?))
                AND origin_kind='user' AND status IN ('active','archived')""",
                (compact(sorted(set().union(*evidence.values()))),))
                       if platform in grants}
            stones = db.execute("SELECT kind,target_key,fingerprint,reason FROM tombstones").fetchall()
            tombstones = TombstoneFilter(stones)
            blocked = {(stone["target_key"], stone["fingerprint"]) for stone in stones
                       if stone["kind"] != "retracted_belief"}

    for row in rows:
        if tombstones.blocks_memory_belief(row["mid"], row["slot"], row["vuid"], row["title"], row["body"]):
            continue
        digest = sha256(row["body"].encode()).hexdigest()
        encoded_digest = sha256(compact(row["body"]).encode()).hexdigest()
        versions = ("", row["vuid"], digest, row["body"], encoded_digest)
        if any((key, fingerprint) in blocked
               for key in (row["mid"], row["slot"], row["title"], *versions[1:])
               for fingerprint in versions):
            continue
        cids = evidence[row["vuid"]]
        refs = [dict(mid=row["mid"], cid=cid) for cid in sorted(cids & allowed)
                if not any((cid, fp) in blocked for fp in versions)]
        if cids and not refs:
            continue
        yield dict(vuid=row["vuid"], visibility=row["visibility"], heading=row["title"],
                   paragraph=" ".join(row["body"].split()), sources=refs or [dict(mid=row["mid"])])

    # 只读跨会话整合后的有效个人线索，项目细节留在项目页。
    dreams = Dreaming(hub)
    headings = {"fact": "个人背景", "decision": "近期决定", "experience": "个人经验"}
    for scope in ("global", None):
        for clue in dreams.current(scope):
            yield dict(vuid=clue["vuid"], visibility="private", heading=headings[clue["kind"]],
                       paragraph=clue["text"], sources=[dict(cid=clue["cid"])])


def _section(source, executor):
    heading, paragraph = source["heading"], source["paragraph"]
    if len(paragraph) > 220:
        paragraph = paragraph[:219] + "…"
    elif paragraph and paragraph[-1] not in "。！？.!?":
        paragraph += "。"
    if executor and source["visibility"] == "shareable":
        try:
            polished = executor(dict(heading=heading, paragraph=paragraph))
        except Exception:
            # 可选润色失败不阻断阅读，也不把执行器错误内容带入缓存。
            polished = None
        if isinstance(polished, str) and 0 < len(polished.strip()) <= 300:
            paragraph = " ".join(polished.split())
    return dict(heading=heading, paragraph=paragraph, sources=source["sources"])


def build_about_me(hub, *, executor=None):
    """按需生成。可选 executor 接受 heading、paragraph 字典，仅返回润色后的段落文本。"""
    path = data_path(hub.root, "data", "steward", "about_me_cache.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_suffix(".lock")):
        sources = list(_sources(hub))
        rev = sha256(compact(sources).encode()).hexdigest()
        try:
            cached = read_state(path)
        except HubError as exc:
            if exc.code != "RECOVERY_REQUIRED":
                raise
            cached = None
        if cached and cached.get("source_rev") == rev:
            return cached
        sections = [_section(source, executor) for source in sources[:12]]
        # 润色期间可能已发生纠正或撤权，丢弃过时段落，直接本地重算。
        if executor:
            latest = list(_sources(hub))
            if latest != sources:
                rev = sha256(compact(latest).encode()).hexdigest()
                sections = [_section(source, None) for source in latest[:12]]
        overview = ("这里汇总了" + "、".join(s["heading"] for s in sections[:3])
                    + ("等主题。" if len(sections) > 3 else "。")) if sections else "目前还没有可展示的个人记忆。"
        result = dict(source_rev=rev, updated_at=now(), overview=overview, sections=sections)
        save_state(path, result)
        return result
