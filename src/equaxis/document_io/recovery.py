"""Versioned recovery envelope containing one ordinary schema 1 document."""

from dataclasses import asdict, dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
from stat import S_ISREG

from equaxis._json_validation import unique_fields
from equaxis.worksheet import Worksheet

from .atomic import atomic_write
from .errors import DocumentError, DocumentErrorCode as Code
from .limits import MAX_FILE_BYTES
from .loader import _read_regular, load_bytes
from .revision import FileRevision
from .writer import dump_bytes


_HEADER_LIMIT = 16 * 1024
MAX_RECOVERY_FILES = 64
MAX_RECOVERY_BYTES = 128 * 1024 * 1024
_NAME = re.compile(r"([0-9a-f]{32})\.recovery\Z")
_STAGED = re.compile(r"\.([0-9a-f]{32})\.recovery-[a-z0-9_]{8}\.tmp\Z")
_REQUIRED = {"version", "session_id", "source", "name", "created", "updated", "base"}


@dataclass(frozen=True, slots=True)
class RecoveryMetadata:
    session_id: str
    source: str | None
    name: str
    created: str
    updated: str
    base: FileRevision | None


def _invalid(message: str) -> DocumentError:
    return DocumentError(Code.RECOVERY_ERROR, message)


def _unique(items):
    return unique_fields(items, "Повторяющееся поле")


def _parse_metadata(raw: bytes | bytearray, path: Path) -> RecoveryMetadata:
    if len(raw) > _HEADER_LIMIT:
        raise _invalid("Превышен размер заголовка восстановления")
    name = _NAME.fullmatch(path.name)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if (type(data) is not dict or set(data) != _REQUIRED or type(data["version"]) is not int
                or data.pop("version") != 1 or name is None or data["session_id"] != name[1]):
            raise ValueError("Неизвестный формат или идентификатор восстановления")
        for field in ("name", "created", "updated"):
            if type(data[field]) is not str:
                raise ValueError(f"Недопустимое поле {field}")
        source = data["source"]
        if source is not None and (type(source) is not str or "\0" in source or not Path(source).is_absolute()):
            raise ValueError("Недопустимый исходный путь")
        created = datetime.fromisoformat(data["created"])
        updated = datetime.fromisoformat(data["updated"])
        if created.utcoffset() is None or updated.utcoffset() is None:
            raise ValueError("Требуется часовой пояс")
        base = data["base"]
        if base is not None:
            if type(base) is not dict or any(type(base[key]) is not int for key in
                    ("device", "inode", "size", "modified_ns", "changed_ns")) or not re.fullmatch(r"[a-f0-9]{64}", base["digest"]):
                raise ValueError("Недопустимая базовая версия файла")
            data["base"] = FileRevision(**base)
        return RecoveryMetadata(**data)
    except (ValueError, KeyError, TypeError, RecursionError) as error:
        raise _invalid(f"Повреждён заголовок восстановления. {error}") from error


def recovery_candidates(root: Path) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    try:
        with os.scandir(root) as entries:
            candidates = []
            staged = []
            for entry in entries:
                try:
                    if _NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                        candidates.append((entry.stat(follow_symlinks=False).st_mtime_ns, Path(entry.path)))
                    elif _STAGED.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                        staged.append(Path(entry.path))
                except FileNotFoundError:
                    continue
    except FileNotFoundError:
        return (), ()
    except OSError as error:
        raise _invalid(str(error)) from error
    return tuple(path for _, path in sorted(candidates, reverse=True)), tuple(staged)


def staged_target(path: Path) -> Path:
    match = _STAGED.fullmatch(path.name)
    if match is None:
        raise _invalid("Неизвестное имя временного файла восстановления")
    return path.with_name(f"{match[1]}.recovery")


def read_recovery_metadata(path: Path) -> RecoveryMetadata:
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if not S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise _invalid("Ожидался обычный файл восстановления")
            header = stream.readline(_HEADER_LIMIT + 2)
    except OSError as error:
        raise _invalid(str(error)) from error
    if not header.endswith(b"\n"):
        raise _invalid("Ожидался заголовок восстановления")
    return _parse_metadata(header[:-1], path)


def load_recovery(path: Path) -> tuple[RecoveryMetadata, Worksheet]:
    raw, _ = _read_regular(path, limit=MAX_FILE_BYTES + _HEADER_LIMIT + 1)
    end = raw.find(b"\n", 0, _HEADER_LIMIT + 1)
    if end < 0:
        raise _invalid("Ожидался заголовок восстановления")
    metadata = _parse_metadata(raw[:end], path)
    try:
        return metadata, load_bytes(raw[end + 1:])
    except DocumentError as error:
        if error.code != Code.UNSUPPORTED_VERSION:
            raise
        raise DocumentError(error.code,
                            "Копия восстановления использует неподдерживаемую схему EQX. "
                            "Восстановите лист в версии Equaxis, создавшей копию, и сохраните его как EQX.",
                            path=error.path, line=error.line, column=error.column) from error


def save_recovery(worksheet: Worksheet, metadata: RecoveryMetadata, path: Path) -> None:
    try:
        header = json.dumps({"version": 1, **asdict(metadata)}, ensure_ascii=False,
                            separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (UnicodeError, ValueError, TypeError) as error:
        raise _invalid(f"Некорректные метаданные восстановления. {error}") from error
    _parse_metadata(header, path)
    data = header + b"\n" + dump_bytes(worksheet)

    def check_budget() -> None:
        count, size = 1, len(data)
        with os.scandir(path.parent) as entries:
            for entry in entries:
                if entry.name != path.name and _NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                    count += 1
                    try:
                        size += entry.stat(follow_symlinks=False).st_size
                    except FileNotFoundError:
                        count -= 1
        if count > MAX_RECOVERY_FILES or size > MAX_RECOVERY_BYTES:
            raise _invalid("Хранилище восстановления заполнено. Освободите место в меню «Файл»")

    atomic_write(data, path, before_replace=check_budget, temp_prefix=f".{metadata.session_id}.recovery-")
