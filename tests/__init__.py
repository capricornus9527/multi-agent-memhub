"""隔离数据库的集成测试。"""
import atexit
import os
from pathlib import Path
import shutil
import sys
import tempfile

from memhub import config
from memhub.config import test_host


_ROOT = Path(__file__).resolve().parents[1]


def host_environment(root):
    """子进程只保留系统运行时和测试依赖，不转发宿主凭据或全局配置。"""
    system = ("SYSTEMROOT WINDIR COMSPEC SYSTEMDRIVE PATHEXT OS PROGRAMDATA PROGRAMFILES "
              "PROGRAMFILES(X86) PROGRAMW6432 PROCESSOR_ARCHITECTURE NUMBER_OF_PROCESSORS "
              "COMMONPROGRAMFILES COMMONPROGRAMFILES(X86)").split()
    env = {k: os.environ[k] for k in system if k in os.environ}
    windows = Path(env["SYSTEMROOT"])
    search = os.pathsep.join(p for p in os.get_exec_path()
                             if Path(p).is_absolute() and len(Path(p).drive) == 2 and ".." not in Path(p).parts)
    tools = [Path(path).parent for name in ("git.exe", "node.exe", "powershell.exe", "pwsh.exe")
             if (path := shutil.which(name, path=search))]
    env.update(PATH=os.pathsep.join(map(str, (windows / "System32", windows, *tools))),
               GIT_CONFIG_GLOBAL="NUL", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               PYTHONDONTWRITEBYTECODE="1", MEMHUB_TEST_HOST=str(root))
    env["HOMEDRIVE"], env["HOMEPATH"] = os.path.splitdrive(str(root))
    for key in ("HOME USERPROFILE APPDATA LOCALAPPDATA CODEX_HOME GEMINI_HOME AGY_HOME "
                "ANTIGRAVITY_HOME XDG_CONFIG_HOME TEMP TMP TMPDIR").split():
        env[key] = str(root)
    return env


def _isolate():
    # 由测试包显式选择隔离模式。进程被强杀时其目录仍由父夹具清理。
    folder = test_host()
    if folder is None:
        if "MEMHUB_TEST_ROOT" in os.environ:
            raise RuntimeError("隔离工作进程缺少模拟宿主")
        temp = tempfile.TemporaryDirectory(dir=_ROOT, prefix=".test-host-")
        atexit.register(temp.cleanup)
        folder = Path(temp.name)
    env = host_environment(folder)
    if root := os.getenv("MEMHUB_TEST_ROOT"):
        env["MEMHUB_TEST_ROOT"] = root
    os.environ.clear()
    os.environ.update(env)
    tempfile.tempdir = str(folder)
    return folder


HOST = _isolate()

# 仅独立工作树的测试进程复用启动解释器，须在各模块按值导入 PYTHON 前绑定。
SHARED_VENV = (_ROOT.parent.name == ".worktrees" and not os.path.lexists(_ROOT / ".venv")
               and config.PYTHON == _ROOT / ".venv/Scripts/python.exe")
if SHARED_VENV:
    config.PYTHON = Path(sys.executable)
