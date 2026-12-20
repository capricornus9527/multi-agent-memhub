"""只读比对 dist 预演实物和当前选包范围。不会执行包内代码或调用构建。"""
import argparse
from collections import Counter
from hashlib import sha256
import json
import os
import subprocess
from pathlib import PurePosixPath
import zipfile

from build_desktop import BINARIES, PACKAGES, SDK_SHA, metadata, runtime_files, verify_runtime, rehearsal_folder, provenance
from release_check import CHANNEL, FILES, ROOT, VERSION


def digest(data):
    return sha256(data).hexdigest()


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("清单键重复")
    return result


def resource_hash(setup):
    # 只读托管 PE 元数据，不载入或执行安装器程序集。
    script = r"""
$ErrorActionPreference='Stop'
$stream=[IO.File]::OpenRead($env:MEMHUB_AUDIT_SETUP)
try {
 $pe=[System.Reflection.PortableExecutable.PEReader]::new($stream)
 $metadata=[System.Reflection.Metadata.PEReaderExtensions]::GetMetadataReader($pe)
 $resources=$pe.GetSectionData($pe.PEHeaders.CorHeader.ResourcesDirectory.RelativeVirtualAddress)
 $count=0
 foreach ($handle in $metadata.ManifestResources) {
  $resource=$metadata.GetManifestResource($handle)
  if ($metadata.GetString($resource.Name) -ne 'MemHub.zip' -or !$resource.Implementation.IsNil) { throw 'invalid resource' }
  $reader=$resources.GetReader([int]$resource.Offset, $resources.Length-[int]$resource.Offset)
  $bytes=$reader.ReadBytes($reader.ReadInt32())
  [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes))
  $count++
 }
 if ($count -ne 1) { throw 'unexpected resource count' }
} finally { $stream.Dispose() }
"""
    result = subprocess.run(["pwsh.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, timeout=45, env=dict(os.environ, MEMHUB_AUDIT_SETUP=str(setup)))
    if result.returncode:
        raise ValueError("无法核对安装器嵌入资源")
    return result.stdout.decode("ascii").strip().lower()


def inspect(details=False, folder=None):
    rehearsal = folder is not None
    folder = rehearsal_folder(folder) if rehearsal else ROOT / "dist"
    # 只允许默认 dist 比对历史样本。新版缺少其中一项时不能混配或回退。
    legacy = not rehearsal and not any((folder / name).exists() for name in
        ("MemoBridge-portable.zip", "MemoBridge-Setup.exe", "BUILD.json"))
    brand = "MemHub" if legacy else "MemoBridge"
    executable = brand + ".exe"
    portable = folder / (brand + "-portable.zip")
    installer = folder / (brand + "-Setup.exe")
    setup = installer.read_bytes()
    payload = portable.read_bytes()
    if setup.count(payload) != 1 or resource_hash(installer) != digest(payload):
        raise ValueError("安装器与便携版不一致")
    sdk = ROOT / ".build/webview2/sdk.nupkg"
    if digest(sdk.read_bytes()) != SDK_SHA:
        raise ValueError("WebView2 SDK 摘要不符")
    expected = {name: ("core", digest((ROOT / name).read_bytes())) for name in FILES}
    with zipfile.ZipFile(sdk) as source:
        for name, member in BINARIES.items():
            expected[name] = ("WebView2", digest(source.read(member)))
    expected[executable] = ("compiled", None)
    for name, data in runtime_files():
        path = "runtime/" + name
        if path in expected:
            raise ValueError("运行时清单重复")
        expected[path] = ("runtime", digest(data))
    with zipfile.ZipFile(portable) as archive:
        names = archive.namelist()
        if len({n.casefold() for n in names}) != len(names):
            raise ValueError("归档条目重名")
        raw = archive.read("MANIFEST.json")
        manifest = json.loads(raw, object_pairs_hook=unique)
        hashes = manifest["files"]
        verify_runtime(hashes)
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
    for package in PACKAGES:
        dist = metadata.distribution(package)
        licenses = ["runtime/Lib/site-packages/" + str(f) for f in dist.files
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
    if rehearsal or proof.exists():
        external = folder / "MANIFEST.json"
        if (external.is_symlink() or not external.is_file() or external.stat().st_nlink != 1
                or external.read_bytes() != raw):
            raise ValueError("旁置清单缺失或与便携包不一致")
        record = json.loads(proof.read_bytes(), object_pairs_hook=unique)
        expected_record = dict(provenance(), outputs={"MANIFEST.json": digest(raw), executable: hashes[executable],
                               installer.name: digest(setup), portable.name: digest(payload)})
        if (record != expected_record or report["changed"] or report["review"]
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
    parser.add_argument("--folder", type=rehearsal_folder)
    args = parser.parse_args()
    print(json.dumps(inspect(args.details, args.folder), ensure_ascii=False, indent=2))
