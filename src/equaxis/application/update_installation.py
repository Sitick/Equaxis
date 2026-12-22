"""Identify the registered Windows installation behind the running launcher."""

import sys
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .update_releases import version_key


_UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{E7AA571C-D8B7-4C66-89D5-F745FDFFE14D}_is1"


@dataclass(frozen=True)
class InstalledEquaxis:
    directory: Path
    version: str
    registry_key: str = _UNINSTALL_KEY

    @property
    def launcher(self) -> Path:
        return self.directory / "Equaxis.exe"

    @property
    def gate(self) -> str:
        return update_gate(self.directory)


def update_gate(directory: Path) -> str:
    key = sha256(str(directory.resolve()).casefold().encode("utf-8")).hexdigest()
    return rf"Global\Equaxis.Update.{key}"


def _registration() -> tuple[str, str]:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _UNINSTALL_KEY, 0,
                        winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY) as key:
        directory, directory_type = winreg.QueryValueEx(key, "InstallLocation")
        installed, version_type = winreg.QueryValueEx(key, "DisplayVersion")
    if directory_type != winreg.REG_SZ or version_type != winreg.REG_SZ:
        raise ValueError("Invalid Equaxis registry values")
    return directory, installed


def current_installation(running_version: str) -> InstalledEquaxis | None:
    if sys.platform != "win32":
        return None
    try:
        directory, installed = _registration()
        configured = Path(directory)
        if not configured.is_absolute() or version_key(installed) != version_key(running_version):
            return None
        resolved = configured.resolve(strict=True)
        installation = InstalledEquaxis(configured, installed, _UNINSTALL_KEY)
        launcher = Path(sys.argv[0])
        # The generated Windows console-script entry point strips the .exe suffix.
        if launcher.name.casefold() == "equaxis":
            launcher = launcher.with_suffix(".exe")
        if (launcher.resolve(strict=True) != resolved / "Equaxis.exe"
                or Path(sys.prefix).resolve(strict=True) != resolved / ".venv"
                or not (installation.directory / "installed-files.txt").is_file()):
            return None
        return installation
    except (OSError, ValueError, RuntimeError):
        return None
