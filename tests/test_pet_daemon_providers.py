"""经真实 daemon 与探针子进程验证发布给桌面端的 state.json。"""
import json
import os
from pathlib import Path
import subprocess
import time
import unittest

from addons.pet.daemon import stop_daemon
from addons.pet.protocol import atomic_write_json, pet_dir, set_enabled, update_config
from tests.common import ENTRY, FLAGS, PYTHON, environment, isolated


# 门闩让首次探针保持在途，验证采样循环能先发布空快照，随后收敛至两平台的结果。
PROBE = """import json, sys, time
from pathlib import Path
platform, mode = sys.argv[1:]
while not Path("ready").exists():
    time.sleep(0.02)
report = json.loads(Path(platform + ".json").read_text("utf-8"))[mode]
print(json.dumps(report))
"""


class DaemonProviderSnapshotTests(unittest.TestCase):
    def test_async_probes_publish_quotas_concurrent_runs_and_precise_release(self):
        root = Path(self.enterContext(isolated()))
        set_enabled(root, True)
        update_config(root, {"poll_interval_sec": 0.5,
                             "permissions": {"sample": True, "sessions": True, "background": True,
                                             "session_sources": ["workbuddy", "studio_cli"]}})
        script = root / "fixture probe.py"
        script.write_text(PROBE, encoding="utf-8")
        registry, reports = {}, {}
        stamp = time.time()
        for key in ("workbuddy", "studio_cli"):
            cmd = ["{python}", *FLAGS, "{root}/fixture probe.py", key]
            registry[key] = dict(quota_cmd=[*cmd, "quota"], status_cmd=[*cmd, "status"],
                                 probe_interval_sec=0.5, quota_interval_sec=30, timeout_sec=10)
            item = (dict(label="模型窗口", remaining_percent=75) if key == "workbuddy"
                    else dict(label="套餐余额", text="31 积分"))
            run = dict(session_id="same-session", run_id="same-turn", model="deepseek-v4-pro",
                       state="working", tool="", updated_at=stamp)
            reports[key] = dict(status=dict(ok=True, platform=key, updated_at=stamp, runs=[run]),
                                quota=dict(ok=True, platform=key, pool="", updated_at=stamp, items=[item]))
            atomic_write_json(root / (key + ".json"), reports[key])
        folder = pet_dir(root)
        atomic_write_json(folder / "providers.json", {"providers": registry})
        state = folder / "state.json"
        gate = root / "ready"
        env = dict(environment(root), HOME=str(root), USERPROFILE=str(root), CODEX_HOME=str(root / "codex"),
                   LOCALAPPDATA=str(root / "local"), APPDATA=str(root / "roaming"))
        with subprocess.Popen([PYTHON, *FLAGS, ENTRY, "--root", str(root), "pet", "daemon", "run"],
                              env=env, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as daemon:
            def until(predicate):
                deadline = time.monotonic() + 12
                while time.monotonic() < deadline:
                    if daemon.poll() is not None:
                        self.fail(f"daemon 意外退出 {daemon.returncode}: {daemon.stderr.read()!r}")
                    try:
                        snapshot = json.loads(state.read_bytes())
                    except FileNotFoundError:
                        pass
                    else:
                        if predicate(snapshot["characters"]):
                            return snapshot
                    time.sleep(0.04)
                self.fail("等待 daemon 发布预期的角色快照超时")

            try:
                first = until(lambda pets: not pets)
                self.assertTrue(first["daemon"]["running"])
                gate.touch()
                def both(pets):
                    return (len(pets) == 1 and pets[0]["active_task_count"] == 2
                            and all(s["quota"] for s in pets[0]["sources"]))
                active = until(both)["characters"][0]
                self.assertEqual((active["id"], active["state"], active["visible"]), ("deepseek", "working", True))
                sources = {source["platform"]: source for source in active["sources"]}
                self.assertEqual(sources.keys(), {"workbuddy", "studio_cli"})
                self.assertEqual(sources["workbuddy"]["quota"]["primary"]["used_percent"], 25)
                self.assertEqual(sources["studio_cli"]["quota"]["items"][0]["text"], "31 积分")
                finished = reports["workbuddy"]["status"]
                finished["updated_at"] = time.time()
                finished["runs"][0].update(state="done", updated_at=finished["updated_at"])
                atomic_write_json(root / "workbuddy.json", reports["workbuddy"])
                pet = until(lambda pets: pets and pets[0]["active_task_count"] == 1)["characters"][0]
                self.assertEqual((pet["state"], pet["visible"], pet["primary_platform"]),
                                 ("working", True, "studio_cli"))
                self.assertEqual({s["platform"]: s["active_tasks"] for s in pet["sources"]},
                                 {"workbuddy": 0, "studio_cli": 1})
            finally:
                gate.touch(exist_ok=True)
                set_enabled(root, False)
                stop_daemon(root)
                daemon.wait(timeout=15)
            self.assertEqual(daemon.returncode, 0, daemon.stderr.read())
        self.assertFalse((folder / "daemon.pid").exists())
