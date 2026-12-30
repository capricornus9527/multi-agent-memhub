"""只管理版本化桌面安装中的 components/pet；不写用户配置或主库。"""
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from uuid import uuid4
import zipfile
import zlib

from . import config, pet_component as pet, pet_process, updates
from .config import checked_path, data_path, overlaps
from .coordination import save_state
from .db import file_lock
from .local_state import unique_keys
from .models import HubError, invalid


def _base(paths):
    core = config.ROOT
    base = config.desktop_root(core)
    if not base or config.builtin_pet(core):
        raise HubError("PET_BUILTIN", "仅拆分安装版支持桌宠组件独立装卸。")
    # 嵌入版隔离测试的模拟宿主和用户夹具位于该副本自身的 ROOT 下。
    if paths.isolated:
        if not (base.is_relative_to(paths.sandbox) or paths.sandbox.is_relative_to(core)):
            invalid("组件目录超出测试夹具")
    elif paths.install_root != core or overlaps(base, paths.user_root) or config.test_host() is not None:
        invalid("组件目录与当前安装不匹配")
    return base


def _idle(folder):
    return (not updates._busy(folder, directory=True)
            and all(not updates._busy(path, directory=directory) for path, directory, _ in pet.tree(folder)))


def _discard(folder):
    if checked_path(folder).exists():
        if not _idle(folder):
            raise HubError("PET_BUSY", "桌宠组件文件被占用，请退出相关进程后重试。")
        shutil.rmtree(folder)


def _restore(slot, record):
    # 修改任何指针之前先核对完整记录，异常数据绝不能授权删除旧版本。
    for key in ("old", "previous"):
        value = record[key]
        if value is not None and (not isinstance(value, dict) or not updates._version(value.get("active"))):
            raise ValueError
    if record["old"] is None:
        digest = record.get("target_manifest")
        if (not updates._version(record.get("target")) or record["previous"] is not None
                or not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)):
            raise ValueError
        target = data_path(slot, "versions", record["target"])
        current = pet.pointer(slot / "active.json")
        if current and (current["active"] != target.name or current.get("manifest_sha256") != digest):
            raise ValueError
        if target.exists() and updates._checksum(data_path(target, "MANIFEST.json")) != digest:
            raise ValueError
    else:
        old = record["old"]
        pet.verify(data_path(slot, "versions", old["active"]), old["active"],
                   manifest_hash=old.get("manifest_sha256"))
    for name, key in (("active", "old"), ("previous", "previous")):
        value = record[key]
        path = data_path(slot, name + ".json")
        if value is None:
            path.unlink(missing_ok=True)
        else:
            save_state(path, value)
    if record["old"] is None:
        _discard(target)
    (slot / "pending.json").unlink()
    pet.invalidate()


def _prune(slot, warnings):
    versions = data_path(slot, "versions")
    if not versions.exists():
        return
    active = pet.pointer(slot / "active.json")
    if active is None:
        return
    # 只有指针及其指向的正文都可信，才可据此决定其他目录可删。
    pet.verify(data_path(versions, active["active"]), active["active"], manifest_hash=active.get("manifest_sha256"))
    previous = pet.pointer(slot / "previous.json")
    keep = {active["active"], previous["active"] if previous else None}
    if pet_process.leases(slot):
        warnings.append("桌宠实例仍在运行，已暂缓清理更早的组件版本。")
        return
    for folder in versions.iterdir():
        if updates._version(folder.name) and folder.name not in keep:
            try:
                _discard(folder)
            except (HubError, OSError, ValueError):
                warnings.append(f"桌宠 {folder.name} 目录被占用或异常，已跳过清理。")


def _recover(slot, warnings, uninstall):
    # 卸载在整槽改名时提交。中断只会留下已经脱离活动路径的回收目录。
    _discard(slot.with_name(".pet-removing"))
    if uninstall or not slot.exists():
        return
    pending = data_path(slot, "pending.json")
    if pending.exists():
        _restore(slot, pet.read(pending, 16384))
    _discard(data_path(slot, "staging"))
    _prune(slot, warnings)


@contextmanager
def _locked(base, warnings, *, uninstall=False):
    # 锁文件位于可整体移走的槽外，file_lock 同时提供线程锁与 Windows 字节锁。
    try:
        with (file_lock(base / ".pet.lock", timeout=0),
              file_lock(base / ".pet.lock", timeout=0, offset=1)):
            slot = data_path(base, "components", "pet")
            _recover(slot, warnings, uninstall)
            yield slot
    except HubError as exc:
        if exc.code == "LOCK_TIMEOUT":
            raise HubError("PET_BUSY", "桌宠组件正在变更中，请稍后重试。") from exc
        raise
    except (ValueError, TypeError, KeyError, RecursionError, zipfile.BadZipFile, zlib.error,
            EOFError, NotImplementedError, OverflowError) as exc:
        raise HubError("PET_BROKEN", "桌宠包或组件目录校验失败，请检查清单、路径与文件摘要。") from exc
    except OSError as exc:
        raise HubError("IO_ERROR", "无法读写桌宠组件，请检查文件占用、磁盘空间与目录权限。") from exc


def recover(paths):
    """管理台打开时恢复未完成的事务；正常读取不需要创建组件槽。"""
    base = _base(paths)
    if not any(data_path(base, "components", name).exists() for name in ("pet", ".pet-removing")):
        return []
    warnings = []
    with _locked(base, warnings):
        return warnings


def _local(paths, base, source, package, expected):
    if not isinstance(source, str) or not source or len(source) > 1024 or "\x00" in source:
        invalid("请选择本机桌宠 ZIP 文件。")
    source = checked_path(paths.external(source))
    if (source.suffix.lower() != ".zip" or overlaps(source, paths.user_root)
            or overlaps(source, base) and not (paths.isolated and source.is_relative_to(paths.sandbox))
            or not source.is_file()):
        invalid("请选择程序和应用数据目录外的本地桌宠 ZIP。")
    if expected is not None and (not isinstance(expected, str) or not re.fullmatch("[0-9a-fA-F]{64}", expected)):
        invalid("SHA-256 应为 64 位十六进制字符串。")
    digest = sha256()
    with source.open("rb") as stream, package.open("xb") as output:
        size = os.fstat(stream.fileno()).st_size
        if not 0 < size <= updates._MAX_DOWNLOAD:
            invalid("离线桌宠包为空或超过下载大小上限。")
        count = 0
        while block := stream.read(updates._BLOCK):
            count += len(block)
            if count > size:
                raise ValueError
            digest.update(block)
            output.write(block)
    if count != size or expected and digest.hexdigest() != expected.lower():
        raise HubError("UPDATE_CHECKSUM", "本地桌宠包大小变化或 SHA-256 与提供的摘要不符。")
    return digest.hexdigest()


def _extract(package, folder, release):
    with zipfile.ZipFile(package) as archive:
        items = archive.infolist()
        if (len(items) > pet.MAX_FILES + 1 or len({i.filename.casefold() for i in items}) != len(items)
                or sum(i.file_size for i in items) > pet.MAX_TOTAL + pet.MAX_MANIFEST):
            raise ValueError
        for item in items:
            updates._member(item)
            if item.file_size > pet.MAX_FILE or item.external_attr & 0x10:
                raise ValueError
        info = archive.getinfo("MANIFEST.json")
        if info.file_size > pet.MAX_MANIFEST:
            raise ValueError
        raw = archive.read(info)
        doc = json.loads(raw, object_pairs_hook=unique_keys)
        tag = doc["version"]
        details = {}
        if not pet.validate(doc, tag, details):
            raise HubError("PET_INCOMPATIBLE", pet.incompatibility_message(details["incompatibility_reason"]))
        if release and tag != release["version"]:
            raise HubError("VERSION_CONFLICT", "桌宠清单版本与官方发布不一致。")
        if release and (any(doc[k] != v for k, v in release["pet_component"].items())
                        or release["manifest_sha256"] != sha256(raw).hexdigest()):
            raise HubError("UPDATE_CHECKSUM", "桌宠清单与官方构建记录不一致。")
        if set(archive.namelist()) != doc["files"].keys() | {"MANIFEST.json"}:
            raise ValueError
        folder.mkdir()
        for item in items:
            path = data_path(folder, item.filename)
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output, updates._BLOCK)
    manifest_hash = sha256(raw).hexdigest()
    if not pet.verify(folder, tag, manifest_hash=manifest_hash):
        raise ValueError
    return tag, manifest_hash


def _healthcheck(base, tag):
    """仅在一次性 -I 子进程内调用，不访问用户目录、不运行探针采样。"""
    import argparse
    import dis
    import importlib
    import sys

    state, folder = pet.probe(base, checking=True)
    if state != "installed" or folder != base / "components/pet/versions" / tag:
        raise ValueError
    root = folder / "addons/pet"
    sys.path[:0] = [str(folder), str(root / "providers")]
    from addons.pet import animation_spec, cli, web_api
    for module, names in ((cli, ("configure_parser", "handle_cli")), (web_api, ("overview", "resource", "write"))):
        if Path(module.__file__).parent != root:
            raise ValueError
        for name in names:
            fn = getattr(module, name, None)
            if not callable(fn) or not any(op.opname not in ("RESUME", "NOP", "RETURN_CONST", "RETURN_VALUE", "LOAD_CONST")
                                           for op in dis.get_instructions(fn)):
                raise ValueError
    parser = argparse.ArgumentParser()
    cli.configure_parser(parser)
    if parser.parse_args(["status"]).pet_action != "status" or not cli.handle_cli(parser.parse_args(["packs"]), folder):
        raise ValueError
    spec = animation_spec.shared_spec()
    if not spec or spec != json.loads((root / "animation_spec.json").read_bytes()):
        raise ValueError
    for name in pet.STAGE:
        if not (root / name).read_text("utf-8").strip():
            raise ValueError
    for name in ("stage.js", "stage.css"):
        if not web_api.resource(folder, name)[0]:
            raise ValueError
    for name in ("_common", *pet.PROVIDERS):
        module = importlib.import_module("addons.pet.providers." + name)
        if Path(module.__file__) != root / "providers" / (name + ".py"):
            raise ValueError
        if not callable(getattr(module, "authorized" if name == "_common" else "probe", None)):
            raise ValueError


def _health(base, tag):
    code = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "from memhub.pet_install import _healthcheck; _healthcheck(Path(sys.argv[2]), sys.argv[3]); print('ready')")
    try:
        result = subprocess.run([config.PYTHON, "-I", "-B", "-u", "-X", "utf8", "-c", code,
                                 Path(__file__).resolve().parents[1], base, tag], cwd=config.ROOT,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=25,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode or result.stdout.strip() != b"ready":
            raise ValueError
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        raise HubError("PET_HEALTH", "桌宠独立进程验活失败，已回退到安装前状态。") from exc


def _activate(paths, base, slot, staged, candidate, progress, stopped):
    current = data_path(slot, "active.json")
    previous = data_path(slot, "previous.json")
    pending = data_path(slot, "pending.json")
    old = pet.pointer(current)
    tag = candidate["active"]
    if old and updates._version(tag) < updates._version(old["active"]):
        raise HubError("VERSION_CONFLICT", "桌宠版本低于已安装版本。")
    target = data_path(slot, "versions", tag)
    target.parent.mkdir(exist_ok=True)
    reuse = target.exists()
    if not old and (previous.exists() or any(target.parent.iterdir())):
        raise HubError("PET_BROKEN", "缺少活动指针，已保留现有组件目录，请先移除异常组件。")
    if reuse:
        if not pet.verify(target, tag, manifest_hash=candidate["manifest_sha256"]):
            raise ValueError
        if old and old["active"] == tag:
            _health(base, tag)
            save_state(current, candidate)
            pet.invalidate()
            return False
    record = dict(old=old, previous=pet.pointer(previous), target=tag, target_manifest=candidate["manifest_sha256"])
    try:
        save_state(pending, record)
        if old:
            pet_process.stop(paths, slot, stopped)
        if not reuse:
            staged.rename(target)
        if old:
            save_state(previous, old)
        else:
            previous.unlink(missing_ok=True)
        save_state(current, candidate)
        progress("checking_health")
        _health(base, tag)
        pending.unlink()
        pet.invalidate()
    except BaseException:
        if pending.exists():
            _restore(slot, record)
        raise
    return True


def _uninstall(paths, slot, warnings, stopped):
    if not slot.exists():
        return False
    pet_process.stop(paths, slot, stopped)
    if not _idle(slot):
        raise HubError("PET_BUSY", "组件目录被占用，已取消卸载，请退出相关进程。")
    removed = slot.with_name(".pet-removing")
    slot.rename(removed)
    pet.invalidate()
    try:
        shutil.rmtree(removed)
    except OSError:
        warnings.append("组件已卸载，回收目录暂时被占用，下次操作时重试清理。")
    return True


@contextmanager
def _restore_on_failure(paths, stopped):
    try:
        yield
    except HubError as exc:
        if stopped:
            restored = pet_process.resume(paths, stopped)
            notice = ("已恢复原桌宠进程。" if restored else
                      "原桌宠进程未能全部恢复，请重启管理台或手动启动。")
            exc.message += notice
            exc.args = (exc.message,)
            exc.restart_required = not restored
            exc.warnings = [notice]
        raise


def manage(paths, action, *, path=None, sha256_digest=None, version=None, progress=lambda snapshot: None, opener=None):
    """同步执行；Web 的并发 GET 可读取进度。调用方不得持有数据库写锁。"""
    base = _base(paths)
    warnings = []
    snapshot = updates.progress_state()

    def publish(stage, **fields):
        snapshot.update(stage=stage, **fields)
        if stage != "downloading":
            snapshot.update(speed_bps=0, error_detail=None)
        progress(dict(snapshot))

    release = None
    changed = False
    stopped = {}
    with _restore_on_failure(paths, stopped), _locked(base, warnings, uninstall=action == "uninstall") as slot:
        if action in ("check", "install_online"):
            publish("checking")
            release = updates.pet_release(paths, opener=opener)
            latest = release["version"]
            if version is not None and latest != version:
                raise HubError("VERSION_CONFLICT", "官方桌宠版本已变化，请重新检查。")
            if action == "install_online":
                current = config.pet_component_status(paths.user_root)
                if current["installed"] and updates._version(latest) <= updates._version(current["component_version"]):
                    action = "check"  # 已安装同版或更高的兼容版本，无需下载或切换。
        if action == "uninstall":
            publish("uninstalling")
            changed = _uninstall(paths, slot, warnings, stopped)
        elif action in ("install_local", "install_online"):
            work = data_path(slot, "staging", uuid4().hex)
            work.mkdir(parents=True)
            staged = work / "payload"
            try:
                if action == "install_online":
                    source = "official_release"
                    digest = release["package_sha256"]
                    package = data_path(slot, ".download.part")
                    receipt = data_path(slot, ".download.json")
                    snapshot.update(asset_url=release["asset_url"], release_url=release["release_url"])
                    updates._download(release["asset_url"], package, receipt, digest, None, publish,
                                      download_prefix=updates._DOWNLOAD + release["release_tag"] + "/", opener=opener)
                    package = package.replace(work / updates._PET_ZIP)
                    receipt.unlink(missing_ok=True)
                else:
                    publish("verifying")
                    source = "local_zip"
                    package = work / updates._PET_ZIP
                    digest = _local(paths, base, path, package, sha256_digest)
                publish("extracting")
                tag, manifest_hash = _extract(package, staged, release)
                candidate = dict(active=tag, manifest_sha256=manifest_hash, source=source, package_sha256=digest)
                publish("switching")
                changed = _activate(paths, base, slot, staged, candidate, publish, stopped)
            finally:
                if not (slot / "pending.json").exists():
                    _prune(slot, warnings)
                try:
                    _discard(work)
                except (HubError, OSError, ValueError):
                    warnings.append("暂存目录将在下次组件操作时清理。")
        elif action != "check":
            invalid("未知桌宠组件操作")
        result = config.pet_component_status(paths.user_root)
        if release:
            result.update(latest_version=latest, latest_incompatible=release["latest_incompatible"],
                          update_available=updates._version(latest) > updates._version(result["component_version"]))
        if stopped and result["enabled"]:
            result["restart_required"] = True
        publish("complete")
        return dict(result, progress=snapshot, warnings=warnings, changed=changed)


def uninstall_pet_component(paths):
    return manage(paths, "uninstall")
