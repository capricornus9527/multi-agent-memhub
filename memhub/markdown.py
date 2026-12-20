"""Markdown 视图。只有标题、标签和正文允许回写。"""
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import re

from .models import HubError, KINDS, line, validate_body, validate_tags

BEGIN = "<!-- MEMHUB:BEGIN -->"
END = "<!-- MEMHUB:END -->"


def digest(raw):
    return sha256(raw).hexdigest() if raw is not None else None


def relative_path(row):
    scope, kind, mid = row["scope"], row["kind"], row["mid"]
    if kind not in KINDS or not re.fullmatch("[0-9a-f]{32}", mid):
        raise HubError("INVALID_MD", "非法类型或记忆 ID")
    # 避免盘符、路径穿越、设备名及 Windows 忽略大小写导致的作用域碰撞。
    name = re.sub(r"[^\w-]+", "-", scope)[:40]
    directory = "global" if scope == "global" else f"{name}-{digest(scope.encode())[:12]}"
    return Path(directory, kind, f"{mid}.md")


def fields(row):
    return {"title": row["title"], "tags": json.loads(row["tags_json"]), "body": row["body"]}


def header(row, vid):
    slot = f" {row['slot']}" if row["slot"] else ""
    return (f"<!-- memhub:v1 mid={row['mid']} base={vid} -->\n"
            f"- scope: {row['scope']}\n- kind: {row['kind']}\n- slot:{slot}\n\n")


def render(row):
    values = fields(row)
    tags = " " + ", ".join(values["tags"]) if values["tags"] else ""
    return (header(row, row["vid"]) + f"# {values['title']}\n- tags:{tags}\n\n"
            f"{BEGIN}\n{values['body']}\n{END}\n").encode()


def parse(raw, row, base_vid):
    text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    prefix = header(row, base_vid)
    if not text.startswith(prefix):
        raise HubError("INVALID_MD", "记忆 ID、基线版本或受控元数据不符")
    lines = text[len(prefix):].split("\n", 4)
    if (len(lines) != 5 or not lines[0].startswith("# ") or not lines[1].startswith("- tags:")
            or lines[2] or lines[3] != BEGIN or not lines[4].removesuffix("\n").endswith("\n" + END)):
        raise HubError("INVALID_MD", "标题、标签或正文块标记损坏")
    tags = lines[1][7:].strip()
    body = lines[4].removesuffix("\n").removesuffix("\n" + END)
    return {"title": line(lines[0][2:], "title", 512), "tags": validate_tags(tags.split(",") if tags else []),
            "body": validate_body(body)}


def render_index(rows):
    def label(value):
        return re.sub(r"([\\[\]*_`])", r"\\\1", escape(value))

    lines = ["# 忆桥 MemoBridge", "", "> 此索引由数据库生成。手工修改不会回写。"]
    group = None
    for row in rows:
        key = (row["scope"], row["kind"])
        if group != key:
            lines.extend(["", f"## {label(key[0])} / {key[1]}", ""])
            group = key
        lines.append(f"- [{label(row['title'])}]({relative_path(row).as_posix()})")
    return ("\n".join(lines) + "\n").encode()
