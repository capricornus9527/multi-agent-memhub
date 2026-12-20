"""工作室的原创 MIT 小剧场与本地亲密度账本。时间线的偏移从开演时算起。"""
from itertools import combinations
import random
import re

from memhub import platforms
from memhub.config import runtime
from memhub.models import HubError, invalid
from . import protocol


TRIGGERS = ("idle", "delegate_supervise", "done", "quota_low", "pat")
COUNTERS = ("rounds", "pats", "shakes")
# 道具和说话习惯由角色决定；任意两位都能互相接话。
_VOICES = {
    "codex": ("折叠键盘", "我把测试补上了。"),
    "antigravity": ("星图", "那颗跑偏的星星我去追。"),
    "claude": ("铅笔盒", "边界条件我再读一遍。"),
    "dsh": ("算盘", "等一下，这笔账还能省一格。"),
    "glm": ("方格本", "我画个流程给大家看。"),
    "qwen": ("词典", "我来给它挑个顺口的名字。"),
    "kimi": ("长书签", "上一页的伏笔对上了。"),
    "grok": ("响板", "这回的反例可接好了。"),
    "doubao": ("点心袋", "开会也得分一块饼干呀。"),
    "minimax": ("节拍器", "给我两拍，下一幕马上来。"),
}
_ALIASES = {"gpt": "codex", "gemini": "antigravity", "deepseek": "dsh"}
_EVENTS = {
    "delegate_supervise": (("工单到了，谁来接第一棒？", "delegating", "📋"),
                          ("我接。验收条件先放在这里。", "reading", "📌")),
    "done": (("交付啦！最后一行也染成绿色了。", "proud", "✨"),
             ("这次的掌声给你，椅背也给你靠。", "happy", "👏")),
    "quota_low": (("额度条有点短，我先把进度夹在这页。", "tired", "💭"),
                  ("去歇一会儿，我守着书签。", "coaxed", "💚")),
    "pat": (("刚摸完我的头，发梢都翘起来了。", "pat", "💕"),
            ("手还有空吗？我也排个队。", "puffed", "🐾")),
}


def workload_line(level, count, labels, peak):
    """仅用当前角色的公开平台名和任务数生成短气泡。"""
    if level == 2:
        if len(labels) >= 2:
            return f"{labels[0]} 和 {labels[1]} 两边都在催我，要分身啦！"
        return "两个任务一起跑，笔尖都要冒烟啦！"
    if level == 3:
        return f"{count} 个任务挤在一起，先接住哪一个呀？"
    if level == 4:
        return f"同时忙 {count} 个任务，眼前都在转圈圈……"
    if level == 5:
        return f"呼……刚才的 {peak} 个任务总算全部搞定，先坐下喘口气～"
    return ""


def _valid_id(value):
    try:
        return platforms.validate_platform_id(value)
    except HubError:
        return None


def social_summary(root):
    raw = protocol._read_object(protocol.pet_dir(root) / "social.json")
    characters, hearts = {}, {}
    actors = raw.get("characters")
    if isinstance(actors, dict):
        for actor, stats in actors.items():
            if _valid_id(actor) and isinstance(stats, dict):
                characters[actor] = {k: stats[k] if type(stats.get(k)) is int and stats[k] >= 0 else 0
                                     for k in COUNTERS}
    pairs = raw.get("hearts")
    if isinstance(pairs, dict):
        for pair, score in pairs.items():
            ids = pair.split("+")
            if (len(ids) == 2 and ids[0] < ids[1] and all(_valid_id(i) for i in ids)
                    and type(score) is int and 0 <= score <= 10):
                hearts[pair] = score
    return dict(characters=characters, hearts=hearts)


def record_counter_locked(root, actor, counter):
    """与事件发布共用配置锁，多个窗口和 MCP 进程不会丢更新。"""
    if counter == "rounds":
        try:
            cards = platforms._read(runtime(root).user_root)
            actor = next((card["id"] for card in cards.values() if card["agent"] == actor), actor)
        except (HubError, ValueError, OSError):
            pass  # 未能解析的平台注册表不阻断已发布的完成事件。
    if not _valid_id(actor):
        return
    summary = social_summary(root)
    stats = summary["characters"].setdefault(actor, dict.fromkeys(COUNTERS, 0))
    stats[counter] += 1
    protocol.atomic_write_json(protocol.pet_dir(root) / "social.json", summary)


def record_social(root, actor, counter):
    platforms.validate_platform_id(actor)
    if counter not in COUNTERS:
        invalid("互动计数无效")
    if not protocol.is_enabled(root):
        return False
    with protocol._switch_lock(protocol.pet_dir(root), 2):
        if not protocol.is_enabled(root):
            return False
        record_counter_locked(root, actor, counter)
    return True


def _meeting_tier(root, cast):
    keys = ["+".join(pair) for pair in combinations(sorted(cast), 2)]
    if not keys:
        return 0
    if protocol.is_enabled(root):
        with protocol._switch_lock(protocol.pet_dir(root), 2):
            summary = social_summary(root)
            hearts = summary["hearts"]
            scores = [hearts.get(k, 0) for k in keys]
            if protocol.is_enabled(root) and min(scores) < 10:
                for key, score in zip(keys, scores):
                    hearts[key] = min(10, score + 1)
                protocol.atomic_write_json(protocol.pet_dir(root) / "social.json", summary)
    else:
        hearts = social_summary(root)["hearts"]
        scores = [hearts.get(k, 0) for k in keys]
    return min(scores) // 4


def _voice(actor):
    return _VOICES.get(_ALIASES.get(actor, actor), ("便签本", "我把刚才的点子记下了。"))


def _local_lines(cast, trigger, tier):
    a = cast[0]
    a_prop, a_voice = _voice(a)
    if trigger != "idle":
        lines = [dict(platform=actor, text=text, pose=pose, emotion=emotion)
                 for actor, (text, pose, emotion) in zip(cast, _EVENTS[trigger])]
    elif len(cast) == 1:
        lines = [dict(platform=a, text=a_voice, pose="thinking", emotion="💭")]
    else:
        b = cast[1]
        b_prop, b_voice = _voice(b)
        if len(cast) > 2:
            scene = [(a, random.choice(("茶歇开始，今天每个人带来一个点子。",
                                        "给这班椅子上的乘客递个话筒，下一站干什么？")), "asking", "🎤"),
                     (b, b_voice, "happy", "💡")]
        else:
            exchanges = (
                [[(a, f"我带了{a_prop}。这半张椅子有人坐吗？", "asking", "👋"),
                  (b, f"请坐。我把{b_prop}往里挪一挪。", "happy", "🌱")],
                 [(a, f"你在等谁？{b_prop}都在椅子上占好座了。", "asking", "❔"),
                  (b, "等一个能帮我扶稳椅子的人。你一坐下，刚好平了。", "happy", "🌿")]],
                [[(a, f"咦，我的{a_prop}旁边怎么多了个{b_prop}？", "surprised", "❔"),
                  (b, "给它找个搭档呀，难道只有我们能组队？", "proud", "✨"),
                  (a, "它俩要是开会，纪要可归你写。", "hum", "🎵")],
                 [(a, f"借一下{b_prop}？我保证开会前还你。", "asking", "📝"),
                  (b, "你上次也是这么借走我半个下午的。", "puffed", "⌛"),
                  (a, "这次开会的议题就是怎么准时散会。", "proud", "✨")]],
                [[(a, f"光听{b_prop}碰到椅背的声音，我就知道你来了。", "happy", "💛"),
                  (b, f"老位置，老搭档。{b_voice}", "coaxed", "💕")],
                 [(a, f"今天带了两套{a_prop}。猜猜另一套给谁？", "proud", "🎁"),
                  (b, f"我也带了两份{b_prop}。咱俩什么时候开始共用购物清单了？", "surprised", "💕")]],
            )
            scene = random.choice(exchanges[tier])
        lines = [dict(platform=i, text=text, pose=pose, emotion=emotion) for i, text, pose, emotion in scene]
    for actor in cast[2:]:
        lines.append(dict(platform=actor, text=_voice(actor)[1], pose="thinking", emotion="💡"))
    return lines


def timeline(lines, cast):
    """校验不受信的模型或本地剧本；长度和播放时序由本机决定。"""
    if not isinstance(lines, list) or not len(cast) <= len(lines) <= max(3, len(cast) + 1):
        raise ValueError("台词数量与角色不匹配")
    result, spoken, delay = [], set(), 0
    for line in lines:
        if not isinstance(line, dict) or line.get("platform") not in cast:
            raise ValueError("未知的发言者")
        value = line.get("text")
        if not isinstance(value, str):
            raise ValueError("台词需要文本")
        text = "".join(c for c in " ".join(value.split()) if c.isprintable())[:120]
        if not text:
            raise ValueError("台词不能为空")
        pose = line.get("pose", "idle")
        if not isinstance(pose, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", pose):
            pose = "idle"
        emotion = line.get("emotion", "")
        if not isinstance(emotion, str) or len(emotion) > 12 or any(not c.isprintable() for c in emotion):
            emotion = ""
        duration = min(11000, 2200 + len(text) * 115)
        result.append(dict(platform=line["platform"], text=text, pose=pose, emotion=emotion,
                           delay_ms=delay, duration_ms=duration))
        spoken.add(line["platform"])
        delay += duration
    if spoken != set(cast):
        raise ValueError("台词须覆盖在场角色")
    return result


def _custom(root, cast, trigger, tier):
    scripts = protocol._read_object(protocol.pet_dir(root) / "custom_dialogues.json").get("scripts")
    if not isinstance(scripts, list):
        return None
    matches = []
    for script in scripts:
        if not isinstance(script, dict) or script.get("trigger", "idle") != trigger:
            continue
        actors = script.get("cast", cast)
        if (not isinstance(actors, list) or not all(isinstance(a, str) for a in actors)
                or set(actors) != set(cast) or script.get("tier", tier) != tier):
            continue
        try:
            matches.append(timeline(script.get("lines"), cast))
        except ValueError:
            continue
    return random.choice(matches) if matches else None


def pick_dialogue(root, cast_ids, *, trigger="idle", prefer_llm=False, opener=None):
    if trigger not in TRIGGERS:
        invalid("未知的对话触发事件")
    protocol._validate_preference("stage_cast", cast_ids)
    cast = cast_ids or ["codex", "antigravity"]
    tier = _meeting_tier(root, cast)
    if prefer_llm is True and protocol.is_enabled(root):
        from .llm_chat import generate_timeline
        generated = generate_timeline(root, cast, trigger, tier, opener=opener)
        if generated:
            return dict(source="llm", timeline=generated)
    lines = _custom(root, cast, trigger, tier) or timeline(_local_lines(cast, trigger, tier), cast)
    return dict(source="local", timeline=lines)
