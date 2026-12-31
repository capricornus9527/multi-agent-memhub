"""只由独立工作树的 tests.common.environment 加载，使 CLI 生成的命令与父进程一致。"""
import os
from pathlib import Path
import sys

if (os.getenv("MEMHUB_TEST_ROOT") and os.getenv("MEMHUB_TEST_HOST") and sys.argv
        and Path(sys.argv[0]).name == "hub.py"):
    from memhub import config

    if config.ROOT == Path(__file__).resolve().parents[2] and not os.path.lexists(config.ROOT / ".venv"):
        config.PYTHON = Path(sys.executable)
