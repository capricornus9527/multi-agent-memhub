from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import sys
import threading

from .models import HubError, invalid


def _strip_extended(path: Path) -> Path:
    text = str(path)
    if text.startswith("\\\\?\\") and not text.startswith("\\\\?\\UNC\\"):
        return Path(text[4:])
    return path


ROOT = _strip_extended(Path(__file__).resolve().parent.parent)
DESKTOP_NAMES = ("MemoBridge.exe", "MemHub.exe")
ENTRY = ROOT / "hub.py"
WAL_LIMIT = 16 * 1024**2
LOCK_TIMEOUT = 20.0
PET_API_VERSION = 1
_pet_lock = threading.Lock()
_pet_paths = []
_pet_manifest = None


def builtin_pet(core):
    entry = checked_path(core / "addons/pet/cli.py")
    if not entry.is_file() and not checked_path(entry.with_suffix(".pyc")).is_file():
        return False
    manifest = core / "MANIFEST.json"
    try:
        manifest.lstat()
    except FileNotFoundError:
        return True  # 源码根没有清单，不做额外 realpath；存在时由 read 逐级检查链接。
    from .pet_component import read
    return read(manifest, 8 * 1024**2).get("component") != "core"


def _pet_location(details=None, *, resource=False):
    builtin = False
    try:
        builtin = builtin_pet(ROOT)
        if builtin:
            from .pet_component import builtin_compatible
            return ("installed" if builtin_compatible(ROOT, details) else "incompatible"), ROOT
        base = desktop_root(ROOT)
        if base is None:
            return "absent", None
        from .pet_component import probe
        return probe(base, details, resource=resource)
    except (OSError, HubError, ValueError, TypeError, KeyError, SyntaxError, RecursionError):
        from .pet_component import invalidate
        invalidate()
        return "broken", ROOT if builtin else None


def _pet_stale(folder, digest):
    loaded = sys.modules.get("addons.pet")
    return (loaded is not None and
            (Path(loaded.__file__).parents[2] != folder or _pet_manifest is not None and _pet_manifest != digest))


def pet_component_status(user_root=None):
    from .version import VERSION
    result = dict(component_version=None, api_version=None, core_version=VERSION, core_compatible=False,
                  verification=None, update_available=None, restart_required=False)
    state, folder = _pet_location(result)
    installed = state == "installed"
    builtin = folder == ROOT
    digest = result.pop("manifest_sha256", None)
    if installed and not builtin:
        result["restart_required"] = _pet_stale(folder, digest)
    try:
        saved = user_root is not None and data_path(user_root, "data/pet/enabled").is_file()
    except (HubError, OSError):
        saved = False  # 不跟随异常用户路径，也不阻断核心管理台。
    result.update(state=state, installed=installed, builtin=builtin, version=result["component_version"],
                  mode="builtin" if builtin else "absent" if state == "absent" else "component",
                  saved_enabled=saved, enabled=installed and saved)
    return result


def pet_installed():
    return pet_component_status()["installed"]


def pet_root(details=None, *, resource=False):
    """正常缺席返回 None，损坏或不兼容时给调用方明确错误。"""
    state, folder = _pet_location(details, resource=resource)
    if state == "broken":
        raise HubError("PET_BROKEN", "桌宠组件指针、清单或文件校验失败，请修复组件。")
    if state == "incompatible":
        raise HubError("PET_INCOMPATIBLE", "桌宠组件与当前核心版本或接口不兼容。")
    return folder


def ensure_pet_importable(*, resource=False):
    """入口进程各自验包。已经导入的模块不能在同一进程中混用另一版本。"""
    global _pet_manifest
    with _pet_lock:
        paths = []
        try:
            details = {}
            folder = pet_root(details, resource=resource and "addons.pet.web_api" in sys.modules)
            digest = details.get("manifest_sha256")
            if folder and folder != ROOT and _pet_stale(folder, digest):
                raise HubError("PET_RESTART_REQUIRED", "桌宠组件已切换，请重启当前进程。")
            if folder:
                paths = [str(folder), str(checked_path(folder / "addons/pet/providers"))]
                if folder != ROOT:
                    # 孤立解释器忽略 PYTHONDONTWRITEBYTECODE；不得污染只读组件清单。
                    sys.dont_write_bytecode = True
                    _pet_manifest = digest
        finally:
            for path in _pet_paths.copy():
                if path not in paths:
                    if path in sys.path:
                        sys.path.remove(path)
                    _pet_paths.remove(path)
        for path in reversed(paths):
            if path not in sys.path:
                sys.path.insert(0, path)
                _pet_paths.append(path)
        return folder


def checked_path(raw):
    """本机绝对路径，先检查原始分量。允许尚未创建的尾部。"""
    path = _strip_extended(Path(raw))
    if (not path.is_absolute() or not path.name or len(path.drive) != 2
            or any(p == ".." or ":" in p or p.endswith((".", " ")) or Path(p).is_reserved()
                   for p in path.parts[1:])):
        invalid("须指定无重定向的本机绝对路径")
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            break
        if (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not stat.S_ISDIR(info.st_mode) and
                (part != path or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1)):
            invalid("路径含链接、重解析点或非常规文件")
    if _strip_extended(path.resolve()) != path:
        invalid("路径不能重定向")
    return path


def desktop_root(install):
    """仅从正在运行的版本目录定位稳定入口，不解析不受信的当前工作目录。"""
    if (install.parent.name == "versions" and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", install.name)
            and checked_path(install / "MANIFEST.json").is_file()
            and checked_path(install / "MemoBridgeWindow.exe").is_file()):
        return checked_path(install.parent.parent)
    return None


def desktop_program(install):
    """仅认随包清单中的本地入口，不从同名文件或快捷方式推断安装身份。"""
    manifest = checked_path(install / "MANIFEST.json")
    runtime_exe = checked_path(install / "runtime/python.exe")
    if not manifest.is_file() and not runtime_exe.is_file():
        return None
    try:
        files = json.loads(manifest.read_bytes())["files"]
        base = desktop_root(install)
        names = ["MemoBridgeWindow.exe"] if base else [name for name in DESKTOP_NAMES if name in files]
        if isinstance(files, dict) and not names and not runtime_exe.is_file():
            return None  # 仅源码包也带清单。
        name, = names
        for member in (name, "runtime/python.exe", "hub.py"):
            path = checked_path(install / member)
            if sha256(path.read_bytes()).hexdigest() != files[member]:
                raise ValueError
        if base:
            for entry in ("MemoBridge.exe", "MemoBridgeMcp.exe", "MemoBridgeUpdater.exe"):
                if not checked_path(base / entry).is_file():
                    raise ValueError
            return base / "MemoBridge.exe"
        return install / name
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise HubError("RECOVERY_REQUIRED", "桌面安装缺失或与清单不符，请核对安装目录后重建入口。") from exc


PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
if (ROOT / "runtime/python.exe").is_file() and (ROOT / "MANIFEST.json").is_file():
    PYTHON = ROOT / "runtime/python.exe"


def test_host():
    """仅测试入口显式指定。先查词法边界再访问文件系统。"""
    raw = os.environ.get("MEMHUB_TEST_HOST")
    if raw is None:
        return None
    path = Path(raw)
    if (not path.is_absolute() or path.parent != ROOT or not path.name.startswith(".test-host-")
            or not checked_path(path).is_dir()):
        invalid("非法测试宿主目录")
    return path


def fixture_root(path, host):
    """同一轮的夹具共用模拟宿主。数据目录和宿主目录不可互换。"""
    path = Path(path)
    if host is not None and path.is_relative_to(ROOT):
        parts = path.relative_to(ROOT).parts
        prefix = ".test-" + host.name.removeprefix(".test-host-") + "-"
        if len(parts) >= 3 and parts[0].startswith(prefix) and parts[1:3] == ("repo", "user"):
            return ROOT / parts[0]
    invalid("隔离工作进程的夹具归属不匹配")


def worker_root(raw):
    path = Path(raw)
    expected = os.getenv("MEMHUB_TEST_ROOT")
    if not expected or path != Path(expected):
        invalid("隔离工作进程缺少匹配的测试根")
    fixture_root(path, test_host())
    if not checked_path(path).is_dir():
        invalid("隔离工作进程数据目录不存在")
    return path


def project_path(path):
    resolved = _strip_extended(Path(path).resolve())
    if not resolved.is_relative_to(desktop_root(ROOT) or ROOT):
        raise HubError("INVALID_ARGUMENT", "路径必须位于项目内")
    return resolved


def data_path(root, *parts):
    """用户数据只准落在已解析的用户根内。程序资源仍由 project_path 约束。"""
    base = Path(root)
    candidate = base.joinpath(*parts)
    if not candidate.is_relative_to(base):
        invalid("数据路径超出用户目录")
    return checked_path(candidate)


def overlaps(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def local_app_data_path(raw, *, sandbox=None):
    path = Path(raw)
    if (any(re.search(r'[<>"|?*\x00-\x1f]', part) for part in path.parts[1:])
            or sandbox is not None and (path == sandbox or not path.is_relative_to(sandbox))):
        invalid("本机应用数据目录无效或超出测试夹具")
    path = checked_path(path)
    if path.exists() and not path.is_dir():
        invalid("本机应用数据路径必须为目录")
    return path


def protected_storage(paths):
    # 隔离夹具中模拟资料和 data、views 等目录并列。
    if paths.isolated:
        return tuple(paths.user_root / name for name in ("data", "views", "integrations", ".git"))
    return (paths.user_root,)


def is_protected(paths, path):
    """挂载和写入都要避开旧个人资料及迁移恢复区，包括它们的父目录。"""
    path = Path(path)
    if any(p.casefold().startswith(".memhub-stage-") for p in path.parts):
        return True
    legacy = (paths.install_root / name for name in ("data", "views", "integrations"))
    return any(overlaps(path, folder) for folder in (*protected_storage(paths), *legacy, paths.control_root))


@dataclass(frozen=True)
class Runtime:
    install_root: Path
    user_root: Path
    sandbox: Path | None = None
    local_app_data: Path | None = None

    @property
    def isolated(self):
        return self.sandbox is not None

    @property
    def integration_output(self):
        return (desktop_root(self.install_root) or self.install_root) / "integrations" / "generated"

    @property
    def control_root(self):
        if self.local_app_data is not None:
            return self.local_app_data / "MemHub-Control"
        if self.isolated:
            return self.sandbox / "coordination"
        local = os.environ.get("LOCALAPPDATA")
        if not local:
            invalid("缺少本机应用数据目录，无法核对迁移状态")
        return Path(local) / "MemHub-Control"

    def external(self, path):
        path = Path(path)
        if not path.is_absolute() or ".." in path.parts:
            invalid("外部来源需要无上级跳转的绝对路径")
        if self.isolated and (not path.is_relative_to(self.sandbox) or overlaps(path, self.install_root)):
            invalid("隔离模式只能访问同一测试夹具中的样例")
        return path

    def arguments(self):
        args = ["--root", str(self.user_root), *(["--isolated"] if self.isolated else [])]
        if self.local_app_data is not None:
            args += ["--local-app-data", str(self.local_app_data)]
        return args

    def ceiling(self, path):
        if not self.isolated:
            return None
        return self.user_root if Path(path).is_relative_to(self.user_root) else self.sandbox


def runtime(root=None, *, isolated=False, local_app_data=None):
    if isinstance(root, Runtime):
        return root
    if PYTHON.parent == ROOT / "runtime":
        desktop_program(ROOT)
    host = test_host()
    if host is not None or isolated:
        if not host or root is None:
            invalid("隔离启动缺少模拟宿主或数据目录")
        sandbox = fixture_root(root, host)
        path = checked_path(root)
        if expected := os.getenv("MEMHUB_TEST_ROOT"):
            if fixture_root(expected, host) != sandbox or not path.is_relative_to(checked_path(expected)):
                invalid("子进程与父进程的测试夹具不一致")
        install = sandbox / "program"
        if overlaps(path, install) or path.exists() and not path.is_dir():
            invalid("数据目录不能位于模拟程序内")
        local = local_app_data_path(local_app_data, sandbox=sandbox) if local_app_data is not None else None
        return Runtime(install, path, sandbox, local)
    if "MEMHUB_TEST_ROOT" in os.environ:
        invalid("隔离子进程丢失宿主")
    local = local_app_data_path(local_app_data) if local_app_data is not None else None
    if root is None:
        default = local or os.getenv("LOCALAPPDATA")
        if not default:
            invalid("缺少本机应用数据目录，请显式指定 --root")
        root = checked_path(default) / "MemHub"
    path = checked_path(root)
    if path == ROOT:
        raise HubError("MIGRATION_REQUIRED", "旧安装仅作迁移来源，请先预检迁出并重新生成启动入口")
    if overlaps(path, desktop_root(ROOT) or ROOT) or path.exists() and not path.is_dir():
        invalid("用户目录必须与程序目录相互独立")
    for key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        folder = os.getenv(key)
        if folder and overlaps(path, Path(folder).resolve()):
            invalid("不能在同步目录内存放活库")
    return Runtime(ROOT, path, local_app_data=local)


def generate(root=None, *, platform_ids=None, all_platforms=False) -> dict:
    from .platforms import generate_configs
    return generate_configs(root, platform_ids=platform_ids, all_platforms=all_platforms)
