"""Qoder CN 只读状态、SDK 额度与本地回合积分。"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import sys
import time

if __package__:
    from . import _common
else:
    if sys.flags.isolated:
        from memhub.config import ensure_pet_importable
        ensure_pet_importable()
    import _common

from addons.pet.collectors import _cockpit_reader, _event_time, _plain_file
from addons.pet.protocol import clean_metadata, permission


_STATES = {
    "active": "working", "pending": "working", "running": "working", "streaming": "working",
    "in_progress": "working", "working": "working", "completed": "done", "done": "done",
    "success": "done", "idle": "idle", "canceled": "idle", "cancelled": "idle",
    "failed": "error", "error": "error", "interrupted": "error", "aborted": "error",
}


def _amount(value):
    return type(value) in (int, float) and 0 <= value < 1e18


def _stamp(value):
    stamp = _event_time(value, 0)
    return stamp / 1000 if stamp > 1e11 else stamp


def _runs(connection, now):
    rows = connection.execute("""
        SELECT m.session_id, m.turn_id, s.model, m.status, m.updated_at
        FROM chat_session_messages m JOIN chat_sessions s ON s.session_id=m.session_id
        WHERE m.turn_id IS NOT NULL AND m.role='assistant' AND s.deleted_at IS NULL
        ORDER BY m.updated_at DESC, m.sequence DESC LIMIT 256""").fetchall()
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_session_active_turns'").fetchone():
        rows += connection.execute("""
            SELECT t.session_id, t.turn_id, s.model, 'working', t.observed_at
            FROM chat_session_active_turns t JOIN chat_sessions s ON s.session_id=t.session_id
            WHERE s.deleted_at IS NULL ORDER BY t.observed_at DESC LIMIT 32""").fetchall()
    runs = {}
    for session, turn, model, status, timestamp in rows:
        session, turn = clean_metadata(session), clean_metadata(turn)
        stamp, state = _stamp(timestamp), _STATES.get(status)
        if not session or not turn or not state or not 0 < stamp <= now:
            continue
        key = session, turn
        if key in runs and runs[key]["updated_at"] >= stamp:
            continue
        if state == "working" and now - stamp >= 180:
            state = "idle"
        runs[key] = dict(session_id=session, run_id=turn, model=clean_metadata(model, model=True),
                         state=state, tool="", updated_at=stamp)
    return sorted(runs.values(), key=lambda r: r["updated_at"], reverse=True)[:32]


def _cli_usage(binary, directory):
    """复用 SDK 的 stdio 控制请求，依次完成初始化和 get_usage_info，无聊天输入。"""
    argv = [binary, "--print", "--output-format", "stream-json", "--input-format", "stream-json",
            "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "",
            "--disable-builtin-skills"]
    # 继承进程环境中的认证。SDK 未提供将现有文件登录目录强制设为只读的开关；
    # 启动缓存和日志使用临时目录，缺少可用的进程认证时由本地回合积分回退。
    env = dict(os.environ, HOME=directory, USERPROFILE=directory, QODER_CLI_HOME=directory,
               QODER_CONFIG_DIR=directory, QODERCN_CLI_HOME=directory, QODERCN_CONFIG_DIR=directory,
               QODER_LOG_DIR=directory, XDG_CONFIG_HOME=directory, XDG_CACHE_HOME=directory)
    deadline = time.monotonic() + 2
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          cwd=directory, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        try:
            os.set_blocking(process.stdout.fileno(), False)
            pending = bytearray()
            total = 0
            for method in ("initialize", "get_usage_info"):
                req = dict(type="control_request", request_id=method, request=dict(type=method, subtype=method))
                process.stdin.write(json.dumps(req).encode("ascii") + b"\n")
                process.stdin.flush()
                while time.monotonic() < deadline:
                    try:
                        block = os.read(process.stdout.fileno(), 65536)
                    except BlockingIOError:
                        time.sleep(0.01)
                        continue
                    total += len(block)
                    if not block or total > 256 * 1024:
                        return None
                    pending.extend(block)
                    found = False
                    while (end := pending.find(b"\n")) >= 0:
                        message = json.loads(pending[:end])
                        del pending[:end + 1]
                        if not isinstance(message, dict) or message.get("type") != "control_response":
                            continue
                        reply = message.get("response")
                        if not isinstance(reply, dict) or reply.get("request_id") != method:
                            continue
                        if reply.get("subtype") != "success":
                            return None
                        if method == "get_usage_info":
                            data = reply.get("response")
                            return data.get("usage") if isinstance(data, dict) else None
                        found = True
                    if found:
                        break
                else:
                    return None
        finally:
            if process.poll() is None:
                process.kill()
    return None


def _native_cli():
    override = os.environ.get("QODERCLI_PATH")
    if override:
        path = Path(override)
        if path.is_absolute() and path.is_file() and (os.name != "nt" or path.suffix.lower() == ".exe"):
            return str(path)
    for package, names in (("qodercn_agent_sdk", ("qoderclicn", "qodercn")),
                           ("qoder_agent_sdk", ("qodercli", "qoder"))):
        spec = importlib.util.find_spec(package)
        folders = [Path(p) / "_bundled" for p in (spec.submodule_search_locations or ())] if spec else []
        if os.environ.get("APPDATA"):
            npm = Path(os.environ["APPDATA"]) / "npm" / "node_modules" / "@qoder-ai"
            folders.append(npm / package.replace("_", "-") / "dist" / "_bundled")
        for name in names:
            binary = name + ".exe" if os.name == "nt" else name
            for folder in folders:
                if (folder / binary).is_file():
                    return str(folder / binary)
            if path := shutil.which(binary):
                return path
    return None


def _native_quota():
    try:
        path = _native_cli()
        if not path:
            return []
        with tempfile.TemporaryDirectory(prefix="pet-qoder-") as tmp:
            usage = _cli_usage(path, tmp)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return []
    if not isinstance(usage, dict):
        return []
    items = []
    for key, label in (("userQuota", "套餐"), ("addOnQuota", "加量包"), ("orgResourcePackage", "组织包")):
        quota = usage.get(key)
        if not isinstance(quota, dict) or not _amount(quota.get("remaining")):
            continue
        remaining = quota["remaining"]
        item = dict(label=label + "剩余积分", text=f"{remaining:g} 积分")
        total = quota.get("cap" if key == "orgResourcePackage" else "total")
        if _amount(total) and total > 0 and remaining <= total:
            item["remaining_percent"] = round(100 * remaining / total, 2)
        items.append(item)
    return items


_LEGACY_DIR = Path(r"D:\Qoder\Data")


def _directories():
    if configured := os.environ.get("QODER_DATA_DIR"):
        yield Path(configured).expanduser()
    home = Path.home()
    for name in (".qoder-cn", ".qoder"):
        yield home / name
    for var in ("LOCALAPPDATA", "APPDATA"):
        if parent := os.environ.get(var):
            yield Path(parent) / "Qoder"
    if os.name == "nt":
        yield _LEGACY_DIR


def probe(mode, directory, *, allow_cli=False, root=None, isolated=False):
    paths = _common.authorized(root, source="qoder_cn", isolated=isolated)
    if paths is None:
        return _common.output("qoder_cn", mode, reason="未启用采样及会话读取")
    if paths.isolated or directory is not None:
        directory = _common.sample_path(paths, directory or os.getenv("MEMHUB_PET_QODER_ISOLATED")
                                        or paths.user_root / "data/pet/qoder_cn")
        allow_cli = False
    if mode == "quota" and allow_cli and permission(paths, "network", source="qoder_cn"):
        items = _native_quota()
        if items and permission(paths, "network", source="qoder_cn"):
            return _common.output("qoder_cn", mode, items=items)
    # 显式目录不跨库回退。自动发现跳过坏库，遇到可用的空库也停止，避免混用历史数据。
    try:
        for base in (directory,) if directory is not None else _directories():
            result = _read_local(mode, base / "AppData" / "main.sqlite")
            if result is not None:
                return result
    except (OSError, RuntimeError, ValueError):
        pass
    return _common.output("qoder_cn", mode, reason="未找到可读的 Qoder CN AppData/main.sqlite，请检查本地数据目录")


def _read_local(mode, path):
    try:
        if not _plain_file(path):
            return None
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.is_symlink() or (sidecar.exists() and not _plain_file(sidecar)):
                raise ValueError("重定向")
        with _cockpit_reader(path.absolute()) as db:
            if mode == "status":
                runs = _runs(db, time.time())
                return _common.output("qoder_cn", mode, runs=runs,
                                      reason=None if runs else "无可用会话回合")
            rows = db.execute("""
                SELECT m.updated_at, m.turn_credits FROM chat_session_messages m
                JOIN chat_sessions s ON m.session_id=s.session_id
                WHERE m.turn_id IS NOT NULL AND m.turn_credits IS NOT NULL AND s.deleted_at IS NULL
                ORDER BY m.updated_at DESC, m.sequence DESC LIMIT 32""")
            for stamp, credits in rows:
                stamp = _stamp(stamp)
                if _amount(credits) and 0 < stamp <= time.time():
                    item = dict(label="最近回合已用积分", text=f"{credits:g} 积分")
                    return _common.output("qoder_cn", mode, items=[item], updated_at=stamp)
            return _common.output("qoder_cn", mode, reason="无可用账户额度或本地回合积分")
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        return None


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("status", "quota"), required=True)
    parser.add_argument("--data-dir", type=Path, help="仅限隔离测试的样例目录")
    cli = parser.add_mutually_exclusive_group()
    cli.add_argument("--cli", action="store_true", help="指定数据目录时也允许用当前进程认证查询原生额度")
    cli.add_argument("--no-cli", action="store_true", help="仅使用本地库")
    args = _common.arguments(parser, argv)
    return probe(args.mode, args.data_dir, allow_cli=args.cli, root=args.root, isolated=args.isolated)


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=True))
