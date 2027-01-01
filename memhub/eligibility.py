"""一次请求的资格判断，与持久化 state 分开。"""
from collections import defaultdict
from contextlib import contextmanager, nullcontext
import json
import re

from .archive import TombstoneFilter
from .budget import fold_text
from .changes import effective_at_sql
from .ideas import ordinary_sql
from .lineage import edges, propagate_retractions, retracted_descendants
from .models import HubError, compact, now
from .search import OUTBOUND_SQL, tombstone_sql


@contextmanager
def checked_sources(hub, primary=None):
    """两库没有共同事务。主库序号、档案提交水位或授权改变时，拒绝交付本轮结果。"""
    archive = hub.archive

    def revision():
        with hub.db.read_strict() if primary is None else nullcontext(primary) as db:
            seq = db.execute("SELECT int_val FROM hub_meta WHERE key='change_seq'").fetchone()[0]
        # 本机映射按文件原子替换。复核文件身份，避免一次分页读取多个项目快照。
        try:
            info = hub.local_state.path.lstat()
            binding = info.st_ino, info.st_mtime_ns, info.st_size
        except FileNotFoundError:
            binding = None
        exists = archive.path.exists()
        return seq, binding, archive.grants() if exists else None, exists

    before = revision()
    with archive._read() if before[-1] else nullcontext() as watcher:
        if watcher is not None:
            version = watcher.execute("PRAGMA data_version").fetchone()[0]
        yield
        if primary is not None:
            # 仅接受本入口独占的只读连接。结束本轮快照，在同一连接复核 WAL 水位。
            primary.execute("ROLLBACK")
        changed = before != revision()
        if watcher is not None:
            # data_version 仅在同一连接的两个读事务间可比较。
            watcher.execute("ROLLBACK")
            changed |= watcher.execute("PRAGMA data_version").fetchone()[0] != version
        if changed:
            raise HubError("VERSION_CONFLICT", "读取期间依据或授权已变化，请重试")


def conflicted_mids(db):
    mids = set()
    for kind, key, left, right in db.execute("""SELECT entity_type,entity_key,
            json_extract(local_json,'$.memory.mid'),json_extract(remote_json,'$.memory.mid')
            FROM sync_conflict WHERE resolved_at IS NULL"""):
        if kind == "version_fork":
            mids.add(key)
        mids.update(mid for mid in (left, right) if mid)
    if mids:
        propagate_retractions(edges(db), mids, (), ())
    return mids


_CANCEL = re.compile(r"^(?:我(?:们)?|用户)?(?:已(?:经)?|决定|明确|现在|正式)*"
                     r"(?:取消|撤销|停止执行|不再执行|不再采用|废止|作废|取代|替换|更正)"
                     r"[：:\s]*(.*?)(?:了)?$")
_ACTION = re.compile(r"^(?:请|继续|今晚|今天|明天|立即|计划|准备|必须|按计划)*"
                     r"(?:执行|启动|运行|采用|进行|开始|安排|推进|完成|部署|发布|发送)(.+)$")


def cancellation(text):
    """直接陈述中的目标，疑问、引用和玩笑不能作为撤销授权。"""
    if re.search(r"玩笑|假如|假设|引用|转述|[“”「」『』\"]", text):
        return None
    clause = re.split(r"[。！，,；;!\n]", fold_text(text).strip(), 1)[0]
    if re.search(r"[?？]|[吗呢吧]$|是否|能否|要不要", clause):
        return None
    match = _CANCEL.fullmatch(clause)
    if match:
        return re.split(r"改为|更正为|替换为", match[1])[0].strip()
    match = re.fullmatch(r"(.+?)(?:已取消|已撤销|作废|不再执行)", clause)
    return match[1] if match else None


def _names(slot, title, body):
    names = {fold_text(x).strip() for x in (slot, title, body) if x}
    if slot and slot.startswith("task:"):
        names.add(slot[5:])
    action = _ACTION.fullmatch(fold_text(body).strip(" 。!.！"))
    if action:
        names.add(action[1])
    return names


def _cycles(signals):
    """只标出能沿显式更正引用回到自身的项。时间先后不能解开引用环。"""
    graph = {row["mid"]: refs for _, _, row, refs in signals if "mid" in row.keys() and refs}
    for mid, refs in graph.items():
        todo, seen = list(refs), set()
        while todo:
            node = todo.pop()
            if node == mid:
                yield mid
                break
            if node not in seen:
                seen.add(node)
                todo.extend(graph.get(node, ()))


class Eligibility:
    """先查全部相关修订和分叉，再把排除条件交给 FTS、计数和分页。"""

    def __init__(self, hub, db, scope=..., *, events=None, clock=None, stones=None):
        from .dreaming import Dreaming
        self.stones = hub.archive.tombstone_filter() if stones is None else stones
        clock = clock or now()
        self.visible = ordinary_sql() + " AND " + tombstone_sql(db, self.stones, clock=clock)
        self.local = self.visible
        # 本人显式回看允许查看已纠错、已撤回版本，但排除彻底清除的来源。
        self.history = ordinary_sql()
        if self.stones.purged:
            purged = TombstoneFilter(())
            purged.sources = self.stones.purged
            descendants = retracted_descendants(db, purged, source_only=True)
            db.create_function("memhub_purged", 6,
                               lambda mid, *args: mid in descendants or purged.blocks_memory(mid, *args),
                               deterministic=True)
            self.history += " AND NOT memhub_purged(m.mid,m.slot,v.vuid,v.title,v.body,v.evidence_json)"
        self.pending = conflicted_mids(db)
        self.invalid = set()
        self.corrections = defaultdict(list)
        self.signals = defaultdict(list)
        self.disputed = set()
        self.priority = set()
        if self.pending:
            for pair in db.execute("""SELECT local_json,remote_json FROM sync_conflict
                    WHERE resolved_at IS NULL AND entity_type IN ('version_fork','slot_collision')"""):
                for payload in map(json.loads, pair):
                    if payload and payload.get("versions"):
                        memory = payload["memory"]
                        self.disputed.add((memory["scope"], payload["versions"][-1]["body"]))
                        if memory["slot"]:
                            self.disputed.add((memory["scope"], memory["slot"]))
        # 派生项可在另一范围。核对来源时不能把来源项目的更正遗漏在查询范围外。
        links = edges(db)
        if links:
            # 本人管理库可找回旧导入的私有原文。行动、外发仍要求整条来源链有效。
            hidden = retracted_descendants(db, self.stones, source_only=True) if self.stones.sources else set()
            db.create_function("memhub_direct", 6,
                               lambda mid, *args: mid in hidden or self.stones.blocks_memory(mid, *args),
                               deterministic=True)
            self.local = f"""({self.visible} OR ({ordinary_sql()} AND m.visibility='private' AND
                NOT memhub_direct(m.mid,m.slot,v.vuid,v.title,v.body,v.evidence_json)))"""
        # reference_time 也用于已有记录的衰减评估，只对另行指定的生效时间做延期。
        future = {r[0] for r in db.execute("""SELECT c.mid FROM memory_change c JOIN current_version v
            ON v.mid=c.mid AND v.vuid=c.vuid WHERE c.effective_at>? AND c.effective_at<>c.recorded_at
            AND json_type(c.source_ref_json,'$.parent_vuid') IS NOT NULL""", (clock,))}
        self.invalid.update(future)
        if links:
            propagate_retractions(links, self.invalid, (), ())
        # 未决提示只核对范围、可见性与期限，不能由冲突时暂留的主链状态决定。
        visible = f"""m.archived_at IS NULL AND (v.expires_at IS NULL OR v.expires_at>?)
                    AND {self.visible}"""
        args = [clock]
        if scope is not ... and not links:
            visible += " AND m.scope IN (?, 'global')"
            args.append(scope)
        base = f"""SELECT m.mid,m.scope,m.slot,m.kind,m.constraint_level,v.vuid,
                v.title,v.body,v.actor,{effective_at_sql()} AS effective_at,v.evidence_json
            FROM memory m JOIN current_version v USING(mid)
            WHERE (m.kind IN ('handoff','decision') OR m.constraint_level='redline')
                AND {visible} AND {OUTBOUND_SQL}"""
        rows = db.execute(base + """ AND (m.constraint_level='redline' OR v.evidence_json<>'[]'
            OR v.body GLOB '*[取消撤停不废作替更]*')""", args).fetchall()
        redlines = {r["slot"] for r in rows if r["scope"] == "global" and r["slot"]
                    and r["constraint_level"] == "redline" and r["mid"] not in self.pending | self.invalid}
        protection = ""
        if redlines:
            db.create_function("memhub_protected", 1, redlines.__contains__, deterministic=True)
            protection = """ AND (m.scope='global' OR (m.constraint_level='redline' AND v.actor IN ('user','human'))
                OR m.state NOT IN ('active','implemented') OR NOT memhub_protected(m.slot))"""
            if links:
                self.invalid.update(r[0] for r in db.execute(f"""SELECT m.mid FROM memory m
                    JOIN current_version v USING(mid) WHERE NOT (1 {protection})"""))
                propagate_retractions(links, self.invalid, (), ())

        if events is None:
            events = Dreaming(hub).verified(... if links else scope) if hub.archive.path.exists() else ()
        for event in events:
            if (event["aid"] is not None or event["kind"] != "decision" or event["event_time"] > clock
                    or event["scope"] != "global" and event["slot"] in redlines):
                continue
            target = event["slot"] if event["action"] == "fade" else cancellation(event["text"])
            if target is not None:
                self.signals[event["scope"]].append((event["event_time"], target, event, ()))

        # 私有更正可以阻止旧行动，更正正文只在本机历史中显示。
        for row in rows:
            project = row["scope"]
            exception = (project != "global" and row["slot"] in redlines
                         and row["constraint_level"] == "redline" and row["actor"] in ("user", "human"))
            if row["mid"] in self.pending or row["mid"] in self.invalid or (
                    project != "global" and row["slot"] in redlines and not exception):
                self.disputed.update(((project, row["slot"]), (project, row["body"])))
                continue
            if row["constraint_level"] == "redline" and not exception:
                continue
            target = cancellation(row["body"])
            refs = {r["ref"].split(":")[-1] for r in json.loads(row["evidence_json"])
                    if r["kind"] in ("supersedes", "cancels", "replaces", "corrects")
                    or target is not None and r["kind"] in ("memory", "mid", "vuid", "version")}
            if target is not None or refs:
                self.signals[project].append((row["effective_at"], target, row, refs))

        # 原 vuid 经非语义修订仍指向同一行动；不能把已改正文的旧引用扩大到新决定。
        references = {ref for group in self.signals.values() for _, _, _, refs in group for ref in refs}
        if references:
            aliases = dict(db.execute(f"""SELECT v.vuid,v.mid FROM json_each(?) ids
                JOIN version v ON v.vuid=ids.value JOIN current_version h ON h.mid=v.mid
                WHERE v.body=h.body AND v.title=h.title AND v.evidence_json=h.evidence_json
                AND {effective_at_sql()}={effective_at_sql('h')}""",
                (compact(sorted(references)),)))
            for project, group in self.signals.items():
                for _, _, _, refs in group:
                    if refs:
                        refs.update({aliases[key] for key in refs if key in aliases})
                self.pending.update(_cycles(group))
                self.signals[project] = [event for event in group if "mid" not in event[2].keys()
                                         or event[2]["mid"] not in self.pending]

        actions = db.execute(base + f""" AND m.constraint_level<>'redline' {protection}
            AND m.scope IN (SELECT value FROM json_each(?))""",
            (*args, compact(list(self.signals)))) if self.signals else ()
        for row in actions:
            project, mid = row["scope"], row["mid"]
            if mid in self.pending or mid in self.invalid:
                self.disputed.add((project, row["body"]))
                continue
            names = _names(row["slot"], row["title"], row["body"])
            for stamp, target, source, refs in self.signals[project]:
                direct = mid in refs
                if stamp < row["effective_at"] or stamp == row["effective_at"] and not direct:
                    continue
                if direct or target in names or target in (mid, row["vuid"]):
                    self.invalid.add(mid)
                    self.disputed.add((project, row["body"]))
                    if "cid" in source.keys():
                        self.priority.add((source["cid"], source["text"]))
                        self.corrections[mid].append(dict(cid=source["cid"], text=source["text"], event_time=stamp))
                    else:
                        self.corrections[mid].append(dict(mid=source["mid"], vuid=source["vuid"],
                                                          text=source["body"], event_time=stamp))
                elif (_ACTION.match(row["body"]) and
                      ((target and len(target) >= 2 and target in row["body"])
                       or (not target and row["slot"] and source["slot"] == row["slot"]))):
                    self.pending.add(mid)
                    self.disputed.add((project, row["body"]))
        for mids in (self.invalid, self.pending):
            if mids:
                propagate_retractions(links, mids, (), ())

        current = ""
        denied = self.invalid | self.pending
        if denied:
            db.create_function("memhub_denied", 1, denied.__contains__, deterministic=True)
            current += " AND NOT memhub_denied(m.mid)"
        current += protection
        self.sql = self.visible + current
        self.local += current
        self.notice = {}
        if links and scope is not ...:
            visible += " AND m.scope IN (?, 'global')"
            args.append(scope)
        if self.pending and db.execute(f"""SELECT 1 FROM memory m JOIN current_version v USING(mid)
                WHERE m.mid IN (SELECT value FROM json_each(?)) AND {visible} LIMIT 1""",
                (compact(sorted(self.pending)), *args)).fetchone():
            self.notice = dict(unresolved_notice="存在未决冲突，相关行动已暂停，请先核对。")

    def browse_sql(self, status):
        if status in ("archived", "recent_activity"):
            return self.visible
        return self.local if status is None else self.sql

    def accepts_text(self, scope, text, event_time, slot=None):
        if (scope, text) in self.disputed or slot and (scope, slot) in self.disputed:
            return False
        if cancellation(text) is not None:
            return True
        names = _names(slot, None, text)
        return not any(target in names and (not event_time or stamp > event_time)
                       for stamp, target, _, _ in self.signals.get(scope, ()))

    def status(self, row):
        if row["superseded_by_vid"]:
            return "invalidated"
        if self.stones.blocks_memory(*(row[k] for k in ("mid", "slot", "vuid", "title", "body", "evidence_json"))):
            return "invisible"
        if row["mid"] in self.pending:
            return "needs_review"
        if (row["mid"] in self.invalid or row["archived_at"]
                or row["expires_at"] and row["expires_at"] <= now()):
            return "invalidated"
        if row["state"] not in ("active", "implemented"):
            return "needs_review" if row["state"] == "considering" else "invalidated"
        return "eligible" if row["usable"] else "invalidated"
