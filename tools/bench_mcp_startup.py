"""Windows 源码入口基准。每轮重建宿主进程，保留系统文件缓存，禁止使用日常数据。"""
import argparse
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import queue
import statistics
import subprocess
import sys
from threading import Thread
from time import perf_counter

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.common import ENTRY, FLAGS, PYTHON, ROOT, Service, environment, isolated
from memhub.cli import environment_report
from memhub.db import SCHEMA_VERSION
from memhub.roundtable.win_job import WinJobObject

# 仅在冷进程中加计时点。保持正式 CLI 解析、登记、Service、工具鉴权和 SDK 消息循环。
_COLD = """
import sys, time
clock = time.perf_counter
entry = clock()
from memhub import cli
imported = clock()
dispatch = cli.dispatch
def measure(*args, **kwargs):
    parsed = clock()
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import Tool
    sdk = clock()
    from memhub import mcp_server
    adapter = clock()
    serve = mcp_server._serve
    async def timed(*args, **kwargs):
        print(entry, imported, parsed, sdk, adapter, clock(), file=sys.stderr, flush=True)
        await serve(*args, **kwargs)
    mcp_server._serve = timed
    return dispatch(*args, **kwargs)
cli.dispatch = measure
raise SystemExit(cli.main())
"""
_PROTOCOL = "2025-11-25"
_METHOD = "hub.py-readonly-codex-v1"


@contextmanager
def child(argv, env, *, timeout=15, expected=0):
    """超时或异常时杀掉整棵 venv 进程树。正常路径必须在期限内自行退出。"""
    with WinJobObject() as job:
        proc = job.spawn(argv, env=env, cwd=ROOT, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            yield proc
            proc.stdin.close()
            status = proc.wait(timeout=timeout)
            if expected is not None and status != expected:
                raise RuntimeError(f"MCP 进程退出码 {status}，预期 {expected}")
        finally:
            if proc.poll() is None:
                job.terminate()
                proc.wait(timeout=5)
            job.close()  # 先关掉可能持有管道的后代，再关闭父进程读端。
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()


def _line(stream, timeout=30):
    lines = queue.Queue()
    Thread(target=lambda: lines.put(stream.readline()), daemon=True).start()
    try:
        return lines.get(timeout=timeout)
    except queue.Empty as exc:
        raise TimeoutError("等待 MCP 进程超时") from exc


def _peak_mib(pid):
    import ctypes as c
    import _winapi
    # PROCESS_MEMORY_COUNTERS 包含两个 DWORD 和八个 SIZE_T。
    class Counters(c.Structure):
        _fields_ = [("size", c.c_ulong), ("faults", c.c_ulong), ("values", c.c_size_t * 8)]

    counters = Counters()
    handle = _winapi.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        if not c.windll.psapi.GetProcessMemoryInfo(c.c_void_p(handle), c.byref(counters), c.sizeof(counters)):
            raise c.WinError()
        return round(counters.values[0] / 1024**2, 2)
    finally:
        _winapi.CloseHandle(handle)


@contextmanager
def worker(root, env):
    """密钥由本次模拟宿主生成，仅在隔离子进程间传递。"""
    t = perf_counter()
    # venv 启动器 PID 可能与实际解释器不同。PID 仅用于工作集统计。
    boot = "import os,sys;print(os.getpid(),file=sys.stderr);from memhub.cli import main;sys.exit(main())"
    with child([PYTHON, *FLAGS, "-c", boot, "--root", root, "mcp-worker"], env) as proc:
        pid = int(_line(proc.stderr))
        ready = _line(proc.stderr)
        if ready.strip() != b"MCP_WORKER_READY":
            raise RuntimeError(f"预热服务启动失败 {ready.decode(errors='replace')}")
        yield (perf_counter() - t) * 1000, _peak_mib(pid)
        proc.stdin.close()
        if proc.wait(timeout=15) or proc.stdout.read():
            raise RuntimeError("预热进程异常退出或污染 stdout")


def _round(root, env, *, warm=False, instrumented=False):
    def send(method, mid=None, **params):
        data = dict(jsonrpc="2.0", method=method, params=params)
        if mid:
            data["id"] = mid
        proc.stdin.write((json.dumps(data) + "\n").encode())
        proc.stdin.flush()
        if mid:
            frame = _line(proc.stdout)
            if not frame.startswith(b"{") or not frame.endswith(b"\n"):
                raise RuntimeError(f"协议帧缺失或被污染 {frame[:120]!r}")
            row = json.loads(frame)
            if row.get("id") != mid or row.get("jsonrpc") != "2.0" or "result" not in row:
                raise RuntimeError(f"无效响应 {method}")
            return row["result"]

    args = [PYTHON, *FLAGS, *(["-c", _COLD] if instrumented else [ENTRY]),
            "--root", root, "mcp", "--readonly", "--agent", "codex"]
    if warm:
        args.append("--warm")
    t = perf_counter()
    with child(args, env) as proc:
        init = send("initialize", 1, protocolVersion=_PROTOCOL, capabilities={},
                    clientInfo=dict(name="startup-bench", version="1"))
        a = perf_counter()
        send("notifications/initialized")
        tools = send("tools/list", 2)
        b = perf_counter()
        result = send("tools/call", 3, name="memory_recall", arguments=dict(scope="global", query="startupbench"))
        c = perf_counter()
        proc.stdin.close()
        if proc.wait(timeout=15) or proc.stdout.read():
            raise RuntimeError("进程异常退出或 stdout 存在多余输出")
        diag = proc.stderr.read().decode().strip()
        if warm and diag:
            raise RuntimeError(f"预热样本存在回退或异常，不能纳入统计 {diag}")
        if (init.get("protocolVersion") != _PROTOCOL or "memory_recall" not in {x["name"] for x in tools["tools"]}
                or result.get("isError") or len(result["content"]) != 1
                or "startupbench" not in result["content"][0]["text"]):
            raise RuntimeError("握手或首次有效召回失败")
    row = dict(process_to_initialize=a-t, tools_list=b-a, process_to_list=b-t,
               first_query=c-b, process_to_query=c-t)
    if instrumented:
        entry, imported, parsed, sdk, adapter, authorized = map(float, diag.split())
        row.update(process_entry=entry-t, cli_import=imported-entry, cli_parse=parsed-imported,
                   sdk_import=sdk-parsed, adapter_import=adapter-sdk, authorization=authorized-adapter,
                   initialize=a-authorized, handshake=b-authorized)
    return {k: round(1000*v, 3) for k, v in row.items()}


def _summary(rows):
    def stats(key):
        values = sorted(r[key] for r in rows)
        return dict(p50=round(statistics.median(values), 3), p95=values[math.ceil(len(values)*.95)-1])
    return {k: stats(k) for k in rows[0]}


def _cold_gate(report, baseline):
    if baseline is None:
        return dict(status="not_evaluated", reason="缺少同口径未插桩冷启动基线")
    if (not isinstance(baseline, dict)
            or any(baseline.get(k) != report[k] for k in ("environment", "rounds", "unit", "cold_method"))):
        raise ValueError("基线的环境、轮数、单位或冷启动口径不匹配")
    try:
        prior = baseline["cold"]["process_to_list"]
        values = [prior[k] for k in ("p50", "p95")]
    except (KeyError, TypeError) as exc:
        raise ValueError("缺少冷启动基线分位数") from exc
    if not all(type(v) in (float, int) and math.isfinite(v) and v > 0 for v in values) or values[0] > values[1]:
        raise ValueError("冷启动基线分位数无效")
    current = report["cold"]["process_to_list"]
    delta = {k: round(current[k] - prior[k], 3) for k in ("p50", "p95")}
    return dict(status="passed" if max(delta.values()) <= 0 else "failed",
                metric="process_to_list", baseline=prior, delta_ms=delta)


def benchmark(rounds, *, baseline=None):
    if rounds < 2 or Path(sys.executable) != PYTHON:
        raise ValueError("至少两轮，须使用项目 .venv 解释器")
    with isolated() as root:
        hub = Service(root)
        hub.record("global", "fact", "startupbench", "startupbench", sync=False)
        hub.archive.initialize()
        with hub.db.read() as db, hub.archive._read() as archive:
            versions = [conn.execute("PRAGMA user_version").fetchone()[0] for conn in (db, archive)]
        env = environment(root)
        cold = [_round(root, env) for _ in range(rounds)]
        stages = [_round(root, env, instrumented=True) for _ in range(rounds)]
        env["MEMHUB_MCP_WARM_KEY"] = os.urandom(32).hex()
        with worker(root, env) as (preload, idle_peak):
            warm = [_round(root, env, warm=True) for _ in range(rounds)]
    summary = _summary(warm)
    report = dict(environment=dict(environment_report(), windows=list(sys.getwindowsversion()), flags=FLAGS,
                                 cpu_count=os.cpu_count(), protocol=_PROTOCOL, schemas=versions),
                rounds=rounds, unit="ms", seed=42, stdout_non_protocol=0, warm_fallbacks=0,
                cold_method=_METHOD,
                method="各组独立取样，P50 为中位数，P95 取向上取整秩。固定单条夹具，codex readonly，不清系统缓存。"
                       "cold 直接执行 hub.py，用于和基线比较。cold_instrumented 另起进程以 -c 提前导入 SDK，"
                       "只用于分阶段分析，授权含根预检、Service 与工具构造。"
                       "process_to_list 自创建子进程至列表返回，预热含新 CLI、受限管道、鉴权与 SDK 握手，"
                       "含首条连接，不含一次性预载。首查为单次 memory_recall 往返。",
                cold=_summary(cold), cold_instrumented=_summary(stages),
                worker_preload=round(preload, 3), idle_peak_mib=idle_peak, warm=summary)
    comparison = _cold_gate(report, baseline)
    checks = dict(schemas=versions == [SCHEMA_VERSION, 1], idle_peak=idle_peak <= 100,
                  warm_handshake=summary["process_to_list"]["p95"] <= 500,
                  warm_tools=summary["tools_list"]["p95"] <= 100)
    ok = all(checks.values()) and comparison["status"] != "failed"
    return dict(report, gates=dict(checks, cold_regression=comparison),
                passed=None if ok and baseline is None else ok)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--rounds", type=int, default=20)
    cli.add_argument("--json", action="store_true")
    cli.add_argument("--baseline", type=Path, help="同环境、同轮数的未插桩基准 JSON，比较至工具列表的 P50 和 P95")
    args = cli.parse_args()
    report = benchmark(args.rounds, baseline=json.loads(args.baseline.read_bytes()) if args.baseline else None)
    print(json.dumps(report, ensure_ascii=False, indent=None if args.json else 2))
    raise SystemExit(1 if report["passed"] is False else 0)
