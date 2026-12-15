"""命令行入口。只有 mcp 子命令导入第三方 SDK。"""
import argparse
import importlib.metadata
import json
import logging
from pathlib import Path
import sqlite3
import sys

from .config import ROOT, generate, project_path
from .context_pack import PRESETS
from .local_state import SOURCE_TYPES
from .models import HubError, KINDS, compact
from .service import Service


def parser(json_errors=False):
    class Parser(argparse.ArgumentParser):
        def parse_known_args(self, args=None, namespace=None):
            nonlocal pet
            if self is pet:
                from addons.pet.cli import configure_parser
                configure_parser(self)
                pet = None
            return super().parse_known_args(args, namespace)

        def error(self, message):
            if json_errors:
                raise HubError("INVALID_ARGUMENT", message)
            super().error(message)

    cli = Parser(description="本地共享记忆中枢")
    cli.add_argument("--root", type=Path, default=ROOT, help="项目内独立数据根目录")
    cli.add_argument("--json", action="store_true")
    commands = cli.add_subparsers(dest="command", required=True)

    def command(name, help_text):
        p = commands.add_parser(name, help=help_text)
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if name in ("meta", "record", "supersede", "handoff", "recall", "timeline", "sync",
                    "brief", "search", "note"):
            p.add_argument("--workspace-path", help="用于解析作用域的工作区绝对目录")
        return p

    command("meta", "查询作用域、类型和槽位").add_argument("--scope")
    scope = command("scope", "管理作用域").add_subparsers(required=True)
    p = scope.add_parser("merge", help="将源作用域合并到目标作用域")
    p.set_defaults(command="merge_scope")
    p.add_argument("source_scope")
    p.add_argument("target_scope")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    command("init", "初始化数据库")
    command("doctor", "检查运行环境和 SQLite 能力")
    command("verify", "核对数据库、版本链和索引")
    command("rebuild-index", "重建双路 FTS")
    for name, option, desc in (("export-jsonl", "--output", "导出全部当前版本（含归档与私有）"),
                               ("import-jsonl", "--input", "作为新记忆导入，撞槽条目自动归档")):
        paths = command(name, desc).add_mutually_exclusive_group(required=True)
        paths.add_argument("path", nargs="?", default=argparse.SUPPRESS)
        paths.add_argument(option, dest="path", default=argparse.SUPPRESS)
    p = command("config", "仅生成项目内接入片段")
    p.add_argument("action", choices=["generate"])
    targets = p.add_mutually_exclusive_group()
    targets.add_argument("--platform", dest="platform_ids", action="append")
    targets.add_argument("--all", dest="all_platforms", action="store_true")
    command("mcp", "启动 stdio 服务").add_argument("--agent", default="user", help="默认操作者")
    command("launcher", "生成项目内快捷方式").add_argument("--name", default="MemHub 管理台")
    pet = command("pet", "桌宠状态、事件和后台采样")
    p = command("web", "启动本地管理台")
    p.add_argument("--port", default=0, type=int)
    p.add_argument("--open", action="store_true", help="在默认浏览器中打开")
    p.add_argument("--app", action="store_true", help="初始化数据库并打开独立窗口，关窗后自动退出")
    p.add_argument("--no-pet", action="store_true", help="本次打开管理台时跳过桌宠联动")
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

    cloud = command("cloud", "云盘快照与双机同步").add_subparsers(dest="operation", required=True)
    for name in ("config", "reconfig"):
        paths = subcommand(cloud, name).add_mutually_exclusive_group(required=True)
        paths.add_argument("cloud_dir", nargs="?", default=argparse.SUPPRESS)
        paths.add_argument("--cloud-dir", dest="cloud_dir", default=argparse.SUPPRESS)
    subcommand(cloud, "status")
    subcommand(cloud, "push")
    subcommand(cloud, "auto-push")
    ids = subcommand(cloud, "pull").add_mutually_exclusive_group()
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


def doctor(hub):
    try:
        sdk = importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        sdk = None
    with hub.db.write() as conn:
        pragmas = {key: conn.execute("PRAGMA " + key).fetchone()[0] for key in (
            "journal_mode", "synchronous", "foreign_keys", "recursive_triggers",
            "busy_timeout", "wal_autocheckpoint")}
    with hub.db.read() as conn:
        idx = {name: conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
               for name in ("fts_terms", "fts_tri")}
    ok = (sys.version_info >= (3, 12) and sqlite3.sqlite_version_info >= (3, 45, 0)
          and sdk == "2.3.0" and list(pragmas.values()) == ["wal", 2, 1, 1, 3000, 0])
    return dict(ok=ok, python=sys.version.split()[0], executable=sys.executable,
                sqlite=sqlite3.sqlite_version, mcp=sdk, database=str(hub.db.path),
                pragmas=pragmas, readonly_fts_rows=idx)


def dispatch(command, root, **params):
    root = project_path(root)
    if command == "prompts":
        from . import portable, prompts

        operation = params.pop("operation")
        params.pop("format", None)
        if operation == "override":
            action = "add" if params.get("add") is not None else "remove"
            return prompts.update_host_only_override(root, params[action], action=action)
        if operation == "restore-brief" and params.pop("list_bundles", False):
            return portable.list_portable_bundles(root)
        operations = {
            "roots": prompts.get_prompt_roots, "set-root": prompts.set_host_root,
            "remove-root": prompts.remove_host_root, "unshare": prompts.unshare_asset,
            "check": prompts.check_prompts, "brief": prompts.build_alignment_brief,
            "export": portable.export_portable, "restore-brief": portable.build_restore_brief,
        }
        return operations[operation](root, **params)
    if command == "cloud":
        from .cloud import Cloud
        operation = params.pop("operation").replace("-", "_")
        if operation == "conflicts":
            operation = "resolve" if params.pop("action") == "resolve" else "conflicts"
        cloud = Cloud(Service(root, initialize=operation not in ("status", "conflicts", "schedule")))
        return getattr(cloud, operation)(**params)
    if command == "config":
        return generate(root, platform_ids=params.get("platform_ids"),
                        all_platforms=params.get("all_platforms", False))
    if command == "launcher":
        from .launcher import create_shortcut
        return create_shortcut(root, **params)
    if command == "pet":
        from addons.pet.cli import handle_cli
        try:
            result = handle_cli(argparse.Namespace(**params), root)
        except (ValueError, RuntimeError) as exc:
            raise HubError("INVALID_ARGUMENT", str(exc)) from exc
        return None if params.get("quiet") else result
    # 目录与收件口即使写入也只打开独立目录库。
    readonly = (command in ("meta", "recall", "timeline", "verify", "brief", "search", "catalog", "inbox")
                or command == "conflicts" and params["action"] == "list"
                or command == "sync" and params["check"]
                or command == "web" and not params.get("app")
                or command == "merge_scope" and params["dry_run"])
    hub = Service(root, initialize=not readonly)
    if command == "catalog":
        from .catalog import Catalog
        operation = params.pop("operation").replace("-", "_")
        return getattr(Catalog(root), "list_sources" if operation == "sources" else operation)(**params)
    if command == "inbox":
        from .inbox import inbox_history, scan_desktop_inbox, undo_inbox_batch
        operation = params.pop("operation")
        desktop = params.get("desktop_dir")
        parts = root.relative_to(ROOT).parts
        isolated = parts and parts[0].startswith(".test-")
        if operation != "history" and (isolated or desktop is not None):
            if not isolated or desktop is None or not desktop.is_relative_to(root) or ".." in desktop.parts:
                raise HubError("INVALID_ARGUMENT", "测试须显式指定隔离根内模拟桌面，日常使用锁定系统桌面")
        return {"scan": scan_desktop_inbox, "history": inbox_history, "undo": undo_inbox_batch}[operation](
            root, **params)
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
        options = dict(open_browser=params.get("open", False), app_mode=params.get("app", False))
        if params.get("no_pet"):
            options["autostart_pet"] = False
        return serve(hub, params["port"], **options)
    if command == "mcp":
        from .mcp_server import run
        return run(hub, agent=params["agent"])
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


def main(argv=None):
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = vars(parser("--json" in argv).parse_args(argv))
        as_json = args.pop("json")
        result = dispatch(**args)
    except Exception as exc:
        if sys.stderr is None:
            if "auto-push" in argv or ("pet" in argv and "--token" in argv):
                return 2
            from .launcher import notify_error
            notify_error("MemHub 启动失败", str(exc))
            return 2
        if not isinstance(exc, (HubError, sqlite3.Error, OSError)):
            raise
        err = exc if isinstance(exc, HubError) else HubError("IO_ERROR", str(exc))
        print(compact(err.as_dict()), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    if result is not None:
        if isinstance(result, str):
            if sys.stdout is not None:
                print(compact(result) if as_json else result)
            return 0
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
            print(compact(result) if compact_output else json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result.get("ok", True) else 1
    return 0
