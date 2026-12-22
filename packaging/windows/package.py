"""Build and deploy the Windows x64 distribution with its locked Python."""

import base64
from copy import copy
import csv
import hashlib
import importlib.metadata
from io import StringIO
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import tomllib
import zipfile


HERE = Path(__file__).resolve().parent
SOURCE_DATE_EPOCH = "1704067200"
PAYLOAD_DIRECTORIES = (".venv", "python", "licenses", "examples")
# The locked runtime wheels also produce bytecode during deployment.
BYTECODE_ALLOWANCE = 40 * 1024**2


def allocated(size):
    return (size + 4095) // 4096 * 4096


def deployment_space(bundle, runtime):
    with tarfile.open(bundle / runtime, "r|gz") as archive:
        runtime_bytes = sum(allocated(entry.size) if entry.isfile() else 4096 for entry in archive)
    wheels = []
    pip_wheels = (Path(sys.base_prefix) / "Lib" / "ensurepip" / "_bundled").glob("*.whl")
    for path in [*(bundle / "wheelhouse").glob("*.whl"), *pip_wheels]:
        with zipfile.ZipFile(path) as archive:
            wheels.append(sum(allocated(entry.file_size) for entry in archive.infolist()))
    assets = sum(allocated(path.stat().st_size)
                 for directory in ("examples", "licenses") for path in files_below(bundle / directory))
    # Reserve room for directories, generated entry points and the deployment inventory.
    overhead = 16 * 1024**2
    return {
        "installed_bytes": runtime_bytes + sum(wheels) + assets + overhead + BYTECODE_ALLOWANCE,
        "temporary_bytes": runtime_bytes + max(wheels) + overhead,
    }


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256")


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def environment():
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("PIP_", "PYTHON", "QT_", "PYQTGRAPH_"))
    }
    windows = Path(env["SYSTEMROOT"])
    env["PATH"] = os.pathsep.join(map(str, (windows / "System32", windows)))
    env["PIP_CONFIG_FILE"] = os.devnull
    env["SOURCE_DATE_EPOCH"] = SOURCE_DATE_EPOCH
    return env


def run(python, *args, cwd=None):
    subprocess.run([python, "-X", "utf8", "-I", "-B", *args], env=environment(), cwd=cwd, check=True)


def pip(python, *args):
    run(python, "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-cache-dir", *args)


def files_below(directory):
    return sorted(path for path in directory.rglob("*") if path.is_file())


def long_path(path):
    """Use Win32 extended paths without changing the machine's long-path policy."""
    name = str(path)
    if name.startswith("\\\\?\\"):
        return path
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)


def copy_source(source, destination):
    source, destination = Path(source), Path(destination)
    if source.suffix in (".py", ".toml", ".ps1"):
        destination.write_bytes(source.read_bytes().replace(b"\r\n", b"\n"))
    else:
        shutil.copyfile(source, destination)


def collect_wheel_licenses(wheel, destination):
    with zipfile.ZipFile(wheel) as archive:
        entries = [
            item for item in archive.infolist() if not item.is_dir() and (
                ".dist-info/licenses/" in item.filename.lower()
                or any(word in Path(item.filename).name.lower() for word in ("license", "copying", "notice"))
            ) and not item.filename.endswith(".py")
        ]
        if not entries:
            raise ValueError(f"No license files in {wheel.name}")
        for item in entries:
            # Keep the upstream paths, including the identity of bundled third-party code.
            archive.extract(item, destination)


def slim_pyside_wheel(wheel, wheelhouse, members):
    """Repackage only the files needed by Equaxis, preserving upstream file contents."""
    project, version, tags = wheel.name.split("-", 2)
    target = wheelhouse / f"{project}-{version}-1equaxis-{tags}"
    prefix = f"{project}-{version}.dist-info/"
    required = {f"PySide6/{name}" for name in members}
    record = prefix + "RECORD"
    rows = []
    with zipfile.ZipFile(wheel) as original, zipfile.ZipFile(target, "w") as derived:
        missing = required.difference(original.namelist())
        if missing:
            raise ValueError(f"Missing PySide6 files: {sorted(missing)}")
        for item in original.infolist():
            name = item.filename
            metadata = name.startswith(prefix) and name not in {record, prefix + "entry_points.txt"}
            if item.is_dir() or not (name in required or metadata):
                continue
            contents = original.read(item)
            if name == prefix + "WHEEL":
                contents = contents.rstrip() + b"\nBuild: 1equaxis\n"
            derived.writestr(copy(item), contents)
            digest_b64 = base64.urlsafe_b64encode(hashlib.sha256(contents).digest()).rstrip(b"=").decode("ascii")
            rows.append((name, f"sha256={digest_b64}", len(contents)))
        csv_text = StringIO(newline="")
        csv.writer(csv_text, lineterminator="\n").writerows([*rows, (record, "", "")])
        derived.writestr(copy(original.getinfo(record)), csv_text.getvalue().encode("utf-8"))
    return target


def build(cache, work, output):
    lock = json.loads((HERE / "components.json").read_text(encoding="utf-8"))
    if platform.python_version() != lock["runtime"]["version"]:
        raise ValueError("Unexpected Python build version")
    repo = HERE.parents[1]
    source = work / "source"
    source.mkdir()
    copy_source(repo / "pyproject.toml", source / "pyproject.toml")
    copy_source(repo / "LICENSE", source / "LICENSE")
    copy_source(repo / "LICENSE-EXCEPTION.txt", source / "LICENSE-EXCEPTION.txt")
    shutil.copytree(repo / "src", source / "src", copy_function=copy_source,
                    ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    copy_source(repo / "CHANGELOG.md", source / "src" / "equaxis" / "resources" / "CHANGELOG.md")
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    update_helper = source / "src/equaxis/resources/EquaxisUpdate.exe"
    subprocess.run([compiler, "/nologo", "/target:winexe", "/platform:x64", "/optimize+", "/codepage:65001",
                    f"/out:{update_helper}", "/reference:System.Windows.Forms.dll", HERE / "EquaxisUpdate.cs"],
                   check=True)

    version = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    bundle = work / "bundle"
    wheelhouse = bundle / "wheelhouse"
    wheelhouse.mkdir(parents=True)
    examples = bundle / "examples"
    examples.mkdir()
    for path in [repo / "examples" / "README.md", *sorted((repo / "examples").glob("*.eqx"))]:
        shutil.copyfile(path, examples / path.name)

    # Build in a temporary venv from the bundled pip and the pinned build-only wheel.
    build_env = work / "build-venv"
    run(sys.executable, "-m", "venv", build_env)
    builder = build_env / "Scripts" / "python.exe"
    pip(builder, "install", "--no-index", "--no-deps", cache / lock["build"]["file"])
    pip(builder, "wheel", "--no-index", "--no-deps", "--no-build-isolation", "--wheel-dir", wheelhouse, source)
    (equaxis,) = wheelhouse.glob("equaxis-*.whl")
    pins = [
        f"equaxis[gui]=={version} --hash=sha256:{digest(equaxis).hexdigest()}",
    ]
    licenses = bundle / "licenses"
    for wheel in lock["wheels"]:
        original = cache / wheel["file"]
        collect_wheel_licenses(original, licenses / wheel["name"])
        if wheel["name"] == "PySide6-Essentials":
            packaged = slim_pyside_wheel(original, wheelhouse, lock["pyside_windows_files"])
            checksum = digest(packaged).hexdigest()
        else:
            shutil.copyfile(original, wheelhouse / original.name)
            checksum = wheel["sha256"]
        pins.append(f"{wheel['name']}=={wheel['version']} --hash=sha256:{checksum}")
    (bundle / "requirements.lock").write_text("\n".join(pins) + "\n", encoding="ascii")

    runtime = lock["runtime"]["file"]
    shutil.copyfile(cache / runtime, bundle / runtime)
    python_root = Path(sys.base_prefix)
    shutil.copyfile(repo / "LICENSE", licenses / "Equaxis-GPL-3.0.txt")
    shutil.copyfile(repo / "LICENSE-EXCEPTION.txt", licenses / "LICENSE-EXCEPTION.txt")
    shutil.copyfile(repo / "THIRD_PARTY_NOTICES.md", licenses / "THIRD_PARTY_NOTICES.md")
    shutil.copyfile(HERE / "Inno-Setup-LICENSE.txt", licenses / "Inno-Setup-LICENSE.txt")
    shutil.copyfile(HERE / "LibJPEG-turbo-NOTICES.txt", licenses / "LibJPEG-turbo-NOTICES.txt")
    shutil.copyfile(python_root / "LICENSE.txt", licenses / "CPython.txt")
    for wheel in sorted((python_root / "Lib" / "ensurepip" / "_bundled").glob("*.whl")):
        collect_wheel_licenses(wheel, licenses / "ensurepip" / wheel.name)
    for notice in lock["notices"]:
        shutil.copyfile(cache / notice["file"], licenses / notice["file"])
    (licenses / "Qt-sources.txt").write_text("\n".join(lock["qt_sources"]) + "\n", encoding="ascii")
    for file in ("Deploy.ps1", "Space.ps1", "package.py", "deployment.py"):
        copy_source(HERE / file, bundle / file)
    write_json(bundle / "manifest.json", {
        "version": version,
        "runtime": runtime,
        "runtime_version": lock["runtime"]["version"],
        "space": deployment_space(bundle, runtime),
        "distributions": {wheel["name"]: wheel["version"] for wheel in lock["wheels"]} | {
            "equaxis": version,
            "pip": lock["runtime"]["pip_version"],
        },
        "files": {p.relative_to(bundle).as_posix(): digest(p).hexdigest() for p in files_below(bundle)},
    })

    artifact = output / f"Equaxis-{version}-windows-x64.zip"
    pending = work / artifact.name
    with zipfile.ZipFile(pending, "w") as archive:
        for path in files_below(bundle):
            entry = zipfile.ZipInfo(path.relative_to(bundle).as_posix(), (2024, 1, 1, 0, 0, 0))
            entry.external_attr = 0o100644 << 16
            with path.open("rb") as source_file, archive.open(entry, "w") as target_file:
                shutil.copyfileobj(source_file, target_file)
    shutil.move(pending, artifact)
    checksum = digest(artifact).hexdigest()
    artifact.with_suffix(".zip.sha256").write_text(f"{checksum}  {artifact.name}\n", encoding="ascii")
    print(f"{artifact} ({artifact.stat().st_size:,} bytes)\nSHA-256 {checksum}")


def verify_installation(venv, expected):
    venv = long_path(venv)
    site = venv / "Lib" / "site-packages"
    installed = {dist.metadata["Name"].lower().replace("_", "-"): dist
                 for dist in importlib.metadata.distributions(path=[str(site)])}
    expected = {name.lower().replace("_", "-"): version for name, version in expected.items()}
    if installed.keys() != expected.keys():
        raise ValueError(f"Unexpected installed distributions: {sorted(installed)}")
    for name, version in expected.items():
        dist = installed[name]
        if dist.version != version:
            raise ValueError(f"{name}: expected {version}, found {dist.version}")
        for filename, recorded, size in csv.reader(dist.read_text("RECORD").splitlines()):
            if not recorded:
                continue
            path = Path(dist.locate_file(filename)).resolve()
            if not path.is_relative_to(venv) or not path.is_file():
                raise ValueError(f"Missing or external installed file: {path}")
            actual = base64.urlsafe_b64encode(digest(path).digest()).rstrip(b"=").decode("ascii")
            if recorded != f"sha256={actual}" or path.stat().st_size != int(size):
                raise ValueError(f"Installed file differs from its wheel: {path}")


def embed_icon(executable, icon):
    import ctypes
    from ctypes import wintypes

    data = icon.read_bytes()
    reserved, image_type, count = struct.unpack_from("<HHH", data)
    if reserved or image_type != 1 or not count or len(data) < 6 + 16 * count:
        raise ValueError(f"Invalid application icon: {icon}")

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    begin = kernel.BeginUpdateResourceW
    begin.argtypes = (wintypes.LPCWSTR, wintypes.BOOL)
    begin.restype = wintypes.HANDLE
    update = kernel.UpdateResourceW
    update.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, wintypes.WORD,
                       ctypes.c_void_p, wintypes.DWORD)
    update.restype = wintypes.BOOL
    end = kernel.EndUpdateResourceW
    end.argtypes = (wintypes.HANDLE, wintypes.BOOL)
    end.restype = wintypes.BOOL

    handle = begin(str(executable), False)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    group = bytearray(data[:6])
    try:
        for index in range(count):
            entry = 6 + 16 * index
            size, offset = struct.unpack_from("<II", data, entry + 8)
            if not size or offset < 6 + 16 * count or offset + size > len(data):
                raise ValueError(f"Invalid image in application icon: {icon}")
            resource_id = index + 1
            image = data[offset:offset + size]
            if not update(handle, 3, resource_id, 0, ctypes.c_char_p(image), len(image)):
                raise ctypes.WinError(ctypes.get_last_error())
            group.extend(data[entry:entry + 12] + struct.pack("<H", resource_id))
        # The locked distlib w64.exe uses group 101 in the neutral language.
        if not update(handle, 14, 101, 0, ctypes.c_char_p(bytes(group)), len(group)):
            raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        end(handle, True)
        raise
    if not end(handle, False):
        raise ctypes.WinError(ctypes.get_last_error())


def make_launcher():
    from pip._vendor.distlib.scripts import ScriptMaker

    # Use the Windows GUI stub supplied by the pinned runtime's pip. Its shebang
    # points to pythonw.exe in the final venv with isolated mode enabled.
    venv = Path(sys.prefix)
    icon = venv / "Lib" / "site-packages" / "equaxis" / "resources" / "Equaxis.ico"

    class EquaxisScriptMaker(ScriptMaker):
        def _get_launcher(self, kind):
            # Update the PE stub before distlib attaches its executable ZIP.
            stub = venv / "Equaxis-stub.exe"
            stub.write_bytes(super()._get_launcher(kind))
            try:
                embed_icon(stub, icon)
                return stub.read_bytes()
            finally:
                stub.unlink()

    maker = EquaxisScriptMaker(None, str(venv))
    maker.variants = {""}
    maker.make("Equaxis = equaxis.application.windows_launcher:main",
               options={"gui": True, "interpreter_args": ["-I", "-B"]})


def record_installed_files(target, launcher):
    # Inno Setup owns its uninstaller, shortcuts and registry entries. Only
    # these additional paths, created by deployment, belong to the app payload.
    target, launcher = long_path(target), long_path(launcher)
    with (target / "installed-files.txt").open("x", encoding="utf-8-sig", newline="\n") as record:
        record.write("F|Equaxis.exe\n")
        roots = [target / name for name in PAYLOAD_DIRECTORIES]
        for root in roots:
            for path in files_below(root):
                if path == launcher:
                    continue
                relative = path.relative_to(target)
                if root.name == "examples":
                    record.write(f"E|{digest(path).hexdigest()}|{relative}\n")
                else:
                    record.write(f"F|{relative}\n")
        directories = [*roots, *(p for root in roots for p in root.rglob("*") if p.is_dir())]
        for path in sorted(directories, key=lambda p: len(p.parts), reverse=True):
            record.write(f"D|{path.relative_to(target)}\n")


def compile_installed_modules(python, site):
    # Both the launcher and the calculation worker can read .pyc under -B.
    # Timestamp validation avoids reading the source again to hash it on import.
    run(python, "-m", "compileall", "-q", "--invalidation-mode", "timestamp",
        "-x", r"[/\\](pip|tests)[/\\]", long_path(site))


def deploy(target):
    manifest = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))
    if platform.python_version() != manifest["runtime_version"]:
        raise ValueError("Unexpected Python runtime version")
    venv = target / ".venv"
    print("EQAXIS_PROGRESS venv", flush=True)
    run(sys.executable, "-m", "venv", "--without-pip", venv)
    python = venv / "Scripts" / "python.exe"
    # Resolve Python imports through the same extended path used for writes.
    # This applies to the GUI launcher and the calculation worker under -I.
    site = venv / "Lib" / "site-packages"
    extended_site = long_path(site)
    (extended_site / "equaxis_windows_paths.pth").write_text(
        f"import sys; p = {str(site)!a}; "
        f"sys.path.insert(sys.path.index(p) if p in sys.path else len(sys.path), {str(extended_site)!a})\n",
        encoding="ascii",
    )
    # ensurepip installs with the regular prefix, which can exceed MAX_PATH
    # even before the application dependencies are installed.
    (pip_wheel,) = (Path(sys.base_prefix) / "Lib" / "ensurepip" / "_bundled").glob("pip-*.whl")
    run(python, "-c", """
import runpy
import sys

sys.path.insert(0, sys.argv.pop(1))
runpy.run_module("pip", run_name="__main__", alter_sys=True)
""", pip_wheel, "--isolated", "--disable-pip-version-check", "--no-cache-dir",
        "install", "--prefix", long_path(venv), "--no-index", "--no-deps", "--no-compile", pip_wheel)
    # Keep the real venv executable in entry points while giving pip an
    # extended destination for Qt paths that would otherwise exceed MAX_PATH.
    locked_files = HERE / "requirements.lock"
    pins = locked_files.read_text(encoding="ascii").splitlines(keepends=True)
    dependencies = [line for line in pins if not line.startswith("equaxis[gui]==")]
    if len(pins) - len(dependencies) != 1:
        raise ValueError("The package must contain one locked Equaxis wheel")
    options = ("--prefix", long_path(venv), "--no-index", "--find-links", HERE / "wheelhouse",
               "--only-binary=:all:", "--require-hashes", "--no-compile")
    print("EQAXIS_PROGRESS dependencies", flush=True)
    with TemporaryDirectory(prefix="equaxis-pins-") as directory:
        dependency_lock = Path(directory) / "dependencies.lock"
        dependency_lock.write_text("".join(dependencies), encoding="ascii")
        pip(python, "install", *options, "-r", dependency_lock)
    print("EQAXIS_PROGRESS application", flush=True)
    pip(python, "install", *options, "-r", locked_files)
    compile_installed_modules(python, site)
    print("EQAXIS_PROGRESS verify", flush=True)
    pip(python, "check")
    verify_installation(venv, manifest["distributions"])
    run(python, "-c", """
import sys
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QLibraryInfo
from PySide6.QtGui import QImageReader
from PySide6 import QtNetwork, QtPrintSupport, QtSvg, QtWidgets
import equaxis, numpy, pyqtgraph

root = Path(sys.prefix).resolve()
for module in (equaxis, numpy, pyqtgraph, QtNetwork, QtPrintSupport, QtSvg, QtWidgets):
    if not any(parent.samefile(root) for parent in Path(module.__file__).parents):
        raise RuntimeError(f"Module loaded outside the venv: {module.__file__}")
plugins = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath)) / "platforms" / "qwindows.dll"
if not plugins.is_file() or not any(parent.samefile(root) for parent in plugins.parents):
    raise RuntimeError(f"Missing local Windows platform plugin: {plugins}")
app = QCoreApplication([])
if "schannel" not in QtNetwork.QSslSocket.availableBackends() or not QtNetwork.QSslSocket.supportsSsl():
    raise RuntimeError("Missing Windows TLS backend for update checks")
if b"jpeg" not in list(map(bytes, QImageReader.supportedImageFormats())):
    raise RuntimeError("Missing JPEG image decoder")
""")
    shutil.copytree(HERE / "licenses", long_path(target) / "licenses")
    shutil.copytree(HERE / "examples", long_path(target) / "examples")
    run(python, __file__, "launcher")
    launcher = venv / "Equaxis.exe"
    record_installed_files(target, launcher)
    launcher.replace(target / "Equaxis.exe")
    print(f"Equaxis {manifest['version']} installed: {target / 'Equaxis.exe'}")


if __name__ == "__main__":
    operation, *paths = sys.argv[1:]
    arguments = [Path(path).resolve() for path in paths]
    if operation == "build":
        build(*arguments)
    elif operation == "deploy":
        deploy(*arguments)
    elif operation == "launcher":
        make_launcher()
    else:
        raise ValueError(f"Unknown packaging operation: {operation}")
