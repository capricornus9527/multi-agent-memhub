"""生成供用户复制的状态上报片段。"""
import base64
import json
import os
from pathlib import Path
import re
import shlex

from memhub.platforms import validate_platform_id


def _command_line(argv):
    if os.name != "nt":
        return shlex.join(argv)
    # Windows 交互示例使用 PowerShell，路径中的直引号、弯引号均需转义。
    def quote(arg):
        return "'" + re.sub("['‘’‚‛]", lambda match: match[0] * 2, arg) + "'"
    return "& " + " ".join(quote(arg) for arg in argv)


def _hook_command(argv):
    if os.name != "nt":
        return shlex.join(argv)
    # Antigravity 在 Windows 使用 cmd。带变量展开符的路径改用编码后的
    # PowerShell 字面量，避免 cmd 把数据根或解释器路径当作环境变量。
    if re.search(r"%[^%]*%|!", " ".join(argv)):
        literal = _command_line(argv)
        encoded = base64.b64encode(literal.encode("utf-16-le")).decode("ascii")
        return "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + encoded
    return " ".join(arg if re.fullmatch(r"[a-zA-Z0-9_-]+", arg) else f'"{arg}"' for arg in argv)


def render_hooks(root, platform=None):
    repo = Path(__file__).resolve().parents[2]
    python = repo / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    base = [str(python), "-B", "-u", "-X", "utf8", str(repo / "hub.py"),
            "--root", str(Path(root).resolve()), "pet"]
    def emit(platform_id, state, *flags):
        return [*base, "emit", "--platform", platform_id, "--state", state, *flags]

    def ag_handler(state):
        argv = emit("antigravity", state, "--stdin-hook", "--quiet")
        return dict(type="command", command=_hook_command(argv), timeout=5)

    antigravity = {"memhub-pet": {
        "PreInvocation": [ag_handler("working")],
        "PostToolUse": [{"matcher": "*", "hooks": [ag_handler("working")]}],
        "Stop": [ag_handler("done")],
    }}
    # Qoder CN CLI 直接接收 command + args。每次请求的最终结果由 QueryEnd 提供，
    # Stop 是可被其他 hook 否决的前置检查，提前记为完工会误关正在工作的租约。
    qoder = {}
    for event, state in (("SessionStart", "idle"), ("UserPromptSubmit", "working"),
                         ("PreToolUse", "working"), ("PostToolUse", "working"),
                         ("PostModelSwitch", "idle"), ("QueryEnd", "done"), ("SessionEnd", "idle")):
        argv = emit("qoder_cn", state, "--stdin-hook", "--quiet")
        qoder[event] = [{"hooks": [dict(type="command", command=argv[0], args=argv[1:], timeout=5)]}]
    hooks = {}
    for event, state in (
        ("UserPromptSubmit", "working"), ("PreToolUse", "working"),
        ("PostToolUse", "working"), ("Stop", "done"), ("Notification", "waiting_input"),
    ):
        flags = ["--stdin-hook"] if event in ("PreToolUse", "PostToolUse") else []
        argv = emit("claude", state, *flags, "--quiet")
        handler = dict(type="command", command=argv[0], args=argv[1:])
        group = {"hooks": [handler]}
        if event == "Notification":
            group["matcher"] = "permission_prompt|idle_prompt|elicitation_dialog"
        hooks[event] = [group]
    # notify 在 argv 末尾追加一个 JSON。--notify 仅消费此次通知类型。
    notify = emit("codex", "done", "--quiet", "--notify")
    if platform is None:
        examples = [emit("codex", "working"), emit("dsh", "working", "--tool", "read_file"),
                    emit("custom_ai", "done"), [*base, "interact", "--from", "antigravity",
                    "--to", "codex", "--script", "delegate_supervise"]]
        for source, session, run in (("workbuddy", "session-a", "turn-1"), ("qoder_cn", "session-b", "turn-2")):
            examples.append(emit(source, "working", "--model", "deepseek-v4-pro",
                                 "--session-id", session, "--run-id", run))
        examples.append([*base, "provider", "test", "qoder_cn", "--mode", "status", "--json"])
    else:
        validate_platform_id(platform)
        examples = [emit(platform, "working"), emit(platform, "working", "--tool", "read_file"),
                    emit(platform, "done")]
    codex = ("# 桌宠默认从本机只读 Codex 会话同步状态与可用额度，无需配置 notify。\n"
             "# 可选即时提醒：Codex 会把通知 JSON 经命令行传入子进程，其中可能包含对话正文。\n"
             "# 桌宠只识别回合完成事件，不记录对话正文。\n"
             "notify = " + json.dumps(notify, ensure_ascii=False))
    return dict(antigravity=antigravity, claude={"hooks": hooks}, codex=codex, qoder_cn={"hooks": qoder},
                cli="\n".join(_command_line(argv) for argv in examples))
