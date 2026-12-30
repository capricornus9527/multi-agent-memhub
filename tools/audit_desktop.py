"""只读比对 dist 预演实物和当前选包范围。不会执行包内代码或调用构建。"""
import argparse
from collections import Counter
from hashlib import sha256
import json
import os
import subprocess
from pathlib import PurePosixPath
import zipfile

if __package__:
    from . import build_desktop as builder
    from .release_check import CHANNEL, FILES, PET_FILES, ROOT, VERSION, _manifest, check_links
else:
    import build_desktop as builder
    from release_check import CHANNEL, FILES, PET_FILES, ROOT, VERSION, _manifest, check_links


def digest(data):
    return sha256(data).hexdigest()


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("清单键重复")
    return result


def resource_hash(setup):
    # 使用系统 .NET Framework 的只反射上下文。禁止执行安装器代码及读取外链资源。
    script = r"""
$ErrorActionPreference='Stop'
$assembly=[Reflection.Assembly]::ReflectionOnlyLoad([IO.File]::ReadAllBytes($env:MEMHUB_AUDIT_SETUP))
$names=$assembly.GetManifestResourceNames()
if (!$assembly.ReflectionOnly -or $names.Length -ne 1 -or $names[0] -cne 'MemHub.zip') { throw 'invalid resource' }
$info=$assembly.GetManifestResourceInfo('MemHub.zip')
if ($info.FileName -or $info.ReferencedAssembly -or [int]$info.ResourceLocation -ne 5) { throw 'linked resource' }
$stream=$assembly.GetManifestResourceStream('MemHub.zip')
$hash=[Security.Cryptography.SHA256]::Create()
try {
 [BitConverter]::ToString($hash.ComputeHash($stream)).Replace('-', '')
} finally { $stream.Dispose(); $hash.Dispose() }
"""
    shell = os.path.join(os.environ["WINDIR"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, timeout=45, env=dict(os.environ, MEMHUB_AUDIT_SETUP=str(setup)))
    if result.returncode:
        raise ValueError("无法核对安装器嵌入资源")
    return result.stdout.decode("ascii").strip().lower()


def inspect(details=False, folder=None):
    rehearsal = folder is not None
    folder = builder.rehearsal_folder(folder) if rehearsal else ROOT / "dist"
    # 只允许默认 dist 比对历史样本。新版缺少其中一项时不能混配或回退。
    legacy = not rehearsal and not any((folder / name).exists() for name in
        ("MemoBridge-portable.zip", "MemoBridge-Setup.exe", "BUILD.json"))
    brand = "MemHub" if legacy else "MemoBridge"
    prefix = "" if legacy else builder.PREFIX
    portable = folder / (brand + "-portable.zip")
    installer = folder / (brand + "-Setup.exe")
    setup = installer.read_bytes()
    payload = portable.read_bytes()
    if setup.count(payload) != 1 or resource_hash(installer) != digest(payload):
        raise ValueError("安装器与便携版不一致")
    sdk = ROOT / ".build/webview2/sdk.nupkg"
    if digest(sdk.read_bytes()) != builder.SDK_SHA:
        raise ValueError("WebView2 SDK 摘要不符")
    expected = {}

    def add(name, data, group):
        if prefix + name in expected:
            raise ValueError("运行时清单重复")
        expected[prefix + name] = (group, digest(data))
        if not legacy and name.startswith(("memhub/", "runtime/")) and name.endswith(".py"):
            cache, compiled = builder.bytecode(name, data)
            expected[prefix + cache] = ("bytecode", digest(compiled))

    files = FILES if legacy else FILES - PET_FILES
    links, cross_links = set(), set()
    for name in files:
        source = (ROOT / name).read_bytes()
        if name.endswith(".md"):
            check_links(name, source.decode("utf-8-sig"), files, links, cross_links)
        add(name, source, "core")
    with zipfile.ZipFile(sdk) as source:
        for name, member in builder.BINARIES.items():
            add(name, source.read(member), "WebView2")
    for name, data in builder.runtime_files():
        add("runtime/" + name, data, "runtime")
    executables = ["MemHub.exe"] if legacy else [*builder.ENTRIES, prefix + builder.WINDOW]
    expected.update({name: ("compiled", None) for name in executables})
    with zipfile.ZipFile(portable) as archive:
        names = archive.namelist()
        if len({n.casefold() for n in names}) != len(names):
            raise ValueError("归档条目重名")
        raw = archive.read("MANIFEST.json")
        manifest = json.loads(raw, object_pairs_hook=unique)
        hashes = manifest["files"]
        if not legacy:
            inner = {name.removeprefix(prefix): value for name, value in hashes.items()
                     if name.startswith(prefix) and name != prefix + "MANIFEST.json"}
            expected[prefix + "MANIFEST.json"] = ("metadata", digest(_manifest(
                dict(version=VERSION, files=inner), component="core")))
            expected["active.json"] = ("metadata", digest(json.dumps(dict(active=VERSION, previous=None)).encode()))
            if raw != _manifest(dict(version=VERSION, files=hashes), component="core"):
                raise ValueError("桌面包清单、渠道或数据兼容范围异常")
        if set(names) != set(hashes) | {"MANIFEST.json"} or "MANIFEST.json" in hashes:
            raise ValueError("实物与内嵌清单不符")
        rows = []
        for name in sorted(set(expected) | set(hashes)):
            path = PurePosixPath(name)
            if (path.is_absolute() or path.as_posix() != name or ".." in path.parts or ":" in name
                    or chr(92) in name or name not in expected):
                raise ValueError("实物存在未列入当前选包范围的条目")
            group, reference = expected[name]
            actual = hashes.get(name)
            if name in hashes and digest(archive.read(name)) != actual:
                raise ValueError("载荷摘要不符")
            status = ("missing" if name not in hashes else "compiled_unverified" if reference is None
                      else "equal" if reference == actual else "changed")
            rows.append(dict(path=name, group=group, status=status, sha256=actual, reference=reference))
    packages = {}
    for package in builder.PACKAGES:
        dist = builder.metadata.distribution(package)
        licenses = [prefix + "runtime/Lib/site-packages/" + str(f) for f in dist.files
                    if ".dist-info/" in str(f) and any(t in str(f).lower() for t in ("license", "notice", "copying"))]
        packages[package] = dict(version=dist.version, notices=len(licenses),
                                 present=bool(licenses) and all(n in hashes for n in licenses))
    report = dict(product=brand, public_ready=False, version=manifest["version"], channel=manifest.get("channel", "unmarked"),
                  target=[VERSION, CHANNEL], portable=digest(payload), setup=digest(setup), manifest=digest(raw),
                  payloads=len(hashes), counts=Counter(r["group"] + "/" + r["status"] for r in rows),
                  changed=[r["path"] for r in rows if r["status"] in ("changed", "missing")],
                  packages=len(packages), notices=sum(p["notices"] for p in packages.values()),
                  review=[n for n, p in packages.items() if not p["present"]])
    proof = folder / "BUILD.json"
    if not legacy:
        external = folder / "MANIFEST.json"
        if (external.is_symlink() or not external.is_file() or external.stat().st_nlink != 1
                or external.read_bytes() != raw):
            raise ValueError("旁置清单缺失或与便携包不一致")
        record = json.loads(proof.read_bytes(), object_pairs_hook=unique)
        expected_record = dict(builder.provenance(), outputs={"MANIFEST.json": digest(raw),
                               **{name: hashes.get(name) for name in executables},
                               installer.name: digest(setup), portable.name: digest(payload)})
        report.update(broken_link_files=sorted(links), cross_component_link_files=sorted(cross_links))
        if links or cross_links:
            raise ValueError("核心文档链接失效或指向桌宠组件")
        sums = {name: expected_record["outputs"][name] for name in
                (installer.name, portable.name, external.name)}
        sums[proof.name] = digest(proof.read_bytes())
        if {p.name for p in folder.iterdir()} != {*sums, "SHA256SUMS.txt"}:
            raise ValueError("核心发行目录必须恰有五项产物")
        if builder.read_file(folder, "SHA256SUMS.txt") != "".join(
                f"{value}  {name}\n" for name, value in sums.items()).encode("ascii"):
            raise ValueError("外部校验和与构建产物不符")
        if (json.dumps(record, sort_keys=True) != json.dumps(expected_record, sort_keys=True)
                or report["changed"] or report["review"]
                or report["version"] != VERSION or report["channel"] != CHANNEL):
            raise ValueError("构建记录、来源或实物有差异")
        report["provenance"] = "matched"
        for row in rows:
            if row["group"] == "compiled":
                row.update(status="record_matched", reference=record["outputs"][row["path"]])
        report["counts"] = Counter(r["group"] + "/" + r["status"] for r in rows)
    if details:
        report.update(files=rows, dependencies=packages)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--details", action="store_true", help="逐项列出实物和本地来源摘要")
    parser.add_argument("--folder", type=builder.rehearsal_folder)
    args = parser.parse_args()
    print(json.dumps(inspect(args.details, args.folder), ensure_ascii=False, indent=2))
