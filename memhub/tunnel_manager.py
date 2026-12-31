"""个人 Plus 隧道的本机配置、官方客户端下载与进程托管。"""
import base64
from contextlib import suppress
from hashlib import file_digest
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from time import monotonic
from urllib import request
from urllib.error import URLError
import zipfile
import zlib

from . import external_agent, updates
from .archive_backup import _dpapi, _publish_bytes
from .catalog import open_file, plain_file
from .config import ENTRY, PYTHON, checked_path, data_path, desktop_root, local_app_data_path, overlaps
from .coordination import _handle, control, key, save_state
from .local_state import unique_keys
from .models import HubError, invalid, now
from .roundtable.win_job import WinJobObject


AGENT = "web_chatgpt_memory"
_NAME = "tunnel-client.exe"
_CREDENTIAL = "web_chatgpt_tunnel_cred.dpapi.json"
_RELEASE = "https://api.github.com/repos/openai/tunnel-client/releases/latest"
_ASSETS = "https://github.com/openai/tunnel-client/releases/download/"
_KEY = "CONTROL_PLANE_API_KEY"
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_STARTUP = "MemoBridge"
_SYSTEM_ENV = frozenset(("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATH", "PATHEXT",
                         "USERPROFILE", "HOME", "APPDATA", "TEMP", "TMP", "PROGRAMDATA",
                         "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
                         "MEMHUB_TEST_HOST", "MEMHUB_TEST_ROOT"))


def _read_release_file(url, limit, *, asset=False):
    with updates._DownloadDeadline(monotonic() + 30) as watch:
        http = request.build_opener(updates._NoRedirect(), updates._DownloadHTTPS(watch))
        headers = {"User-Agent": "MemoBridge", "Accept-Encoding": "identity"}
        if asset:
            response = updates._open_asset(http, url, headers, None, watch, _ASSETS)
        else:
            headers["Accept"] = "application/vnd.github+json"
            response = watch.open(http, request.Request(_RELEASE, headers=headers))
        with response:
            raw = response.read(limit + 1)
            if response.status != 200 or len(raw) > limit:
                raise HubError("UPDATE_HTTP", "官方发布文件响应无效。")
            return raw


def _asset_urls(raw):
    try:
        release = json.loads(raw, object_pairs_hook=unique_keys)
        tag = release["tag_name"]
        if (not updates._version(tag) or release["draft"] is not False or release["prerelease"] is not False):
            raise ValueError
        archive = f"tunnel-client-{tag}-windows-amd64.zip"
        assets = release["assets"]
        urls = [_ASSETS + tag + "/" + name for name in (archive, "SHA256SUMS.txt")]
        for name, url in zip((archive, "SHA256SUMS.txt"), urls):
            if [row["browser_download_url"] for row in assets if row["name"] == name] != [url]:
                raise ValueError
        return archive, *urls
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise HubError("UPDATE_HTTP", "官方发布缺少唯一的 Windows amd64 ZIP 或 SHA256SUMS.txt。") from None


def _expected_digest(raw, archive):
    try:
        entries = {}
        for row in raw.decode("utf-8-sig").splitlines():
            if not row:
                continue
            match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *]([A-Za-z0-9_.-]+)", row)
            if not match or match[2] in entries:
                raise ValueError
            entries[match[2]] = match[1].lower()
        return entries[archive]
    except (KeyError, ValueError):
        raise HubError("UPDATE_CHECKSUM", "官方 SHA256SUMS.txt 格式无效或缺少客户端 ZIP 摘要。") from None


def fetch_official(work, *, read=_read_release_file, download=updates._download):
    """验证整份 ZIP 后仅将官方客户端程序写入调用方的本机暂存目录。"""
    try:
        name, archive_url, sums_url = _asset_urls(read(_RELEASE, 2 * 1024**2))
        digest = _expected_digest(read(sums_url, 64 * 1024, asset=True), name)
        archive = work / name
        download(archive_url, archive, work / "transfer.json", digest, None, lambda *_a, **_kw: None,
                 download_prefix=_ASSETS)
        if updates._checksum(archive) != digest:
            raise HubError("UPDATE_CHECKSUM", "客户端 ZIP 与官方 SHA-256 摘要不匹配。")
    except TimeoutError:
        raise HubError("UPDATE_TIMEOUT", "读取官方发布超时，请检查网络或代理。") from None
    except (OSError, URLError, HTTPException):
        raise HubError("UPDATE_CONNECTION", "无法读取官方发布，请检查网络或代理。") from None
    try:
        with zipfile.ZipFile(archive) as bundle:
            items = bundle.infolist()
            if (len(items) > 256 or len({item.filename.casefold() for item in items}) != len(items)
                    or sum(item.file_size for item in items) > 256 * 1024**2):
                raise ValueError
            names = [updates._member(item) for item in items]
            if _NAME not in names or not bundle.getinfo(_NAME).file_size:
                raise ValueError
            target = work / _NAME
            with bundle.open(_NAME) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
                output.flush()
                os.fsync(output.fileno())
    except (ValueError, OSError, RuntimeError, zipfile.BadZipFile, zlib.error):
        raise HubError("UPDATE_EXTRACT", "官方 ZIP 内容不安全或缺少客户端程序。") from None
    return target


def _credentials(tunnel_id, runtime_key):
    if not isinstance(tunnel_id, str) or not re.fullmatch(r"tunnel_(?:[a-z0-9]{4}_)?[a-z0-9]{32}", tunnel_id):
        invalid("请填写完整的个人隧道 ID。")
    if not isinstance(runtime_key, str) or not re.fullmatch(r"[\x21-\x7e]{1,4096}", runtime_key):
        invalid("请填写有效的 Runtime API Key。")
    return {"tunnel_id": tunnel_id, "runtime_key": runtime_key}


def _child_health(path):
    try:
        with path.open("rb") as stream:
            value = stream.read(128).decode("ascii").strip()
        match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/?", value)
        if not match or int(match[1]) > 65535:
            return "starting"
        # 只接触客户端自己写入的回环端口，不经过代理、DNS 或重定向。
        connection = HTTPConnection("127.0.0.1", int(match[1]), timeout=0.5)
        try:
            connection.request("GET", "/health/control-plane")
            with connection.getresponse() as response:
                if response.status == 404:
                    return "legacy"
                if response.status != 200:
                    return "starting"
                raw = response.read(24577)
                if len(raw) > 24576:
                    return "starting"
                state = json.loads(raw)
        finally:
            connection.close()
        if state.get("schema_version") != 1 or state.get("component") != "control-plane":
            return "starting"
        if state.get("status") == "degraded" and (state.get("details") or {}).get("http_status") in (401, 403):
            return "denied"
        return {"ok": "running", "degraded": "reconnecting"}.get(state.get("status"), "starting")
    except (OSError, HTTPException, ValueError, RecursionError, AttributeError, TypeError):
        return "starting"


class _WinRun:
    def read(self):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
                value, kind = winreg.QueryValueEx(key, _STARTUP)
                return value if kind == winreg.REG_SZ else ""
        except FileNotFoundError:
            return None

    def write(self, value):
        import winreg
        if value is None:
            with suppress(FileNotFoundError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0,
                                                            winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, _STARTUP)
        else:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, _STARTUP, 0, winreg.REG_SZ, value)


class TrayStartup:
    def __init__(self, paths, *, registry=None, resolve_entry=None):
        self.paths = paths
        self.registry = registry if registry is not None else (None if paths.isolated else _WinRun())
        self.resolve_entry = resolve_entry or self._stable_entry

    def _stable_entry(self):
        if self.paths.isolated:
            return None
        base = desktop_root(self.paths.install_root)
        if base and (entry := data_path(base, "MemoBridge.exe")).is_file():
            return entry
        return None

    def _command(self):
        if (entry := self.resolve_entry()) is None:
            return None
        args = [str(entry), "--tray", "--root", str(self.paths.user_root)]
        local = self.paths.local_app_data
        if local is None and not self.paths.isolated and (raw := os.getenv("LOCALAPPDATA")):
            normal = Path(os.getenv("USERPROFILE", "")) / "AppData" / "Local"
            if Path(raw) != normal:
                local = local_app_data_path(raw)
        if local is not None:
            args += ["--local-app-data", str(local)]
        return subprocess.list2cmdline(args)

    def status(self):
        try:
            expected = self._command() if self.registry is not None else None
            actual = self.registry.read() if self.registry is not None else None
        except OSError:
            raise HubError("IO_ERROR", "无法读取当前用户的开机启动项。") from None
        return {"enabled": actual is not None, "available": expected is not None,
                "current_profile": expected is not None and actual == expected}

    def set(self, enabled):
        if type(enabled) is not bool:
            invalid("开机自启状态须为布尔值。")
        if self.registry is None:
            raise HubError("FORBIDDEN", "隔离模式不访问 Windows 注册表。")
        try:
            command = self._command() if enabled else None
            if enabled and not command:
                raise HubError("NOT_CONFIGURED", "请从忆桥桌面安装版的稳定入口启用开机自启。")
            if command and len(command.encode("utf-16-le")) // 2 > 259:
                invalid("开机启动命令超过 Windows 长度限制，请缩短安装或资料路径。")
            self.registry.write(command)
        except OSError:
            raise HubError("IO_ERROR", "无法修改当前用户的开机启动项。") from None
        return self.status()


class TunnelManager:
    def __init__(self, hub, *, spawn=None, fetch=None, protect=_dpapi, health=None, clock=monotonic):
        self.hub = hub
        self.paths = hub.runtime
        local = control(self.paths)
        if not self.paths.isolated:
            for name in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
                if (folder := os.getenv(name)) and overlaps(local, Path(folder).resolve()):
                    invalid("隧道托管目录必须位于本机非同步目录。")
        self.home = data_path(local, "local", key(self.paths.user_root))
        self.managed = data_path(self.home, "tools", "tunnel-client", _NAME)
        self.credential = data_path(self.home, _CREDENTIAL)
        self.legacy = (data_path(local, _CREDENTIAL), data_path(local, "local", _CREDENTIAL))
        self.config = data_path(self.home, "client.json")
        self.managed_receipt = data_path(self.home, "official_client.json")
        self.profile = data_path(self.home, "managed.yaml")
        self.health_url = data_path(self.home, "health.url")
        self._lease = None
        self._running_config = None
        self._spawn = spawn or (self._start_job if not self.paths.isolated else None)
        self._fetch = fetch or (fetch_official if not self.paths.isolated else None)
        self._probe = health or (_child_health if not self.paths.isolated else lambda _: "starting")
        self._protect = protect
        self._clock = clock
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._thread = None
        self._job = self._doctor_job = None
        self._closed = self._enabled = False
        self._failures = 0
        self._retry_at = 0
        self._download = {"state": "idle", "error": ""}
        self._status = {"status": "unconfigured", "error": "", "last_checked_at": None}

    def _public_path(self, path):
        path = checked_path(self.paths.external(path))
        if path.name.casefold() != _NAME:
            invalid("请选择名为 tunnel-client.exe 的本机程序。")
        plain_file(path)
        return path

    def _client(self):
        manual = self.config.is_file()
        receipt = self.config if manual else self.managed_receipt
        if not receipt.is_file():
            return None
        with checked_path(receipt).open("rb") as stream:
            doc = json.loads(stream.read(8193), object_pairs_hook=unique_keys)
        digest = doc.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise HubError("CONFLICT", "此客户端尚无已确认摘要，请重新确认本机程序或下载官方客户端。")
        return self._public_path(doc["path"] if manual else self.managed), digest

    def _detected_clients(self):
        local = self._local_app_data()
        folders = [local / "Programs" / "tunnel-client", local / "Microsoft" / "WinGet" / "Links"]
        folders.extend(Path(p) for p in os.get_exec_path() if Path(p).is_absolute())
        found = {}
        for folder in folders:
            with suppress(HubError, OSError, ValueError):
                path = self._public_path(folder / _NAME)
                if path != self.managed:
                    found[path] = str(path)
        return list(found.values())

    @staticmethod
    def _read_envelope(path):
        with checked_path(path).open("rb") as stream:
            raw = stream.read(32769)
        if len(raw) > 32768:
            raise ValueError
        return json.loads(raw, object_pairs_hook=unique_keys)

    def _decrypt_envelope(self, envelope):
        if set(envelope) != {"version", "ciphertext"} or envelope["version"] != 1:
            raise ValueError
        data = json.loads(self._protect(base64.b64decode(envelope["ciphertext"], validate=True), protect=False),
                          object_pairs_hook=unique_keys)
        return _credentials(**data)

    def _decrypt(self):
        return self._decrypt_envelope(self._read_envelope(self.credential))

    def _report(self, status, error=""):
        self._status = {"status": status, "error": error, "last_checked_at": now()}

    def status(self):
        with self._lock:
            try:
                client = self._client()
            except HubError as exc:
                return self._snapshot(None) | {"status": "error", "error": exc.message}
            except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
                return self._snapshot(None)
            return self._snapshot(client)

    def _snapshot(self, client):
        return dict(self._status, client_path=str(client[0]) if client else None,
                    detected_clients=self._detected_clients(),
                    has_credentials=self.credential.is_file(), legacy_credentials=any(p.is_file() for p in self.legacy),
                    download=dict(self._download))

    def _ensure_open(self):
        if self._closed:
            raise HubError("STOPPING", "隧道托管正在关闭。")

    def set_path(self, path):
        if not isinstance(path, str) or len(path) > 2048:
            invalid("请填写本机 tunnel-client.exe 的绝对路径。")
        with self._lock:
            self._ensure_open()
            if path:
                try:
                    validated = self._public_path(path)
                    if validated == self.managed:
                        invalid("请选择其他本机程序，或使用官方客户端下载入口。")
                    with open_file(validated) as stream:
                        digest = file_digest(stream, "sha256").hexdigest()
                except (OSError, HubError, ValueError):
                    invalid("无法核验本机 tunnel-client.exe，请检查路径是否存在及是否为普通文件。")
                self.home.mkdir(parents=True, exist_ok=True)
                save_state(self.config, {"path": str(validated), "sha256": digest})
            else:
                checked_path(self.config).unlink(missing_ok=True)
            self.refresh(restart=True)
            return self.status()

    def import_credentials(self):
        with self._lock:
            self._ensure_open()
            if self.credential.is_file():
                raise HubError("CONFLICT", "当前资料根已有凭据，请先清除后再导入。")
            legacy = next((path for path in self.legacy if path.is_file()), None)
            if legacy is None:
                raise HubError("NOT_CONFIGURED", "未找到可导入的旧版 DPAPI 凭据。")
            try:
                doc = self._read_envelope(legacy)
                if isinstance(doc, dict) and doc.keys() == {"tunnel_id", "api_key_dpapi"}:
                    ciphertext = bytes.fromhex(doc["api_key_dpapi"])
                    runtime_key = self._protect(ciphertext, protect=False).decode("utf-16-le")
                    payload = _credentials(doc["tunnel_id"], runtime_key)
                else:
                    payload = self._decrypt_envelope(doc)
            except (HubError, OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
                raise HubError("INVALID_ARGUMENT", "旧版 DPAPI 凭据无法读取或校验，请重新录入。") from None
            return self.save_credentials(**payload)

    def save_credentials(self, tunnel_id, runtime_key):
        payload = _credentials(tunnel_id, runtime_key)
        with self._lock:
            self._ensure_open()
            try:
                ciphertext = self._protect(json.dumps(payload).encode(), protect=True)
                checked_path(self.home).mkdir(parents=True, exist_ok=True)
                self._stop()
                external_agent.invalidate_binding(self.hub)
                save_state(self.credential, {"version": 1, "ciphertext": base64.b64encode(ciphertext).decode("ascii")})
            except (HubError, OSError, ValueError):
                raise HubError("IO_ERROR", "无法加密保存本机隧道凭据。") from None
            self.refresh(restart=True)
            return self.status()

    def clear_credentials(self):
        with self._lock:
            self._ensure_open()
            self._stop()
            external_agent.invalidate_binding(self.hub)
            checked_path(self.credential).unlink(missing_ok=True)
            self.refresh(restart=True)
            return self.status()

    def download(self):
        if self._fetch is None:
            raise HubError("FORBIDDEN", "隔离模式不访问官方发布服务器。")
        with self._lock:
            self._ensure_open()
            if self._download["state"] != "downloading":
                self._download = {"state": "downloading", "error": ""}
                threading.Thread(target=self._install, name="MemoBridge-tunnel-download", daemon=True).start()
            return self.status()

    def _install(self):
        error = ""
        try:
            folder = checked_path(self.managed.parent)
            folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=folder, prefix=".download-") as temp:
                path = self._fetch(Path(temp))
                digest = updates._checksum(path)
                with self._lock:
                    self._ensure_open()
                    self._stop()
                    os.replace(path, checked_path(self.managed))
                    save_state(self.managed_receipt, {"sha256": digest})
                    checked_path(self.config).unlink(missing_ok=True)
                    self.refresh(restart=True)
        except HubError as exc:
            # 只发布固定诊断，第三方回复和 URL 不进入状态。
            error = {
                "UPDATE_CHECKSUM": "官方 ZIP 的 SHA-256 校验失败。",
                "UPDATE_EXTRACT": "官方 ZIP 内容无法安全解包。",
                "UPDATE_TIMEOUT": "官方下载超时，请检查网络或代理后重试。",
                "UPDATE_CONNECTION": "无法连接官方发布，请检查网络或代理。",
                "UPDATE_HTTP": "无法核验官方发布地址或资产清单。",
            }.get(exc.code, "无法安装官方客户端。")
        except Exception:
            error = "无法安装官方客户端。"
        finally:
            with self._lock:
                self._download = {"state": "error" if error else "ready", "error": error}

    def _local_app_data(self):
        return self.paths.local_app_data or (self.paths.control_root if self.paths.isolated
                                            else local_app_data_path(self.paths.control_root.parent))

    def _prepare(self, action, client, credentials):
        path, digest = client
        local = self._local_app_data()
        args = [*self.paths.arguments()]
        if self.paths.local_app_data is None and not self.paths.isolated:
            args.extend(("--local-app-data", str(local)))
        # 先从 MCP 子进程环境移除隧道密钥，再加载任何应用代码。
        bootstrap = ("import os,runpy,sys; os.environ.pop('CONTROL_PLANE_API_KEY',None); sys.argv.pop(0); "
                     "sys.path.insert(0,os.path.dirname(sys.argv[0])); runpy.run_path(sys.argv[0],run_name='__main__')")
        stdio = [PYTHON, "-B", "-u", "-Xutf8", "-c", bootstrap, ENTRY, *args, "mcp",
                 "--agent", AGENT, "--propose-only"]
        command = " ".join(json.dumps(str(arg).replace("\\", "/"), ensure_ascii=False) for arg in stdio)
        # JSON 字符串是 YAML 双引号标量的安全子集。真实隧道 ID 仅出现在客户端 argv。
        yaml = ("config_version: 1\ncontrol_plane:\n  api_key: env:CONTROL_PLANE_API_KEY\n"
                "health:\n  listen_addr: '127.0.0.1:0'\nmcp:\n  commands:\n"
                f"    - channel: main\n      command: {json.dumps(command, ensure_ascii=False)}\n")
        self.home.mkdir(parents=True, exist_ok=True)
        profile = yaml.encode("utf-8")
        try:
            with checked_path(self.profile).open("rb") as stream:
                previous = stream.read(len(profile) + 1)
        except FileNotFoundError:
            previous = None
        if profile != previous:
            _publish_bytes(self.profile, profile)
        env = {name: value for name, value in os.environ.items() if name.upper() in _SYSTEM_ENV}
        env.update(LOCALAPPDATA=str(local), **{_KEY: credentials["runtime_key"]})
        argv = [str(path), action, "--profile-file", self.profile.as_posix(), "--control-plane.tunnel-id",
                credentials["tunnel_id"]]
        if action == "run":
            checked_path(self.health_url).unlink(missing_ok=True)
            argv += ["--health.url-file", self.health_url.as_posix(), "--admin-ui.enabled=false"]
        # 读句柄禁止写入和替换，覆盖核验至 CreateProcess 的整个区间。
        with open_file(path) as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                raise HubError("CONFLICT", "客户端文件已变化，请重新确认本机程序或下载官方客户端。")
            return self._spawn(argv, env=env, cwd=self.home)

    @staticmethod
    def _start_job(argv, **kwargs):
        job = WinJobObject()
        try:
            child = job.spawn(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, **kwargs)
        except BaseException:
            job.close()
            raise
        return job, child

    @staticmethod
    def _terminate(pair):
        job, child = pair
        try:
            with suppress(OSError):
                job.terminate()
        finally:
            job.close()
        with suppress(OSError, subprocess.TimeoutExpired):
            child.wait(timeout=1)

    def _stop(self, *, doctor=True):
        if self._job is not None:
            pair, self._job = self._job, None
            self._terminate(pair)
        if self._lease is not None:
            lease, self._lease = self._lease, None
            lease.__exit__(None, None, None)
        self._running_config = None
        if doctor and self._doctor_job is not None:
            pair, self._doctor_job = self._doctor_job, None
            self._terminate(pair)

    def doctor(self):
        if self._spawn is None:
            raise HubError("FORBIDDEN", "隔离模式不启动外部客户端。")
        with self._lock:
            self._ensure_open()
            if self._doctor_job is not None:
                raise HubError("CONFLICT", "隧道自检正在执行。")
            try:
                path = self._client()
                if not path or not self.credential.is_file():
                    raise HubError("NOT_CONFIGURED", "请先配置本机客户端和加密凭据。")
                pair = self._doctor_job = self._prepare("doctor", path, self._decrypt())
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
                raise HubError("IO_ERROR", "无法启动隧道自检，请核对客户端和凭据。") from None
        try:
            if pair[1].wait(timeout=20) != 0:
                return {"passed": False, "connected": False, "message": "本地预检失败，请核对客户端、凭据与网络。"}
            self._observe()
            with self._lock:
                connected = self._status["status"] == "running"
            return {"passed": True, "connected": connected,
                    "message": ("本地预检通过，控制面已连通。" if connected else
                                "本地预检通过。控制面尚未确认连通，详情见隧道状态。")}
        except subprocess.TimeoutExpired:
            return {"passed": False, "connected": False, "message": "隧道自检超时。"}
        finally:
            with self._lock:
                if self._doctor_job is pair:
                    self._doctor_job = None
                    self._terminate(pair)

    def _retry(self, message):
        self._failures += 1
        self._retry_at = self._clock() + min(60, 2 ** min(self._failures - 1, 6))
        self._report("reconnecting", message)

    def refresh(self, *, restart=False):
        with self._lock:
            if self._closed:
                return
            try:
                agent = external_agent.get_agent(self.hub, AGENT)
                enabled = self.hub._writable and agent["enabled"]
                if enabled and not external_agent._verified_binding(self.hub, agent):
                    self._stop()
                    self._report("error", external_agent._UNVERIFIED)
                    return
                if restart or self._enabled != enabled:
                    self._stop()
                    self._enabled, self._failures, self._retry_at = enabled, 0, 0
                credential = checked_path(self.credential)
                client = self._client() if credential.is_file() else None
                fingerprint = (client, credential.stat().st_mtime_ns) if client else None
            except HubError as exc:
                self._stop(doctor=False)
                self._report("error", exc.message)
                return
            except (OSError, KeyError, ValueError, TypeError, AttributeError, RecursionError):
                self._stop(doctor=False)
                self._report("error", "隧道配置或本机程序不可读取，请重新核对。")
                return
            if self._job is not None and fingerprint != self._running_config:
                self._stop()
                self._failures = self._retry_at = 0
            if not fingerprint:
                self._stop(doctor=False)
                self._report("unconfigured")
            elif not enabled:
                self._report("stopped")
            elif self._spawn is None:
                self._report("error", "隔离模式未接入隧道进程。")
            elif self._job is not None:
                if self._job[1].poll() is not None:
                    self._stop(doctor=False)
                    self._retry("客户端已退出，等待重连。")
            elif self._clock() >= self._retry_at:
                try:
                    credentials = self._decrypt()
                except (HubError, OSError, KeyError, ValueError, TypeError, RecursionError):
                    self._report("error", "当前用户无法解密隧道凭据，请清除后重新保存。")
                    return
                try:
                    lease = _handle(data_path(self.home, "runner.lock"), exclusive=True, existing=False)
                    lease.__enter__()
                    self._lease = lease
                    self._job = self._prepare("run", client, credentials)
                    self._running_config = fingerprint
                    self._report("starting" if not self._failures else "reconnecting")
                except HubError as exc:
                    self._stop(doctor=False)
                    if exc.code == "CONFLICT":
                        self._report("error", exc.message)
                        return
                    message = ("另一个忆桥服务正在托管此隧道。" if exc.code == "MIGRATION_BUSY" else
                               "客户端启动失败，请检查本机程序和网络。")
                    self._retry(message)
                except (OSError, ValueError):
                    self._stop(doctor=False)
                    self._retry("客户端启动失败，请检查本机程序和网络。")

    def _observe(self):
        with self._lock:
            pair = self._job
        if pair is None:
            return
        observed = self._probe(self.health_url)
        with self._lock:
            if self._job is not pair:
                return
            if observed == "running":
                self._failures = 0
                self._report("running")
            elif observed == "legacy":
                self._report("error", "此客户端未提供控制面状态，请更新官方客户端。")
            elif observed == "denied":
                self._report("error", "控制面拒绝访问，请核对个人账号和 Runtime Key 的 Tunnels Read + Use 权限。")
            elif observed == "reconnecting" or self._status["status"] in ("running", "reconnecting"):
                self._report("reconnecting", "正在等待客户端恢复控制面连接。")
            else:
                self._report("starting")

    def start(self):
        with self._lock:
            if self._closed or self._thread is not None:
                return
            self._thread = threading.Thread(target=self._run, name="MemoBridge-tunnel", daemon=True)
            self._thread.start()

    def _run(self):
        while not self._wake.is_set():
            self.refresh()
            self._observe()
            self._wake.wait(2)

    def close(self):
        with self._lock:
            self._closed = True
            self._wake.set()
            self._stop()
            self._report("stopped")
        if self._thread is not None:
            self._thread.join()
