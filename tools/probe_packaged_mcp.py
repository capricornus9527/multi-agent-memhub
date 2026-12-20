"""在已核对的本地演练包中运行真实 stdio，版本源为离线受控响应。"""
import argparse
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

from audit_desktop import inspect
from build_desktop import ROOT, rehearsal_folder

# 复用隔离测试宿主与逐行读取，只让真实发行目录中的解释器加载随包模块。
sys.path.insert(0, str(ROOT))
from tests import host_environment
from tests.test_mcp import frame

BOOT = """
import io, json, pathlib, runpy, time
from memhub import updates
def delayed(*args, **kwargs):
    pathlib.Path('started').touch()
    deadline = time.monotonic() + 20
    while not pathlib.Path('continue').exists():
        if time.monotonic() > deadline:
            raise TimeoutError
        time.sleep(.03)
    reply = io.BytesIO(json.dumps([dict(tag_name='v1.2.3', draft=False, prerelease=False,
        published_at='2026-12-01T00:00:00Z', body='PRIVATE_RESPONSE_FIXTURE')]).encode())
    reply.status = 200
    return reply
original = updates.run
def controlled(paths, action="status", **options):
    return original(paths, action, opener=delayed, **options)
updates.run = controlled
runpy.run_path('hub.py', run_name='__main__')
"""


def _import_ms(log):
    # 只输出 SDK 入口的累计耗时，不把路径或子进程日志写入交接。
    if not log.exists():
        return None
    for line in log.read_bytes().splitlines():
        parts = line.split(b"|")
        if len(parts) == 3 and parts[2].strip() == b"mcp.server" and parts[1].strip().isdigit():
            return round(int(parts[1]) / 1000)
    return None


def probe(folder, *, import_timing=False):
    inspect(folder=folder)
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".test-mcp-") as tmp:
        host = Path(tmp)
        program = host / "新版 50%20"
        user = program / ".test-pack-mcp/repo/user"
        with zipfile.ZipFile(folder / "MemoBridge-portable.zip") as archive:
            archive.extractall(program)
        env = host_environment(host)
        # 成品以自身目录为程序根，测试宿主放在该根下，用户根独立。
        simulated = program / ".test-host-pack"
        simulated.mkdir()
        env["MEMHUB_TEST_HOST"] = str(simulated)
        env["MEMHUB_TEST_ROOT"] = str(user)
        subprocess.run([program / "runtime/python.exe", "-B", "-u", "-X", "utf8", "hub.py",
                        "--root", user, "--isolated", "init"], cwd=program, env=env,
                       capture_output=True, check=True, timeout=30)
        (user / "updates").mkdir(parents=True, exist_ok=True)
        state = user / "updates" / "state.json"
        state.write_text(json.dumps(dict(enabled=False, consent=2, mcp=True)), encoding="utf-8")
        command = [program / "runtime/python.exe", "-B", "-u", "-X", "utf8", "-c", BOOT,
                   "--root", user, "--isolated", "mcp"]
        if import_timing:
            command[1:1] = ["-X", "importtime"]
        log = host / "mcp.stderr"
        started = time.monotonic()
        with log.open("wb") as errors, subprocess.Popen(
                command, cwd=program, env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=errors) as proc:
            lines = queue.Queue()
            def read():
                for row in proc.stdout:
                    lines.put(row)
                lines.put(None)
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            def send(method, number=None, **params):
                proc.stdin.write(frame(method, number, **params))
                proc.stdin.flush()
                if number is None:
                    return
                try:
                    row = lines.get(timeout=15)
                except queue.Empty as exc:
                    elapsed = round((time.monotonic() - started) * 1000)
                    raise TimeoutError(f"{method} 等待 15 秒无响应，进程启动后 {elapsed} ms，"
                                       f"退出码={proc.poll()}，周检已开始={(program / 'started').exists()}，"
                                       f"SDK 累计导入 ms={_import_ms(log)}") from exc
                if row is None:
                    raise RuntimeError(f"{method} 前 stdio 已结束，退出码={proc.poll()}")
                result = json.loads(row)
                if result["id"] != number or b"PRIVATE_RESPONSE_FIXTURE" in row:
                    raise ValueError("消息顺序或版本摘要异常")
                return result["result"]
            def meta(number):
                result = send("tools/call", number, name="memory_meta", arguments={})
                if result.get("isError"):
                    raise RuntimeError("meta 未成功")
                return json.loads(result["content"][0]["text"])
            try:
                send("initialize", 1, protocolVersion="2025-11-25", capabilities={},
                     clientInfo=dict(name="fixture", version="1"))
                initialize_ms = round((time.monotonic() - started) * 1000)
                print(dict(initialize_ms=initialize_ms, sdk_import_ms=_import_ms(log)))
                send("notifications/initialized")
                tools = send("tools/list", 2)["tools"]
                deadline = time.monotonic() + 8
                while not (program / "started").exists() and time.monotonic() < deadline:
                    time.sleep(.03)
                if not (program / "started").exists():
                    raise RuntimeError("周检未启动")
                start = time.monotonic()
                if "stable_version" in meta(3):
                    raise ValueError("尚未完成检查")
                elapsed = time.monotonic() - start
                (program / "continue").touch()
                deadline = time.monotonic() + 10
                while json.loads(state.read_bytes()).get("status") != "available" and time.monotonic() < deadline:
                    time.sleep(.05)
                if meta(4).get("stable_version") != "v1.2.3":
                    raise RuntimeError("未读到版本")
                print(dict(tools=len(tools), first_meta_ms=round(elapsed * 1000), stable="v1.2.3"))
            finally:
                (program / "continue").touch()
                proc.stdin.close()
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    raise
                reader.join(3)
            if proc.returncode or lines.get(timeout=3) is not None:
                raise RuntimeError("子进程退出或协议帧异常")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=rehearsal_folder)
    parser.add_argument("--import-timing", action="store_true", help="记录随包 SDK 累计导入耗时，仅用于诊断")
    args = parser.parse_args()
    probe(args.folder, import_timing=args.import_timing)
