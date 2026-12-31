"""命令行入口。只有 mcp 子命令导入第三方 SDK。"""
import os
import sys


def _pet_cli():
    from .config import ensure_pet_importable
    if not ensure_pet_importable():
        from .models import HubError
        raise HubError("NOT_FOUND", "未安装桌宠组件，请先安装再使用 pet 命令。")
    from addons.pet import cli
    return cli


def parser(json_errors=False, *, mcp_only=False, ipc=False):
    import argparse
    import json
    from pathlib import Path
    from .models import HubError, KINDS
    pet = None

    class Parser(argparse.ArgumentParser):
        def print_help(self, file=None):
            if ipc:
                raise HubError("INVALID_ARGUMENT", "预热管道只接受 MCP 会话")
            super().print_help(file)

        def parse_known_args(self, args=None, namespace=None):
            nonlocal pet
            if self is pet:
                _pet_cli().configure_parser(self)
                pet = None
            return super().parse_known_args(args, namespace)

        def error(self, message):
            if json_errors:
                raise HubError("INVALID_ARGUMENT", message)
            super().error(message)

    cli = Parser(description="忆桥 MemoBridge 本地共享记忆中枢")
    cli.add_argument("--root", type=Path, help=r"用户数据绝对目录，默认为 %%LOCALAPPDATA%%\MemHub")
    cli.add_argument("--isolated", action="store_true", help=argparse.SUPPRESS)
    cli.add_argument("--local-app-data", metavar="PATH", help="指定本机应用数据绝对目录")
    cli.add_argument("--json", action="store_true")
    commands = cli.add_subparsers(dest="command", required=True)

    def command(name, help_text):
        p = commands.add_parser(name, help=help_text)
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if name in ("mcp", "web"):
            p.add_argument("--local-app-data", metavar="PATH", default=argparse.SUPPRESS,
                           help="指定本机应用数据绝对目录")
        if name in ("meta", "record", "supersede", "handoff", "recall", "timeline", "sync",
                    "brief", "search", "note"):
            p.add_argument("--workspace-path", help="用于解析作用域的工作区绝对目录")
        return p

    p = command("mcp", "启动 stdio 服务")
    p.add_argument("--agent", default="user", help="默认操作者")
    p.add_argument("--tool-profile", "--profile", choices=("full", "daily", "slim", "read"), default="full",
                   help="工具公告范围：完整管理、日常可信或精简读取（slim/read），不增加宿主权限")
    p.add_argument("--host-platform", help="本地宿主平台 ID，独立于操作者名称")
    p.add_argument("--host-surface", choices=("desktop", "cli"), help="标题写回绑定的宿主来源")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--readonly", action="store_true", help="仅开放查询，跳过初始化、同步与漂移检查")
    mode.add_argument("--propose-only", action="store_true", help="外部助手受限读取与提交分级审批提案")
    mode.add_argument("--work", action="store_true", help="仅开放受邀 Work 个人席位的领取和回复")
    p.add_argument("--warm", action="store_true", help="尝试本机预热服务，不可用时独立启动")
    if mcp_only:
        return cli
    command("mcp-worker", "仅预载 SDK，需与 mcp --warm 共享一次性环境密钥 MEMHUB_MCP_WARM_KEY（64 位十六进制），关闭 stdin 停止监听")
    from .context_pack import PRESETS
    from .local_state import SOURCE_TYPES

    command("preflight", "只读检查安装与数据目录")
    command("meta", "查询作用域、类型和槽位").add_argument("--scope")
    scope = command("scope", "管理作用域").add_subparsers(required=True)
    p = scope.add_parser("merge", help="将源作用域合并到目标作用域")
    p.set_defaults(command="merge_scope")
    p.add_argument("source_scope")
    p.add_argument("target_scope")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    command("init", "初始化数据库")
    p = command("updates", "管理每日稳定版检查、暂缓通知或只读预检 Git 和本地升级包")
    p.add_argument("action", choices=("status", "check", "enable", "disable", "defer", "preflight"))
    p.add_argument("--version", help="用于预检或暂缓的正式版本。预检默认使用上次成功检查发现的新版")
    p.add_argument("--target", type=Path, help="待核验的已解压程序目录")
    p.add_argument("--confirm", action="store_true")
    p = command("migrate", "只读预检程序内旧资料。确认停写后才可迁出")
    p.add_argument("--source", type=Path, help="旧版使用 --root 选择的程序内子目录，默认程序根")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="按同批次执行或续接迁出")
    action.add_argument("--rollback", action="store_true", help="只回退尚未开放业务写入的批次")
    p.add_argument("--legacy-stopped", action="store_true", help="已停旧服务、任务和自动重启入口")
    command("doctor", "检查运行环境和 SQLite 能力")
    command("verify", "核对数据库、版本链和索引")
    command("rebuild-index", "重建双路 FTS")
    for name, option, desc in (("export-jsonl", "--output", "导出全部当前版本（含归档与私有）"),
                               ("import-jsonl", "--input", "作为新记忆导入，撞槽条目自动归档")):
        p = command(name, desc)
        if name == "import-jsonl":
            p.add_argument("--request-id")
        paths = p.add_mutually_exclusive_group(required=True)
        paths.add_argument("path", nargs="?", default=argparse.SUPPRESS)
        paths.add_argument(option, dest="path", default=argparse.SUPPRESS)
    p = command("config", "仅生成项目内接入片段")
    p.add_argument("action", choices=["generate"])
    targets = p.add_mutually_exclusive_group()
    targets.add_argument("--platform", dest="platform_ids", action="append")
    targets.add_argument("--all", dest="all_platforms", action="store_true")
    p = command("work", "本机管理 Work 个人席位的逐会邀请")
    p.add_argument("operation", choices=("invite", "revoke"))
    p.add_argument("meeting_id")
    p.add_argument("--minutes", type=int, default=120)
    p.add_argument("--confirm", action="store_true")
    command("launcher", "生成项目内快捷方式").add_argument("--name", default="MemoBridge 管理台")
    pet = command("pet", "桌宠偏好、本地互动与采样器")
    p = command("web", "启动本地管理台")
    p.add_argument("--no-pet", action="store_true", help="本次跳过桌宠自动启动")
    p.add_argument("--port", default=0, type=int)
    p.add_argument("--open", action="store_true", help="在默认浏览器中打开")
    p.add_argument("--app", action="store_true", help="初始化数据库并打开独立窗口，关窗后自动退出")
    p.add_argument("--desktop-host", action="store_true", help=argparse.SUPPRESS)
    p = command("recall", "检索项目记忆")
    p.add_argument("--scope")
    p.add_argument("--query", default="")
    p.add_argument("--include-global", action="store_true")
    p.add_argument("--include-superseded", action="store_true")
    p.add_argument("--kind", dest="kinds", choices=KINDS, action="append")
    p.add_argument("--tag", dest="tags", action="append")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--token-budget", type=int, default=4096)
    p.add_argument("--budget-mode", choices=["utf8_bytes", "estimated_tokens"], default="utf8_bytes")
    p = command("brief", "预览或空投接力简报")
    p.add_argument("--scope")
    p.add_argument("--preset", choices=PRESETS, default="quick_handoff")
    p.add_argument("--write", metavar="DIR")
    p.add_argument("--global", dest="include_global", action=argparse.BooleanOptionalAction)
    p.add_argument("--user-card", dest="include_user_card", action=argparse.BooleanOptionalAction)
    p.add_argument("--playbook", dest="playbooks", action="append")
    p.add_argument("--portfolio", dest="include_portfolio", action="store_true")
    p = command("search", "搜索本机记忆")
    p.add_argument("query")
    p.add_argument("--scope")
    p.add_argument("--kind", dest="kinds", choices=KINDS, action="append")
    p.add_argument("--actor")
    p.add_argument("--status", choices=("active", "with_expired", "archived", "recent_7d"))
    p.add_argument("--limit", type=int, default=10)
    for name, desc in (("record", "创建记忆"), ("supersede", "追加新版本"), ("handoff", "任务交接"),
                       ("note", "快捷录入记忆")):
        p = command(name, desc)
        if name != "supersede":
            p.add_argument("--scope")
            p.add_argument("--visibility", choices=("shareable", "private"), default=argparse.SUPPRESS)
            p.add_argument("--pinned", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)
        if name in ("record", "note"):
            p.add_argument("--force", action="store_true", help="确认新增近似重复的记忆")
            p.add_argument("--kind", choices=KINDS, required=name == "record", default="fact")
            p.add_argument("--slot")
        elif name == "handoff":
            p.add_argument("--task", required=True)
        else:
            p.add_argument("--mid", required=True)
        if name not in ("record", "note"):
            p.add_argument("--expected-vid", type=int)
            p.add_argument("--expected-vuid")
        if name == "note":
            p.add_argument("title")
            body = p.add_mutually_exclusive_group()
            body.add_argument("body", nargs="?", default=argparse.SUPPRESS)
            body.add_argument("--body", default=argparse.SUPPRESS)
        else:
            for flag in ("--title", "--body"):
                p.add_argument(flag, required=name != "supersede")
        tags = p.add_mutually_exclusive_group()
        tags.add_argument("--tag", dest="tags", action="append")
        tags.add_argument("--clear-tags", dest="tags", action="store_const", const=[])
        p.add_argument("--importance", type=float, default=0.5 if name in ("record", "note") else None)
        p.add_argument("--actor", default="user")
        p.add_argument("--reason", default="")
        p.add_argument("--expires-at")
        p.add_argument("--request-id")
    p = command("timeline", "查看记忆链或项目版本流")
    either = p.add_mutually_exclusive_group()
    either.add_argument("--scope")
    either.add_argument("--mid")
    p.add_argument("--kind", choices=KINDS)
    p.add_argument("--limit", type=int, default=50)
    p = command("sync", "检查或应用 Markdown 同步")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", dest="check", action="store_true")
    mode.add_argument("--apply", dest="check", action="store_false")
    p.add_argument("--mid")
    p.add_argument("--limit", type=int)
    p = command("conflicts", "查看或解决冲突")
    p.add_argument("action", choices=["list", "resolve"])
    p.add_argument("id", type=int, nargs="?")
    p.add_argument("--use", choices=["db", "file"])

    def subcommand(parent, name, **options):
        sub = parent.add_parser(name, **options)
        sub.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        return sub

    history = command("history", "本机近期会话授权及接力").add_subparsers(dest="operation", required=True)
    subcommand(history, "probe", help="重新自检并缓存本机 codex.exe / agy.exe")
    subcommand(history, "status", help="查看自动接力与各主目录的双向状态").add_argument("--scope")
    p = subcommand(history, "configure", help="切换自动接力，指定项目时关闭可阻断该项目全部接力")
    p.add_argument("--scope")
    p.add_argument("--enabled", action=argparse.BooleanOptionalAction, required=True)
    p = subcommand(history, "refresh", help="核验指定项目的主目录，样例最多 256 字符")
    p.add_argument("--scope", required=True)
    p.add_argument("--force", action="store_true", help="确认重新核验已暂停的来源或跳过等待")
    for op in ("grant", "revoke", "relay"):
        p = subcommand(history, op)
        p.add_argument("--workspace-path", required=True)
        p.add_argument("--source", required=op != "relay", help="提供会话的平台注册标识")
        p.add_argument("--reader", required=True, help="允许接手的平台注册标识")
        if op == "grant":
            p.add_argument("--profile", type=Path, required=True, help="Codex 配置根或 Antigravity 用户主目录")
            p.add_argument("--list-only", action="store_true")
            p.add_argument("--desktop", action="store_true", help="仅对 Antigravity 桌面来源显式授权，默认仍为 agy CLI")
            p.add_argument("--confirm", action="store_true", help="允许列举和验证最近一条样例")
        if op == "relay":
            for key in ("scope", "conversation", "revision", "hint"):
                p.add_argument("--" + key)
    steward = command("steward", "按变化整理记忆").add_subparsers(dest="operation", required=True)
    for op in ("configure", "check", "apply", "disable", "policy", "status", "patrol",
               "accept", "ignore", "refine", "undo"):
        p = subcommand(steward, op)
        p.add_argument("--host", required=True)
        if op == "check":
            p.add_argument("--limit", type=int, default=20)
        elif op != "status":
            p.add_argument("--confirm", action="store_true")
        if op in ("configure", "policy"):
            settings = p.add_mutually_exclusive_group(required=op == "policy")
            settings.add_argument("--policy", type=json.loads, help="巡检配置 JSON，支持 interval_hours 或旧版 interval_days")
            settings.add_argument("--interval-hours", type=int, help="巡检间隔 1–168 小时，默认 120")
            settings.add_argument("--interval-days", type=int, help="兼容旧版 3–7 天")
        if op in ("accept", "ignore", "refine", "undo"):
            p.add_argument("--entry-id", required=True)
        if op == "accept":
            p.add_argument("--proposal-rev", required=True)
        if op == "configure":
            p.add_argument("--scope", dest="scopes", action="append", required=True)
        if op == "apply":
            p.add_argument("--review-id", required=True)
            p.add_argument("--items", required=True, type=json.loads)

    prompts = command("prompts", "全局规则与 Skill 治理").add_subparsers(dest="operation", required=True)
    subcommand(prompts, "roots", help="列出本机宿主及专属例外")
    p = subcommand(prompts, "set-root", help="授权一个宿主根目录")
    p.add_argument("--host", dest="host_id", required=True)
    p.add_argument("--path", required=True)
    subcommand(prompts, "remove-root", help="取消宿主授权").add_argument("--host", dest="host_id", required=True)
    override = subcommand(prompts, "override", help="管理专属例外").add_mutually_exclusive_group(required=True)
    override.add_argument("--add")
    override.add_argument("--remove")
    p = subcommand(prompts, "unshare", help="从本机共享基线移除资产")
    p.add_argument("--asset", dest="asset_id", required=True)
    p.add_argument("--add-override", action="store_true")
    p = subcommand(prompts, "check", help="检查漂移，按需推进基线和冷备")
    p.add_argument("--readonly", action="store_true")
    p.add_argument("--no-export", dest="export", action="store_false")
    p = subcommand(prompts, "export", help="发布独立冷备")
    p.add_argument("--force", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    align = subcommand(prompts, "brief", help="预览对齐工单")
    align.add_argument("--asset", dest="asset_id")
    restore = subcommand(prompts, "restore-brief", help="列出冷备或在隔离目录生成新机装配工单")
    choice = restore.add_mutually_exclusive_group()
    choice.add_argument("--list", dest="list_bundles", action="store_true")
    choice.add_argument("--bundle", dest="bundle_id")
    for p in (align, restore):
        p.add_argument("--format", choices=("json", "markdown"))

    catalog = command("catalog", "本机资料目录").add_subparsers(dest="operation", required=True)
    subcommand(catalog, "sources", help="查看来源白名单")
    p = subcommand(catalog, "add-source", help="添加本机资料来源")
    p.add_argument("source_type", choices=SOURCE_TYPES)
    location = p.add_mutually_exclusive_group(required=True)
    location.add_argument("--path")
    location.add_argument("--api-url")
    p.add_argument("--label")
    subcommand(catalog, "remove-source", help="移除来源并清除对应索引").add_argument("source_id")
    p = subcommand(catalog, "scan", help="增量扫描或重建索引")
    p.add_argument("--source-id")
    p.add_argument("--rebuild", action="store_true")
    p = subcommand(catalog, "search", help="按关键词或来源检索")
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--type", "--source-type", dest="source_type", choices=SOURCE_TYPES)
    p.add_argument("--source-id")
    p.add_argument("--limit", type=int, default=50)

    inbox = command("inbox", "桌面收件口").add_subparsers(dest="operation", required=True)
    subcommand(inbox, "history", help="查看最近移动批次").add_argument("--limit", type=int, default=20)
    scan = subcommand(inbox, "scan", help="只读生成归位建议")
    undo = subcommand(inbox, "undo", help="按批次撤销移动")
    undo.add_argument("batch_id")
    undo.add_argument("--on-conflict", choices=("error", "rename"), default="error")
    for p in (scan, undo):
        p.add_argument("--desktop-dir", type=Path, help="仅用于 .test-* 隔离根内的模拟桌面")

    matrix = command("platform-sync", "四端 MCP 服务与迁移顾问").add_subparsers(dest="operation", required=True)
    subcommand(matrix, "matrix")
    for name in ("enable", "disable"):
        p = subcommand(matrix, name)
        p.add_argument("host_id")
        p.add_argument("server")
        p.add_argument("--confirm", dest="authorized", action="store_true")
    for name in ("sync", "preview", "apply"):
        p = subcommand(matrix, name)
        p.add_argument("source")
        p.add_argument("target")
        p.add_argument("--server", dest="servers", action="append", required=name == "sync")
        if name != "preview":
            p.add_argument("--confirm", dest="authorized", action="store_true")
        if name == "apply":
            p.add_argument("--revision")
    subcommand(matrix, "undo").add_argument("op_id")

    cloud = command("cloud", "私人快照与多设备同步").add_subparsers(dest="operation", required=True)
    for name in ("backup-machine", "verify-recovery", "restore-machine"):
        p = subcommand(cloud, name, help="加密换机，口令或恢复码从终端安全读取")
        p.add_argument("cloud_dir", type=Path)
        if name == "backup-machine":
            p.add_argument("--cached", action="store_true", help="用本机 DPAPI 令牌增量备份")
        else:
            p.add_argument("--expected-clock", type=int, default=0, help="已知的最低遗忘记录时钟")
            p.add_argument("--device-id", help="恢复指定设备的内容，仍使用最新遗忘记录")
        if name == "restore-machine":
            p.add_argument("--target-root", type=Path, help="全新数据目录，默认使用 --root")
    for name in ("config", "reconfig"):
        paths = subcommand(cloud, name).add_mutually_exclusive_group(required=True)
        paths.add_argument("cloud_dir", nargs="?", default=argparse.SUPPRESS)
        paths.add_argument("--cloud-dir", dest="cloud_dir", default=argparse.SUPPRESS)
    subcommand(cloud, "status")
    p = subcommand(cloud, "devices", help="设备登记、退役和重新接入")
    p.add_argument("action", choices=("list", "register", "retire", "rejoin"))
    p.add_argument("--device-id")
    p.add_argument("--confirm", action="store_true")
    p = subcommand(cloud, "retention", help="分级、宽限期和保护，真实回收需显式启用并通过换机演练")
    p.add_argument("action", choices=("preview", "configure", "disable", "scan", "protect", "undo", "ack", "collect"))
    p.add_argument("--snapshot-id")
    p.add_argument("--batch-id")
    p.add_argument("--reason", choices=("favorite", "migration", "conflict", "verified"), default="favorite")
    p.add_argument("--confirm", action="store_true")
    p = subcommand(cloud, "history", help="依次选择快照、条目、版本")
    p.add_argument("--snapshot-id")
    p.add_argument("--mid")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--offset", type=int, default=0)
    p = subcommand(cloud, "restore-version", help="取回私人快照的一条历史版本，作为新版追加")
    p.add_argument("--confirm", action="store_true")
    for field in ("snapshot-id", "mid", "vuid", "expected-vuid", "expected-meta", "expected-sha256"):
        p.add_argument("--" + field, required=True)
    p.add_argument("--request-id")
    subcommand(cloud, "push")
    subcommand(cloud, "auto-push")
    p = subcommand(cloud, "pull")
    p.add_argument("--confirm-checkpoint", help="确认向共享目录写入含私有记忆的未加密检查点，传入上次返回的 checkpoint_token")
    ids = p.add_mutually_exclusive_group()
    ids.add_argument("snapshot_id", nargs="?", default=argparse.SUPPRESS)
    ids.add_argument("--snapshot-id", default=argparse.SUPPRESS)
    p = subcommand(cloud, "schedule")
    p.add_argument("action", choices=("install", "remove"), nargs="?", default="install")
    p.add_argument("--dry-run", action="store_true")
    sub = subcommand(cloud, "conflicts").add_subparsers(dest="action", required=True)
    subcommand(sub, "list")
    p = subcommand(sub, "resolve")
    p.add_argument("conflict_id", type=int)
    p.add_argument("--expected-vuid", help="已复核的主链当前版本标识")
    p.add_argument("--resolution", "--use", required=True,
                   choices=("keep_local", "keep_remote", "merged", "archive_both"))
    p.add_argument("--body")
    p.add_argument("--title")
    return cli


def environment_report():
    import importlib.metadata
    import sqlite3
    try:
        sdk = importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        sdk = None
    return dict(ok=sys.version_info >= (3, 12) and sqlite3.sqlite_version_info >= (3, 45, 0)
                and sdk == "2.3.0", python=sys.version.split()[0], executable=sys.executable,
                sqlite=sqlite3.sqlite_version, mcp=sdk)


def doctor(hub):
    report = environment_report()
    with hub.db.write() as conn:
        pragmas = {key: conn.execute("PRAGMA " + key).fetchone()[0] for key in (
            "journal_mode", "synchronous", "foreign_keys", "recursive_triggers",
            "busy_timeout", "wal_autocheckpoint")}
    with hub.db.read() as conn:
        idx = {name: conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
               for name in ("fts_terms", "fts_tri")}
    return dict(report, ok=report["ok"] and list(pragmas.values()) == ["wal", 2, 1, 1, 3000, 0],
                database=str(hub.db.path),
                pragmas=pragmas, readonly_fts_rows=idx)


def dispatch(command, root, *, isolated=False, local_app_data=None, **params):
    from .config import runtime
    from .models import HubError
    from .coordination import access, control
    from .installation import check_start, preflight, upgrade_installed

    paths = runtime(root, isolated=isolated, local_app_data=local_app_data)
    if command == "mcp-worker":
        from .mcp_server import prewarm
        return prewarm(paths)
    if command == "preflight":
        root = paths.user_root
        parent = next(p for p in (root, *root.parents) if p.exists())
        return dict(preflight(paths), environment=environment_report(),
                    user_directory_writable=os.access(parent, os.W_OK))
    if command == "updates":
        from .updates import run
        with access(paths, readonly=params["action"] in ("status", "preflight")):
            if params["action"] not in ("status", "preflight"):
                check_start(paths)
            elif params["action"] == "preflight" and params.get("version") is None:
                report = run(paths)
                if report["status"] != "available" or not report["release"]:
                    raise HubError("INVALID_ARGUMENT", "请用 --version 指定目标版本，或先执行 updates check")
                params["version"] = report["release"]["version"]
            return run(paths, **params)
    if command == "migrate":
        with access(paths, exclusive=params["apply"] or params["rollback"],
                    readonly=not (params["apply"] or params["rollback"])):
            from .migration import migrate
            return migrate(paths, **params)
    # 登记覆盖整个宿主寿命，包括后台线程、同步及跨事务的文件操作。
    readonly = (command in ("meta", "recall", "timeline", "verify", "search")
                or command == "platform-sync" and params["operation"] in ("matrix", "preview")
                or command == "brief" and not params.get("write")
                or command in ("sync", "merge_scope") and (params.get("check") or params.get("dry_run"))
                or command == "conflicts" and params["action"] == "list"
                or command == "mcp" and params.get("readonly")
                or command == "history" and params["operation"] == "status"
                or command == "catalog" and params["operation"] in ("sources", "search")
                or command == "inbox" and params["operation"] in ("history", "scan")
                or command == "steward" and params["operation"] in ("check", "status")
                or command == "prompts" and (params.get("readonly") or params.get("dry_run")
                                             or params.get("list_bundles")
                                             or params["operation"] in ("roots", "brief"))
                or command == "cloud" and (params["operation"] == "status"
                                           or params["operation"] == "history"
                                           or params["operation"] == "devices" and params["action"] == "list"
                                           or params["operation"] == "retention" and params["action"] == "preview"
                                           or params["operation"] == "schedule" and params.get("dry_run")
                                           or params["operation"] == "conflicts" and params.get("action") == "list"))
    # 首次启动先判定是否需要迁出，以免失败也产生协调文件。取得登记后须复查。
    independent = command in ("catalog", "inbox", "prompts", "config", "launcher", "pet")
    if command == "mcp" and params.get("propose_only"):
        if params.get("agent") in (None, "user"):
            raise HubError("INVALID_ARGUMENT", "--propose-only 需要显式指定外部 --agent")
        # 保留与迁移的停写互斥，禁止自动升级主库。提案盒仍可独立写入。
        with access(paths):
            check_start(paths)
            return _dispatch(command, paths, params)
    if not readonly and not control(paths).exists():
        check_start(paths, independent=independent, allow_upgrade=True)
    with access(paths, readonly=readonly):
        # 只读规则治理不依赖主库，即使主库离线也能核对已授权的宿主。
        if command == "prompts" and params["operation"] == "check" and readonly:
            return _dispatch(command, paths, params)
        if check_start(paths, independent=independent, allow_upgrade=not readonly) != "upgrade_required":
            return _dispatch(command, paths, params)
    # 先释放本进程共享登记，独占升级后重新登记整个宿主寿命。
    upgrade_installed(paths)
    with access(paths):
        check_start(paths)
        return _dispatch(command, paths, params)


def _dispatch(command, paths, params):
    import argparse
    from .config import generate
    from .models import HubError
    from .service import Service
    if command == "pet":
        try:
            result = _pet_cli().handle_cli(argparse.Namespace(**params), paths.user_root)
        except (ValueError, RuntimeError) as exc:
            raise HubError("INVALID_ARGUMENT", str(exc)) from exc
        return None if params.get("quiet") else result
    if command in ("history", "steward"):
        hub = Service(paths, initialize=False)
        operation = params.pop("operation")
        if command == "history":
            from .history import History
            return getattr(History(hub), operation)(**params)
        from .steward import run
        for key in ("interval_hours", "interval_days"):
            if (value := params.pop(key, None)) is not None:
                params["policy"] = {key: value}
        return run(hub, operation, **params)
    if command == "prompts":
        from . import portable, prompts

        operation = params.pop("operation")
        params.pop("format", None)
        if operation == "override":
            action = "add" if params.get("add") is not None else "remove"
            return prompts.update_host_only_override(paths, params[action], action=action)
        if operation == "restore-brief" and params.pop("list_bundles", False):
            return portable.list_portable_bundles(paths)
        operations = {
            "roots": prompts.get_prompt_roots, "set-root": prompts.set_host_root,
            "remove-root": prompts.remove_host_root, "unshare": prompts.unshare_asset,
            "check": prompts.check_prompts, "brief": prompts.build_alignment_brief,
            "export": portable.export_portable, "restore-brief": portable.build_restore_brief,
        }
        return operations[operation](paths, **params)
    if command == "platform-sync":
        operation = params.pop("operation")
        hub = Service(paths, initialize=operation not in ("matrix", "preview"))
        if operation in ("enable", "disable"):
            return hub.set_mcp_enabled(enabled=operation == "enable", **params)
        return {"matrix": hub.mcp_matrix, "preview": hub.migration_preview, "apply": hub.apply_migration,
                "sync": hub.sync_mcp, "undo": hub.undo_migration}[operation](**params)
    if command == "cloud":
        from .cloud import Cloud
        operation = params.pop("operation").replace("-", "_")
        if operation in ("backup_machine", "verify_recovery", "restore_machine"):
            import getpass
            directory = params.pop("cloud_dir")
            cached = params.pop("cached", False)
            if not cached and not sys.stdin.isatty():
                raise HubError("INVALID_ARGUMENT", "请使用交互终端输入换机口令或恢复码")
            secret = None if cached else getpass.getpass("换机口令或离线恢复码（初次备份请设置口令）> ")
            hub = Service(paths, initialize=operation != "restore_machine")
            try:
                return getattr(hub, operation)(directory, secret, **params)
            except ValueError:
                raise HubError("INVALID_BACKUP", "口令、恢复码或加密档案校验失败") from None
        if operation == "conflicts":
            operation = "resolve" if params.pop("action") == "resolve" else "conflicts"
        cloud = Cloud(Service(paths, initialize=operation not in ("status", "conflicts", "schedule",
                                                                  "devices", "retention", "history", "restore_version")))
        if operation == "devices":
            return cloud.manage_devices(**params)
        if operation == "retention":
            from .retention import run
            return run(cloud, **params)
        if operation in ("history", "restore_version"):
            from .cloud_history import history, restore
            return (history if operation == "history" else restore)(cloud, **params)
        return getattr(cloud, operation)(**params)
    if command == "config":
        return generate(paths, platform_ids=params.get("platform_ids"),
                        all_platforms=params.get("all_platforms", False))
    if command == "launcher":
        from .launcher import create_shortcut
        return create_shortcut(paths, **params)
    # 目录与收件口即使写入也只打开独立目录库。
    no_init = (command in ("meta", "recall", "timeline", "verify", "brief", "search", "catalog", "inbox", "work")
                or command == "mcp" and (params.get("readonly") or params.get("work") or params.get("propose_only"))
                or command == "conflicts" and params["action"] == "list"
                or command == "sync" and params["check"]
                or command == "web" and not (params.get("app") or params.get("desktop_host"))
                or command == "merge_scope" and params["dry_run"])
    hub = Service(paths, initialize=not no_init, writable=True if command == "web" else None)
    if command == "work":
        from .roundtable.participant import authorize
        return authorize(hub, **params)
    if command == "catalog":
        from .catalog import Catalog
        operation = params.pop("operation").replace("-", "_")
        return getattr(Catalog(paths), "list_sources" if operation == "sources" else operation)(**params)
    if command == "inbox":
        from .inbox import inbox_history, scan_desktop_inbox, undo_inbox_batch
        operation = params.pop("operation")
        return {"scan": scan_desktop_inbox, "history": inbox_history, "undo": undo_inbox_batch}[operation](
            paths, **params)
    if command == "note":
        if params["scope"] is None and params["workspace_path"] is None:
            params["scope"] = "global"
        return hub.record(body=params.pop("body", ""), **params)
    if command == "search":
        return hub.browse(strict=True, **params)
    if command == "brief":
        target = params.pop("write")
        if target is not None:
            return hub.airdrop_brief(target, **params)
        return hub.context_pack(**params)
    if command == "web":
        from .web import serve
        if params.get("desktop_host"):
            if params.get("app") or params.get("open") or not sys.stdout or sys.stdout.isatty():
                raise HubError("INVALID_ARGUMENT", "请使用 MemoBridge.exe 启动忆桥桌面窗口")
            return serve(hub, params["port"], app_mode=True, desktop_host=True,
                         autostart_pet=not params.get("no_pet"))
        options = dict(open_browser=params.get("open", False), app_mode=params.get("app", False))
        if params.get("no_pet"):
            options["autostart_pet"] = False
        return serve(hub, params["port"], **options)
    if command == "mcp":
        from .mcp_server import run, run_participant
        if params.get("work"):
            return run_participant(hub, transport=params.get("_transport"))
        return run(hub, agent=params["agent"], profile=params.get("tool_profile", "full"),
                   readonly=params.get("readonly", False),
                   propose_only=params.get("propose_only", False), host_platform=params.get("host_platform"),
                   host_surface=params.get("host_surface"), transport=params.get("_transport"))
    if command == "doctor":
        return doctor(hub)
    if command == "init":
        return {"database": str(hub.db.path)}
    if command == "conflicts":
        if params["action"] == "list" and params["id"] is None and params["use"] is None:
            return hub.conflicts()
        if params["action"] == "resolve" and params["id"] is not None and params["use"]:
            return hub.resolve(params["id"], params["use"])
        raise HubError("INVALID_ARGUMENT", "使用 conflicts list 或 conflicts resolve ID --use db|file")
    return getattr(hub, command.replace("-", "_"))(**params)


def _warm_endpoint():
    """匹配同一解释器、工作目录和宿主环境（含 Work 身份），数据根由服务端另行核验。"""
    import hmac
    from .version import VERSION

    secret = os.environ.pop("MEMHUB_MCP_WARM_KEY", "")
    if len(secret) != 64 or any(c not in "0123456789abcdefABCDEF" for c in secret):
        raise ValueError("需要宿主生成的 MEMHUB_MCP_WARM_KEY（32 个随机字节的十六进制）")
    context = repr([VERSION, sys.executable, __file__, os.getcwd(), sorted(os.environ.items())])
    key = hmac.digest(bytes.fromhex(secret), context.encode(), "sha256")
    return r"\\.\pipe\MemoBridge-" + hmac.digest(key, b"endpoint", "sha256").hex(), key


def _connect_warm(argv):
    """只在接管 stdio 前允许回退，绝不重放已提交的请求。"""
    import _thread
    import _overlapped
    import _winapi as win
    import hmac

    # 转发进程仅需消息管道。直接使用 CPython 的 Windows 异步 I/O，
    # 避免为每次连接导入 multiprocessing、pickle、socket 和 subprocess。
    def finish(op, pending):
        if pending == win.ERROR_IO_PENDING:
            # 同时等待转发线程的失败信号，覆盖先报错、后提交读取的竞态。
            result = win.WaitForMultipleObjects([failed, op.event], False, win.INFINITE if started else 3000)
            if result != win.WAIT_OBJECT_0 + 1:
                op.cancel()
                op.GetOverlappedResult(True)
                if started:
                    raise OSError("标准输入转发中断")
                raise TimeoutError("预热连接超时")
        return op.GetOverlappedResult(True)

    def send(data):
        size, error = finish(*win.WriteFile(handle, data, overlapped=True))
        if error or size != len(data):
            raise OSError("预热管道写入不完整")

    def receive():
        block, pending = win.ReadFile(handle, 65536 if started else 4096, overlapped=True)
        _, error = finish(block, pending)
        data = block.getbuffer()
        if error == win.ERROR_MORE_DATA and started:
            left = win.PeekNamedPipe(handle)[1]
            tail, pending = win.ReadFile(handle, left, overlapped=True)
            size, error = finish(tail, pending)
            if size != left:
                raise OSError("预热管道消息不完整")
            data += tail.getbuffer()
        if error:
            raise OSError("预热管道读取失败")
        return data

    def forward():
        try:
            with open(0, "rb", closefd=False) as source:
                while frame := source.readline():
                    send(frame)
            send(b"")
        except (OSError, ValueError):
            with closing:
                if handle is not None:
                    _overlapped.SetEvent(failed)

    handle = None
    closing = _thread.allocate_lock()
    failed = _overlapped.CreateEvent(None, True, False, None)
    started = False
    try:
        address, key = _warm_endpoint()
        # SECURITY_SQOS_PRESENT | SECURITY_ANONYMOUS，拒绝服务端模拟宿主令牌。
        # 仅 FILE_READ_DATA、FILE_WRITE_DATA 和设置消息模式所需的 FILE_WRITE_ATTRIBUTES。
        for attempt in range(4):
            try:
                handle = win.CreateFile(address, 0x103, 0, win.NULL, win.OPEN_EXISTING,
                                        win.FILE_FLAG_OVERLAPPED | 0x100000, win.NULL)
                break
            except OSError as exc:
                if exc.winerror != win.ERROR_PIPE_BUSY or attempt == 3:
                    raise
                win.WaitNamedPipe(address, 250)
        win.SetNamedPipeHandleState(handle, win.PIPE_READMODE_MESSAGE, None, None)
        challenge = receive()
        nonce = os.urandom(32)
        if len(challenge) != 32:
            raise ValueError("预热挑战无效")
        send(nonce)
        if not hmac.compare_digest(receive(), hmac.digest(key, b"server" + challenge + nonce, "sha256")):
            raise ValueError("预热服务身份不符")
        # Windows argv 不能包含 NUL。仅转交原始参数，由服务端完整解析。
        body = "\0".join(argv).encode()
        if len(body) > 16384 - 32:
            raise ValueError("预热连接参数过长")
        send(hmac.digest(key, b"client" + challenge + nonce + body, "sha256") + body)
        reply = receive()
        if reply != b"ready":
            raise ValueError(reply.decode("utf-8", "replace"))
        started = True
        _thread.start_new_thread(forward, ())
        while response := receive():
            sys.stdout.buffer.write(response)
            sys.stdout.buffer.flush()
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        if started:
            print("预热会话中断，请重新连接，未自动重放请求", type(exc).__name__, file=sys.stderr)
            return 2
        print(f"MCP 预热不可用，回退独立冷进程 ({type(exc).__name__}) {exc}", file=sys.stderr)
        return None
    finally:
        with closing:
            if handle is not None:
                win.CloseHandle(handle)
                handle = None
            win.CloseHandle(failed)


def _mcp_only(argv):
    # 只识别明确的 MCP 前缀，其他写法仍交给完整解析器。
    it = iter(argv)
    for arg in it:
        if arg in ("--root", "--local-app-data"):
            next(it, None)
        elif arg not in ("--json", "--isolated") and not arg.startswith(("--root=", "--local-app-data=")):
            return arg == "mcp"
    return False


def main(argv=None):
    process_entry = argv is None
    argv = sys.argv[1:] if argv is None else argv
    if process_entry and "--warm" in argv and _mcp_only(argv):
        status = _connect_warm(argv)
        if status is not None:
            return status
    import logging
    import json
    import sqlite3
    from .models import HubError, compact
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    try:
        args = vars(parser("--json" in argv, mcp_only=_mcp_only(argv)).parse_args(argv))
        if (process_entry and "MEMHUB_TEST_HOST" in os.environ or args["isolated"]) and not os.getenv("MEMHUB_TEST_ROOT"):
            raise HubError("INVALID_ARGUMENT", "隔离命令行缺少父进程根标记")
        as_json = args.pop("json")
        result = dispatch(**args)
    except Exception as exc:
        if sys.stderr is None:
            if "auto-push" in argv or ("pet" in argv and "--token" in argv):
                return 2
            from .launcher import notify_error
            notify_error("忆桥启动失败", str(exc))
            return 2
        if not isinstance(exc, (HubError, sqlite3.Error, OSError)):
            raise
        err = exc if isinstance(exc, HubError) else HubError("IO_ERROR", str(exc))
        print(compact(err.as_dict()), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    if result is not None:
        if not as_json and args["command"] == "prompts" and sys.stdout is not None:
            if args.get("format") == "markdown" and "bundles" in result:
                print("# 冷备包列表\n")
                for bundle in result["bundles"]:
                    print(f"- {bundle['created_at']}  `{bundle['bundle_id']}`  {bundle['file_count']} 个文件")
                if not result["bundles"]:
                    print("暂无可用冷备包。")
                return 0
            if args.get("format") != "json" and "brief_markdown" in result:
                print(result["brief_markdown"])
                return 0
        if not as_json and args["command"] == "brief" and sys.stdout is not None:
            print(result.get("markdown") or result.get("path", ""))
            return 0
        compact_output = as_json or args["command"] == "recall"
        if sys.stdout is not None:
            if not compact_output and isinstance(result, str):
                print(result)
            else:
                print(compact(result) if compact_output else json.dumps(result, indent=2, ensure_ascii=False))
        return 1 if isinstance(result, dict) and not result.get("ok", True) else 0
    return 0
