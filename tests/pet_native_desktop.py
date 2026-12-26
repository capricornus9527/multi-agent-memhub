"""原生桌宠只在测试专用的隐藏桌面运行。"""
from unittest import SkipTest

from addons.pet.desktop.win32_api import bind_test_desktop


def require_hidden_desktop():
    try:
        return bind_test_desktop()
    except OSError as exc:
        if exc.winerror not in (5, 170):
            raise
        raise SkipTest(f"无法绑定独立隐藏桌面，禁止使用日常桌面：{exc}") from exc
