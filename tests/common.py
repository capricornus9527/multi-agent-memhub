from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import unittest

from memhub.config import ROOT, ENTRY, PYTHON, worker_root
from memhub.service import Service
from tests import HOST, SHARED_VENV, host_environment

FLAGS = ["-B", "-u", "-X", "utf8"]
SEEDS = (42, 1729, 20261212)


def fixture_header(algorithm=""):
    """只生成脱敏测试用的 PEM 边界，正文由用例填入合成占位文本。"""
    label = " ".join(filter(None, (algorithm, "PRIVATE KEY")))
    return f"-----BEGIN {label}-----"


def environment(root):
    # PowerShell 会写用户缓存。模拟宿主与被测文件树必须独立。
    env = host_environment(HOST)
    env["MEMHUB_TEST_ROOT"] = str(root)
    if SHARED_VENV:
        env["PYTHONPATH"] = os.pathsep.join(map(str, (ROOT / "tests/worktree", ROOT)))
    return env


@contextmanager
def isolated(*, compact=False):
    prefix = ".test-" + HOST.name.removeprefix(".test-host-") + "-"
    if not compact:
        prefix += "中文 #%"
    with tempfile.TemporaryDirectory(prefix=prefix, dir=ROOT) as folder:
        boundary = Path(folder) / "repo"
        (boundary / ".git").mkdir(parents=True)
        user = boundary / "user"
        user.mkdir()
        yield str(user)


def confirm_share(hub, mid):
    current = hub.timeline(mid=mid, limit=1)["items"][0]
    return hub.set_visibility(mid, "shareable", expected_vuid=current["vuid"], expected_meta=current["meta_revision"])


class HubCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(isolated()))
        self.hub = Service(self.root)
