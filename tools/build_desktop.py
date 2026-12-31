"""在现有 Windows x64 环境构建独立桌面发行预演，不安装依赖或写入桌面。"""
import argparse
import base64
from hashlib import sha256
from importlib import metadata, util
import json
import marshal
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

if __package__:
    from .release_check import ROOT, VERSION, CHANNEL, COMPATIBILITY, CANARY, build, _manifest
else:
    from release_check import ROOT, VERSION, CHANNEL, COMPATIBILITY, CANARY, build, _manifest

SDK = "1.0.4402.50"
SDK_SHA = "ce932a5fc2e49a050839434eec3d31f8ff0b7cb8e2ffcc79cb541b256f4b1f2b"


def _dependency_root():
    # 仅同一仓库的独立工作树共用主树解释器和已核验 SDK。输出仍限本工作树。
    marker = ROOT / ".git"
    if ROOT.parent.name == ".worktrees" and marker.is_file() and not os.path.lexists(ROOT / ".venv"):
        main = ROOT.parent.parent
        admin = Path(marker.read_text("utf-8").strip().removeprefix("gitdir: "))
        if (admin.parent == main / ".git/worktrees"
                and Path((admin / "gitdir").read_text("utf-8").strip()) == marker):
            return main
    return ROOT


DEPENDENCIES = _dependency_root()
SDK_PATH = DEPENDENCIES / ".build/webview2/sdk.nupkg"
CSC = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
SOURCE = ROOT / "desktop"
ENTRIES = {"MemoBridge.exe": "Shim.cs", "MemoBridgeMcp.exe": "McpShim.cs",
           "MemoBridgeUpdater.exe": "Updater.cs"}
WINDOW = "MemoBridgeWindow.exe"
INTERNAL = (*ENTRIES, WINDOW)
PREFIX = "versions/" + VERSION + "/"
PACKAGES = """annotated-types anyio attrs cffi click cryptography h11 httpcore2 httpx2 idna
    jsonschema jsonschema-specifications mcp mcp-types opentelemetry-api pycparser pydantic pydantic_core
    PyJWT python-multipart pywin32 referencing rpds-py sse-starlette starlette truststore typing_extensions
    typing-inspection uvicorn""".split()
CORE = "Microsoft.Web.WebView2.Core.dll"
FORMS = "Microsoft.Web.WebView2.WinForms.dll"
BINARIES = {
    CORE: "lib/net462/" + CORE, FORMS: "lib/net462/" + FORMS,
    "WebView2Loader.dll": "runtimes/win-x64/native/WebView2Loader.dll",
    "licenses/WebView2/LICENSE.txt": "LICENSE.txt", "licenses/WebView2/NOTICE.txt": "NOTICE.txt"
}


def read_file(base, relative):
    path = base / relative
    if (not path.resolve(strict=True).is_relative_to(base.resolve()) or path.stat().st_nlink != 1
            or path.is_symlink() or path.is_junction()):
        raise ValueError(f"运行时文件重定向 {relative}")
    return path.read_bytes()


# 沿用已核验的 2662 项，仅从 python312._pth 去掉旧版 providers 行。
# 依赖或解释器变动后先复核差异，不在构建时自动接受新基线。
RUNTIME_SHA = "0e91225433b931a5a4f79874f72a59b31db2c0c91b1b3875543162cfe39e51e6"


def verify_runtime(hashes):
    selected = {name: value for name, value in hashes.items() if name.startswith("runtime/")}
    if sha256(json.dumps(selected, sort_keys=True).encode()).hexdigest() != RUNTIME_SHA:
        raise ValueError("运行时文件或摘要与已核对清单不一致")


def runtime_files():
    files = list(_runtime_candidates())
    hashes = {"runtime/" + name: sha256(data).hexdigest() for name, data in files}
    if len(hashes) != len(files):
        raise ValueError("运行时文件重复")
    verify_runtime(hashes)
    yield from files


def _runtime_candidates():
    # 只选解释器、标准库和固定 SDK 依赖的已校验发行文件。排除实际虚拟环境和启动脚本。
    base = Path(sys.base_prefix)
    for name in ("python.exe", "pythonw.exe", "python3.dll", "python312.dll", "vcruntime140.dll",
                 "vcruntime140_1.dll", "LICENSE.txt"):
        yield name, read_file(base, name)
    # 仅挂核心。独立桌宠和脚本子进程在各自入口验证活动槽后加载。
    yield "python312._pth", (b".\nDLLs\nLib\nLib/site-packages\nLib/site-packages/win32\n"
                             b"Lib/site-packages/win32/lib\n..\n")
    for path in sorted((base / "DLLs").iterdir()):
        if path.suffix in (".pyd", ".dll") and not path.name.startswith(("_test", "_ctypes_test")):
            yield "DLLs/" + path.name, read_file(base, path.relative_to(base))
    for item in sorted((base / "Lib").iterdir()):
        if item.stem not in sys.stdlib_module_names or item.stem in {"ensurepip", "idlelib", "venv", "turtledemo"}:
            continue
        for path in sorted(item.rglob("*.py")) if item.is_dir() else [item]:
            if path.suffix == ".py" and not {"test", "tests"} & set(path.parts):
                name = path.relative_to(base).as_posix()
                yield name, read_file(base, name)
    for part in ("tcl8", "tcl8.6", "tk8.6"):
        for path in sorted((base / "tcl" / part).rglob("*")):
            if path.is_file() and "demos" not in path.parts:
                name = path.relative_to(base).as_posix()
                yield name, read_file(base, name)
    site = Path(sys.prefix) / "Lib/site-packages"
    for package in PACKAGES:
        dist = metadata.distribution(package)
        if Path(dist.locate_file("")).resolve() != site.resolve() or not dist.files:
            raise ValueError(f"不能核对项目依赖 {package}")
        for member in dist.files:
            if ".." in member.parts or member.is_absolute() or not member.hash:
                continue
            if member.parts[0].endswith(".dist-info"):
                if member.name not in ("METADATA", "WHEEL", "entry_points.txt") and "licenses" not in member.parts:
                    continue
            elif (set(member.parts) & {"test", "tests", "demos", "demo", "isapi", "pythonwin", "adodbapi"}
                  or member.suffix not in {".py", ".dll", ".pyd", ".json", ".pem", ".typed", ".txt"}):
                continue
            data = read_file(site, member)
            if (member.hash.mode != "sha256" or
                    base64.urlsafe_b64encode(sha256(data).digest()).decode().rstrip("=") != member.hash.value):
                raise ValueError(f"项目依赖已修改 {member}")
            if member.parts[0] == "pywin32_system32":
                yield member.name, data
            else:
                yield "Lib/site-packages/" + member.as_posix(), data


def compile_exe(folder, target, source, *args):
    # 所有入口的文件属性与内嵌清单共用同一版本来源。
    version = VERSION.removeprefix("v")
    if len(version.split(".")) != 3 or not all(part.isdecimal() and int(part) < 65535
                                                for part in version.split(".")) or CHANNEL not in ("stable", "preview"):
        raise ValueError("无效的桌面版本或渠道")
    attributes = folder / "ProductVersion.cs"
    attributes.write_text(
        'using System.Reflection;\n'
        '[assembly: AssemblyProduct("忆桥 MemoBridge")]\n'
        f'[assembly: AssemblyVersion("{version}.0")]\n'
        f'[assembly: AssemblyFileVersion("{version}.0")]\n'
        f'[assembly: AssemblyInformationalVersion("{version}{"" if CHANNEL == "stable" else "-preview"}")]\n',
        encoding="utf-8-sig")
    kind = "exe" if source == "McpShim.cs" else "winexe"
    cmd = [str(CSC), "/nologo", "/target:" + kind, "/platform:x64", "/optimize+", "/codepage:65001",
           "/win32manifest:" + str(SOURCE / "app.manifest"),
           "/win32icon:" + str(ROOT / "memhub/web_assets/icon.ico"), "/out:" + target,
           "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll", "/r:Microsoft.CSharp.dll", "/r:System.Web.Extensions.dll",
           *args, str(attributes), str(SOURCE / "DpiForm.cs"), str(SOURCE / "Shortcuts.cs"),
           str(SOURCE / "Layout.cs"), str(SOURCE / source)]
    subprocess.run(cmd, cwd=folder, env=dict(os.environ, TMP=str(folder), TEMP=str(folder)), check=True)


def bytecode(name, data):
    # 固定 CPython 3.12 的 PEP 552 unchecked-hash 格式。仅编译已核对的源字节，
    # 不读取本机缓存，不向构建源目录写文件，代码对象只携带包内相对路径。
    if sys.pycache_prefix is not None:
        raise ValueError("桌面构建不接受外部字节码缓存目录")
    path = Path(util.cache_from_source(name, optimization="")).as_posix()
    code = compile(data, name, "exec", dont_inherit=True, optimize=0)
    header = util.MAGIC_NUMBER + (1).to_bytes(4, "little") + util.source_hash(data)
    return path, header + marshal.dumps(code)


def extract_sdk(folder, sdk):
    with zipfile.ZipFile(sdk) as package:
        for name, member in BINARIES.items():
            out = folder / name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(package.read(member))


def compile_binaries(folder):
    compile_exe(folder, WINDOW, "Window.cs", "/r:" + CORE, "/r:" + FORMS)
    for target, source in ENTRIES.items():
        compile_exe(folder, target, source)


def make_zip(folder, sdk, prebuilt=None):
    core = folder / "source.zip"
    build(core, component="core")
    extract_sdk(folder, sdk)
    if prebuilt is None:
        compile_binaries(folder)
    else:
        for name in INTERNAL:
            if not (prebuilt / name).is_file():
                raise ValueError(f"缺少预编译入口 {name}")
            data = read_file(prebuilt, name)
            if not data.startswith(b"MZ"):
                raise ValueError(f"预编译入口格式错误 {name}")
            (folder / name).write_bytes(data)
    target = folder / "MemHub.zip"
    hashes = {}
    with zipfile.ZipFile(target, "x") as archive:
        def add(name, data):
            if name in hashes or CANARY in data:
                raise ValueError("重复文件或本机测试标记 " + name)
            hashes[name] = sha256(data).hexdigest()
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)

        def add_version(name, data):
            add(PREFIX + name, data)
            if name.startswith(("memhub/", "runtime/")) and name.endswith(".py"):
                cache, compiled = bytecode(name, data)
                add(PREFIX + cache, compiled)

        with zipfile.ZipFile(core) as source:
            for name in source.namelist():
                if name != "MANIFEST.json":
                    add_version(name, source.read(name))
        for name in [*BINARIES, WINDOW]:
            add_version(name, (folder / name).read_bytes())
        for name, data in runtime_files():
            add_version("runtime/" + name, data)
        version_files = {name.removeprefix(PREFIX): value for name, value in hashes.items()}
        add(PREFIX + "MANIFEST.json", _manifest(dict(version=VERSION, files=version_files), component="core"))
        for name in ENTRIES:
            add(name, (folder / name).read_bytes())
        add("active.json", json.dumps(dict(active=VERSION, previous=None)).encode())
        archive.writestr(zipfile.ZipInfo("MANIFEST.json"), _manifest(dict(version=VERSION, files=hashes),
                                                                    component="core"))
    with zipfile.ZipFile(target) as check:
        if (len({name.casefold() for name in check.namelist()}) != len(hashes) + 1 or
                any(sha256(check.read(name)).hexdigest() != digest for name, digest in hashes.items())):
            raise ValueError("桌面包复核失败")
    return target


def rehearsal_folder(value):
    path = Path(value).absolute()
    if (path.parent != ROOT or not path.name.startswith(".test-") or path.name.endswith((".", " "))
            or ":" in path.name or path.resolve() != path or path.is_junction() or path.is_symlink()):
        raise ValueError("演练输出只接受项目根下独立 .test-* 目录")
    return path


def provenance():
    files = ["desktop/Setup.cs", "desktop/Shortcuts.cs", "desktop/Window.cs", "desktop/DpiForm.cs", "desktop/Layout.cs",
             *("desktop/" + source for source in ENTRIES.values()),
             "desktop/app.manifest",
             "tools/build_desktop.py", "tools/release_check.py", "memhub/web_assets/icon.ico",
             "memhub/version.py", "memhub/config.py", "memhub/pet_component.py"]
    return dict(version=VERSION, channel=CHANNEL, python=sys.version.split()[0], architecture="x64",
                compiler=CSC.name, compiler_sha256=sha256(CSC.read_bytes()).hexdigest(),
                sdk=SDK, sdk_sha256=SDK_SHA, runtime_sha256=RUNTIME_SHA, **COMPATIBILITY,
                sources={name: sha256((ROOT / name).read_bytes()).hexdigest() for name in files})


def check_core_output(folder):
    if os.path.lexists(folder / "MemoBridge-pet.zip"):
        raise ValueError("发现旧版 MemoBridge-pet.zip，禁止混用发行目录，请换用干净的输出目录。")


def write_checksums(folder):
    check_core_output(folder)
    # 第二次签名只允许安装器摘要变化。便携包与清单必须仍属于原构建。
    record = json.loads(read_file(folder, "BUILD.json"))
    setup = "MemoBridge-Setup.exe"
    names = [setup, "MemoBridge-portable.zip", "MANIFEST.json"]
    hashes = {name: sha256(read_file(folder, name)).hexdigest() for name in names}
    for name, digest in hashes.items():
        if name != setup and record["outputs"].get(name) != digest:
            raise ValueError(f"构建产物已变化 {name}")
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        if record["outputs"][setup] != hashes[setup]:
            record["outputs"][setup] = hashes[setup]
            proof = Path(temp) / "BUILD.json"
            proof.write_text(json.dumps(record, sort_keys=True, indent=2), encoding="utf-8")
            proof.replace(folder / proof.name)
        hashes["BUILD.json"] = sha256(read_file(folder, "BUILD.json")).hexdigest()
        sums = Path(temp) / "SHA256SUMS.txt"
        sums.write_bytes("".join(f"{digest}  {name}\n" for name, digest in hashes.items()).encode("ascii"))
        sums.replace(folder / sums.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=rehearsal_folder, help="仅用于新建 .test-* 隔离输出，不写 dist")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--compile-binaries-only", action="store_true", help="只生成四个入口和待签 ZIP")
    modes.add_argument("--prebuilt-binaries-dir", type=rehearsal_folder, help="从 .test-* 读取已编译入口")
    modes.add_argument("--write-checksums", type=rehearsal_folder, help="刷新 .test-* 安装器摘要和 SHA256SUMS.txt")
    args = parser.parse_args()
    if args.write_checksums:
        if args.output_dir:
            parser.error("--write-checksums 不能与 --output-dir 同用")
        return write_checksums(args.write_checksums)
    if (args.compile_binaries_only or args.prebuilt_binaries_dir) and not args.output_dir:
        parser.error("分段构建须指定 --output-dir")
    if (sys.version_info[:3] != (3, 12, 3) or sys.maxsize < 2**32 or
            not Path(sys.executable).samefile(DEPENDENCIES / ".venv/Scripts/python.exe") or metadata.version("mcp") != "2.3.0"):
        raise SystemExit("请使用已核验的项目环境")
    sdk = SDK_PATH
    if not sdk.is_file() or sha256(sdk.read_bytes()).hexdigest() != SDK_SHA:
        raise SystemExit(f"缺少已核验的 Microsoft.Web.WebView2 {SDK}，请参阅 desktop/README.md")
    output = args.output_dir or ROOT / "dist"
    if output.resolve() != output or output.is_junction():
        raise ValueError("不允许重定向发行目录")
    check_core_output(output)
    if args.output_dir and output.exists():
        raise ValueError("隔离输出目录已存在，保留原件")
    record = provenance()
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".test-desktop-") as temp:
        folder = Path(temp)
        if args.compile_binaries_only:
            extract_sdk(folder, sdk)
            compile_binaries(folder)
            if record != provenance():
                raise ValueError("编译期间输入已变化")
            output.mkdir()
            with zipfile.ZipFile(output / "MemoBridge-binaries.zip", "x") as archive:
                for name in INTERNAL:
                    (folder / name).replace(output / name)
                    archive.write(output / name, name)
            return
        portable = make_zip(folder, sdk, args.prebuilt_binaries_dir)
        compile_exe(folder, "MemoBridge-Setup.exe", "Setup.cs", "/r:System.IO.Compression.dll",
                    "/r:System.IO.Compression.FileSystem.dll", "/resource:MemHub.zip,MemHub.zip")
        if record != provenance():
            raise ValueError("编译期间输入已变化")
        record["outputs"] = {name: sha256((folder / name.removeprefix(PREFIX)).read_bytes()).hexdigest()
                             for name in (*ENTRIES, PREFIX + WINDOW)}
        with zipfile.ZipFile(portable) as archive:
            manifest = archive.read("MANIFEST.json")
        check_core_output(output)
        output.mkdir(exist_ok=args.output_dir is None)
        (folder / "MANIFEST.json").write_bytes(manifest)
        (folder / "MANIFEST.json").replace(output / "MANIFEST.json")
        record["outputs"]["MANIFEST.json"] = sha256(manifest).hexdigest()
        products = [portable, folder / "MemoBridge-Setup.exe"]
        for file in products:
            name = "MemoBridge-portable.zip" if file == portable else file.name
            digest = sha256(file.read_bytes()).hexdigest()
            record["outputs"][name] = digest
            file.replace(output / name)
            print(name, digest)
        (output / "BUILD.json").write_text(json.dumps(record, sort_keys=True, indent=2), encoding="utf-8")
        write_checksums(output)


if __name__ == "__main__":
    main()
