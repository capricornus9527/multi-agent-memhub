from pathlib import Path
import os
import tempfile
import unittest

from memhub.config import ROOT, ENTRY, PYTHON
from memhub.service import Service

FLAGS = ["-B", "-u", "-X", "utf8"]
SEEDS = (42, 1729, 20261212)


def environment(root):
    return dict(os.environ, TMP=str(root), TEMP=str(root), PYTHONDONTWRITEBYTECODE="1")


def isolated():
    return tempfile.TemporaryDirectory(prefix=".test-中文 #%", dir=ROOT)


class HubCase(unittest.TestCase):
    def setUp(self):
        temp = isolated()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.hub = Service(self.root)
