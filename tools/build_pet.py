"""独立构建或审计桌宠发行目录，仅使用标准库。"""
import argparse
from hashlib import sha256
import json
from pathlib import Path

if __package__:
    from . import release_check as release
else:
    import release_check as release

from addons.pet import version
from memhub.updates import _pet_release_tag, _version

PET_ARCHIVE = "MemoBridge-pet.zip"
PRODUCTS = (PET_ARCHIVE, "BUILD.json", "SHA256SUMS.txt")


def _metadata(report):
    tag = version.RELEASE_PREFIX + version.VERSION
    bounds = release.contract()
    if (_pet_release_tag(tag) != report["version"] or version.CHANNEL != "stable"
            or type(version.API_VERSION) is not int or version.API_VERSION < 1
            or not _version(version.CORE_MIN) or _version(version.CORE_MIN) > _version(version.CORE_MAX)):
        raise ValueError("桌宠标签、渠道或兼容范围与本次构建不符")
    if report["broken_link_files"] or report["cross_component_link_files"]:
        raise ValueError("桌宠文档链接失效或指向核心")
    record = dict(product="MemoBridge", component="pet", version=version.VERSION, release_tag=tag,
                  channel=version.CHANNEL, pet_component=bounds,
                  outputs={PET_ARCHIVE: report["sha256"], "MANIFEST.json": report["manifest_sha256"]})
    proof = (json.dumps(record, sort_keys=True, indent=2) + "\n").encode()
    sums = f"{report['sha256']}  {PET_ARCHIVE}\n{sha256(proof).hexdigest()}  BUILD.json\n".encode("ascii")
    return {"BUILD.json": proof, "SHA256SUMS.txt": sums}


def build_pet(folder):
    package = release._local(Path(folder) / PET_ARCHIVE)
    package.parent.mkdir()
    report = release.build(package, component="pet")
    for name, data in _metadata(report).items():
        with (package.parent / name).open("xb") as target:
            target.write(data)
    return report


def audit(folder):
    package = release._local(Path(folder) / PET_ARCHIVE)
    if {p.name for p in package.parent.iterdir()} != set(PRODUCTS):
        raise ValueError("桌宠发行目录必须恰有三项产物")
    report, hashes = release._verify(package, "pet")
    for name, digest in hashes.items():
        if sha256(release._local(name, workspace=True).read_bytes()).hexdigest() != digest:
            raise ValueError("桌宠组件与本轮源码不符 " + name)
    for name, data in _metadata(report).items():
        if release._local(package.parent / name).read_bytes() != data:
            raise ValueError(name + " 与桌宠发布版本、兼容契约或实物摘要不符")
    return dict(report, release_tag=version.RELEASE_PREFIX + version.VERSION, provenance="matched")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, help="新建项目内 .test-* 目录")
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--folder", type=Path)
    args = parser.parse_args()
    if args.audit != bool(args.folder) or args.audit == bool(args.output_dir):
        parser.error("构建使用 --output-dir，审计使用 --audit --folder")
    result = audit(args.folder) if args.audit else build_pet(args.output_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2))
