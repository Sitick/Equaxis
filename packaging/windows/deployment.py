"""Replace a Windows payload at its final path, retaining the old files until commit."""

import ctypes
from ctypes import wintypes
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import winreg


HERE = Path(__file__).absolute().parent
INVENTORY = "installed-files.txt"
PROGRAM_DIRECTORIES = (".venv", "python", "licenses", "examples")
PROGRAM_NAMES = ("Equaxis.exe", *PROGRAM_DIRECTORIES, INVENTORY)
BACKUP_NAME = ".equaxis-update"
UNINSTALL_FILE = re.compile(r"unins[0-9]{3}\.(exe|dat|msg)", re.IGNORECASE)


def extended(path):
    name = str(path)
    if name.startswith("\\\\?\\"):
        return path
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)


def ordinary(path):
    name = str(path)
    if name.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + name[8:])
    return Path(name[4:]) if name.startswith("\\\\?\\") else path


def attributes(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def plain_path(path):
    info = attributes(path)
    if info is not None and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Reparse point in installation path: {path}")
    return info


def descendants(directory):
    for path in directory.iterdir():
        info = plain_path(path)
        if info is None:
            raise ValueError(f"File disappeared while checking the installation: {path}")
        is_directory = stat.S_ISDIR(info.st_mode)
        yield path, info, is_directory
        if is_directory:
            yield from descendants(path)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def version_key(version):
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:a([0-9]+))?", version)
    if match is None:
        raise ValueError(f"Unsupported Equaxis version: {version}")
    major, minor, patch, alpha = match.groups()
    return int(major), int(minor), int(patch), alpha is None, int(alpha or 0)


def read_installation(target):
    entries = {}
    for line in (target / INVENTORY).read_text(encoding="utf-8-sig").splitlines():
        fields = line.split("|")
        kind = fields[0]
        if kind == "E" and len(fields) == 3 and re.fullmatch(r"[a-f0-9]{64}", fields[1]):
            _, digest, relative = fields
        elif kind in ("F", "D") and len(fields) == 2:
            _, relative = fields
            digest = None
        else:
            raise ValueError("Invalid Equaxis installation inventory")
        path = Path(relative)
        if (not path.parts or path.anchor or ".." in path.parts or ":" in relative
                or path.parts[0] not in PROGRAM_NAMES or (kind == "E" and path.parts[0] != "examples")
                or path in entries):
            raise ValueError(f"Invalid managed path: {relative}")
        entries[path] = kind, digest
    for path in (Path("Equaxis.exe"), Path(".venv"), Path("python")):
        if path not in entries:
            raise ValueError(f"Installation inventory is missing {path}")
    if not (target / "Equaxis.exe").is_file() or not (target / "python/python.exe").is_file():
        raise ValueError("Equaxis program files are missing")
    (metadata,) = (target / ".venv/Lib/site-packages").glob("equaxis-*.dist-info/METADATA")
    if metadata.relative_to(target) not in entries:
        raise ValueError("Equaxis package is missing from the installation inventory")
    package = BytesParser().parsebytes(metadata.read_bytes(), headersonly=True)
    if package["Name"].lower() != "equaxis":
        raise ValueError("The destination is not an Equaxis installation")
    return package["Version"], entries


def unowned_paths(target, entries):
    preserved = []
    for name in PROGRAM_DIRECTORIES:
        directory = target / name
        if not directory.exists():
            continue
        for path, info, is_directory in descendants(directory):
            relative = path.relative_to(target)
            kind, digest = entries.get(relative, (None, None))
            if kind is None or (kind == "D") != is_directory or (kind == "E" and sha256(path) != digest):
                preserved.append((relative, is_directory, kind == "E", info.st_size))
    return preserved


def process_images():
    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
            ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
            ("name", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for method in (kernel.Process32FirstW, kernel.Process32NextW):
        method.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
        method.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    )
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        if not kernel.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise ctypes.WinError(ctypes.get_last_error())
        while True:
            if entry.name.lower() in ("equaxis.exe", "python.exe", "pythonw.exe"):
                handle = kernel.OpenProcess(0x1000, False, entry.pid)
                if handle:
                    try:
                        buffer = ctypes.create_unicode_buffer(32768)
                        length = wintypes.DWORD(len(buffer))
                        if kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
                            yield Path(buffer.value)
                    finally:
                        kernel.CloseHandle(handle)
            if not kernel.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel.CloseHandle(snapshot)


def require_stopped(target):
    active = next((path for path in process_images() if extended(path).is_relative_to(target)), None)
    if active is not None:
        raise ValueError(f"Close Equaxis and its calculation processes before replacing files: {active}")


def ensure_space(target, required, preserved):
    # Existing program files stay allocated while their directory entries are moved.
    # Copies of user files are the only additional target-volume cost of reserving an update.
    needed = required + sum((size + 4095) // 4096 * 4096 for _, directory, _, size in preserved if not directory)
    free = shutil.disk_usage(target).free
    if free < needed:
        raise OSError(f"Insufficient disk space on {target.drive}: required {needed}, available {free} bytes")


def set_state(backup, phase):
    pending = backup / "phase.new"
    pending.write_text(phase, encoding="ascii")
    pending.replace(backup / "phase")


def remove_path(path):
    info = plain_path(path)
    if info is not None:
        if stat.S_ISDIR(info.st_mode):
            shutil.rmtree(path)
        else:
            path.unlink()


def rename_with_retry(source, destination):
    # Windows can briefly deny a directory rename after a process releases its DLLs.
    deadline = time.monotonic() + 5.0
    while True:
        try:
            source.rename(destination)
            return
        except OSError as error:
            if error.winerror not in (5, 32, 33) or time.monotonic() >= deadline:
                raise
            time.sleep(0.25)


def copy_preserved(target, old, escrow, preserved):
    user_paths = {relative for relative, _, _, _ in preserved}
    for relative, directory, modified, _ in preserved:
        # A fresh venv must stay isolated even if the old runtime contained extra wheels.
        root = escrow if relative.parts[0] in (".venv", "python") else target
        destination = root / relative
        if directory:
            destination.mkdir(parents=True, exist_ok=True)
            continue
        if modified and destination.exists():
            index = 1
            while destination.exists() or destination.relative_to(root) in user_paths:
                suffix = f" {index}" if index > 1 else ""
                destination = destination.with_name(
                    f"{relative.stem} (сохранённая копия{suffix}){relative.suffix}"
                )
                index += 1
        destination.parent.mkdir(parents=True, exist_ok=True)
        with (old / relative).open("rb") as source, destination.open("xb") as output:
            shutil.copyfileobj(source, output)
        shutil.copystat(old / relative, destination)


def snapshot_registration(settings, backup, target):
    if not settings:
        return
    snapshot = {
        "registry": [],
        "uninstaller": [],
        "shortcuts": [],
        "uninstall_key": settings["uninstall_key"],
        "uninstall_existed": False,
    }
    values = settings["values"]
    uninstall_key = settings["uninstall_key"]
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, uninstall_key,
                            access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as handle:
            snapshot["uninstall_existed"] = True
            values.extend((uninstall_key, winreg.EnumValue(handle, index)[0])
                          for index in range(winreg.QueryInfoKey(handle)[1]))
    except FileNotFoundError:
        pass
    for key, name in values:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as handle:
                data, kind = winreg.QueryValueEx(handle, name)
        except FileNotFoundError:
            data, kind = None, None
        if isinstance(data, bytes):
            data = {"hex": data.hex()}
        snapshot["registry"].append((key, name, data, kind))
    saved = backup / "setup"
    saved.mkdir()
    for path in target.iterdir():
        if UNINSTALL_FILE.fullmatch(path.name):
            plain_path(path)
            shutil.copy2(path, saved / path.name)
            snapshot["uninstaller"].append(path.name)
    for index, name in enumerate(settings["shortcuts"]):
        path = Path(name)
        existed = path.is_file()
        if existed:
            plain_path(path)
            shutil.copy2(path, saved / f"shortcut-{index}")
        snapshot["shortcuts"].append((name, existed))
    (backup / "registration.json").write_text(json.dumps(snapshot), encoding="utf-8")


def restore_registration(backup, target):
    record = backup / "registration.json"
    if not record.is_file():
        return
    snapshot = json.loads(record.read_text(encoding="utf-8"))
    uninstall_key = snapshot["uninstall_key"]
    registered_names = {name.casefold() for key, name, _, _ in snapshot["registry"] if key == uninstall_key}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, uninstall_key,
                            access=winreg.KEY_READ | winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as handle:
            current_names = [winreg.EnumValue(handle, index)[0] for index in range(winreg.QueryInfoKey(handle)[1])]
            for name in current_names:
                if name.casefold() not in registered_names:
                    winreg.DeleteValue(handle, name)
        if not snapshot["uninstall_existed"]:
            winreg.DeleteKeyEx(winreg.HKEY_CURRENT_USER, uninstall_key, winreg.KEY_WOW64_64KEY, 0)
    except FileNotFoundError:
        pass
    for key, name, data, kind in snapshot["registry"]:
        flags = winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY
        if kind is None:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, access=flags) as handle:
                    winreg.DeleteValue(handle, name)
            except FileNotFoundError:
                pass
        else:
            if isinstance(data, dict):
                data = bytes.fromhex(data["hex"])
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key, access=flags) as handle:
                winreg.SetValueEx(handle, name, 0, kind, data)
    saved = backup / "setup"
    for path in target.iterdir():
        if UNINSTALL_FILE.fullmatch(path.name) and path.name not in snapshot["uninstaller"]:
            plain_path(path)
            path.unlink()
    for name in snapshot["uninstaller"]:
        plain_path(target / name)
        shutil.copy2(saved / name, target / name)
    for index, (name, existed) in enumerate(snapshot["shortcuts"]):
        path = Path(name)
        plain_path(path)
        if existed:
            shutil.copy2(saved / f"shortcut-{index}", path)
        else:
            path.unlink(missing_ok=True)


def owned_backup(target, token):
    backup = target / BACKUP_NAME
    plain_path(backup)
    if (backup / "token").read_text(encoding="ascii") != token:
        raise ValueError(f"The deployment workspace does not own this backup: {backup}")
    return backup


def rollback(target, token, *, restore_setup=False):
    backup = owned_backup(target, token)
    old = backup / "old"
    phase = (backup / "phase").read_text(encoding="ascii")
    if phase == "committed":
        raise ValueError(f"Deployment already committed: {backup}")
    if phase in ("deploying", "prepared"):
        for name in PROGRAM_NAMES:
            remove_path(target / name)
        # If restoring one old directory fails, a retry must not delete ones already restored.
        set_state(backup, "restoring")
    for name in PROGRAM_NAMES:
        previous = old / name
        if previous.exists():
            rename_with_retry(previous, target / name)
    if restore_setup:
        restore_registration(backup, target)
    preserve_root = (backup / "existing-directory").exists()
    remove_path(backup)
    if not preserve_root and not any(target.iterdir()):
        target.rmdir()


def commit(target, token):
    backup = owned_backup(target, token)
    escrow = backup / "user-files"
    if escrow.is_dir():
        name = "Сохранённые файлы программы"
        destination = target / name
        index = 2
        while attributes(destination) is not None:
            destination = target / f"{name} ({index})"
            index += 1
        escrow.rename(destination)
    set_state(backup, "committed")
    remove_path(backup)


def prepare(target, runtime, manifest, *, token, registered_version, allow_downgrade, registration):
    backup = target / BACKUP_NAME
    for path in (*reversed(target.parents), target):
        plain_path(path)
    if attributes(backup) is not None:
        raise ValueError(f"Previous deployment data still exists: {backup}")
    if target.exists() and not target.is_dir():
        raise ValueError(f"Installation destination is not a directory: {target}")
    preserved = []
    previous_version = None
    existed = target.is_dir()
    if existed and any(target.iterdir()):
        for name in PROGRAM_NAMES:
            plain_path(target / name)
        if not (target / INVENTORY).is_file():
            raise ValueError(f"Installation destination is not empty and has no Equaxis inventory: {target}")
        if not registered_version and any(UNINSTALL_FILE.fullmatch(path.name) for path in target.iterdir()):
            raise ValueError("Use Equaxis Setup to update the registered installation")
        previous_version, entries = read_installation(target)
        preserved = unowned_paths(target, entries)
        if registered_version and previous_version != registered_version:
            raise ValueError("The program version does not match the Equaxis registration")
        if version_key(previous_version) > version_key(manifest["version"]) and not allow_downgrade:
            raise ValueError(f"Downgrade from Equaxis {previous_version} requires explicit confirmation")
    elif registered_version:
        raise ValueError("The registered Equaxis installation is missing")

    volume = target if existed else next(parent for parent in target.parents if parent.is_dir())
    ensure_space(volume, manifest["space"]["installed_bytes"], preserved)
    require_stopped(target)
    target.mkdir(parents=True, exist_ok=True)
    backup.mkdir()
    old = backup / "old"
    old.mkdir()
    (backup / "token").write_text(token, encoding="ascii")
    set_state(backup, "backing-up")
    try:
        if existed:
            (backup / "existing-directory").touch()
        snapshot_registration(registration, backup, target)
        if previous_version:
            print(f"Replacing Equaxis {previous_version} with {manifest['version']}", flush=True)
            # Remove the launcher first. Check again before moving the interpreter and venv.
            rename_with_retry(target / "Equaxis.exe", old / "Equaxis.exe")
            require_stopped(target)
            for name in PROGRAM_NAMES[1:]:
                path = target / name
                if path.exists():
                    rename_with_retry(path, old / name)
        set_state(backup, "deploying")
        shutil.copytree(runtime, target / "python")
        final = ordinary(target)
        subprocess.run(
            [final / "python/python.exe", "-X", "utf8", "-I", "-B", HERE / "package.py", "deploy", final],
            check=True,
        )
        copy_preserved(target, old, backup / "user-files", preserved)
        set_state(backup, "prepared")
    except BaseException:
        try:
            rollback(target, token)
            if previous_version:
                print("EQAXIS_UPDATE_ROLLED_BACK", flush=True)
        except Exception as error:
            raise RuntimeError(f"Previous files remain at {old}. Rollback failed: {error}") from error
        raise


def main():
    mode, directory, flags = sys.argv[1:]
    target = extended(Path(os.path.abspath(directory)))
    data = json.loads(Path(flags).read_text(encoding="utf-8-sig"))
    if mode == "Rollback":
        rollback(target, data["token"], restore_setup=True)
    elif mode == "Commit":
        commit(target, data["token"])
    else:
        manifest = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))
        prepare(target, extended(Path(sys.base_prefix)), manifest, **data)
        if mode == "Install":
            commit(target, data["token"])


if __name__ == "__main__":
    main()
