"""The read-only entry points for Equaxis documents."""

import json
import os
from pathlib import Path
from stat import S_ISREG

from equaxis.worksheet import Worksheet
from equaxis.worksheet.calculation_protocol import (
    MAX_REQUEST_BYTES, CalculationSnapshot, RequestTag, decode_snapshot, encode_snapshot,
)
from equaxis.worksheet.session_protocol import frame

from ._yaml import parse_yaml
from .errors import DocumentError, DocumentErrorCode as Code
from .limits import MAX_FILE_BYTES
from .revision import FileRevision
from .schema import restore_worksheet, validate_schema


_READ_CHUNK_BYTES = 64 * 1024
_BOM = "\ufeff"
_UUID = "00000000-0000-0000-0000-000000000000"


def _file_too_large() -> DocumentError:
    return DocumentError(Code.FILE_TOO_LARGE, f"Размер документа превышает {MAX_FILE_BYTES} байт")


def _check_text_size(source: str) -> None:
    if len(source) > MAX_FILE_BYTES:
        raise _file_too_large()
    if source.isascii():
        return
    size = 0
    try:
        for start in range(0, len(source), _READ_CHUNK_BYTES):
            size += len(source[start:start + _READ_CHUNK_BYTES].encode("utf-8"))
            if size > MAX_FILE_BYTES:
                raise _file_too_large()
    except UnicodeEncodeError as error:
        raise DocumentError(Code.INVALID_ENCODING, "Строка не представима в UTF-8") from error


def _decode(data: bytes | bytearray) -> str:
    if len(data) > MAX_FILE_BYTES:
        raise _file_too_large()
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DocumentError(Code.INVALID_ENCODING, f"Некорректный UTF-8 на байте {error.start + 1}") from error


def _read_file(path: Path) -> bytearray:
    return _read_regular(path)[0]


def _read_regular(path: Path, *, fingerprint: bool = False, limit: int | None = None) -> tuple[bytearray, FileRevision | None]:
    maximum = MAX_FILE_BYTES if limit is None else limit
    try:
        # Nonblocking open prevents a replaced path from blocking on a FIFO on POSIX.
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb", buffering=0) as stream:
            info = os.fstat(stream.fileno())
            if not S_ISREG(info.st_mode):
                raise DocumentError(Code.READ_ERROR, "Ожидался обычный файл")
            if info.st_size > maximum:
                raise _file_too_large()
            data = bytearray()
            while len(data) <= maximum:
                chunk = stream.read(min(_READ_CHUNK_BYTES, maximum + 1 - len(data)))
                if not chunk:
                    if not fingerprint:
                        return data, None
                    after = os.fstat(stream.fileno())
                    if any(getattr(info, name) != getattr(after, name) for name in
                           ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")) or len(data) != after.st_size:
                        raise DocumentError(Code.FILE_CHANGED, "Файл изменился во время чтения")
                    return data, FileRevision.from_data(after, data)
                data.extend(chunk)
            raise _file_too_large()
    except FileNotFoundError as error:
        raise DocumentError(Code.FILE_NOT_FOUND, str(error)) from error
    except PermissionError as error:
        code = Code.FILE_BUSY if getattr(error, "winerror", None) in (32, 33) else Code.ACCESS_DENIED
        raise DocumentError(code, str(error)) from error
    except DocumentError:
        raise
    except (OSError, ValueError) as error:
        raise DocumentError(Code.READ_ERROR, str(error)) from error


def _check_worker_request(document: Worksheet) -> None:
    # UUIDs have the same size as those of the controller and worker. Reserve
    # room for the largest valid request counters and the longer full flag.
    tag = RequestTag(_UUID, 2**63 - 1, 2**63 - 1)
    try:
        encoded = encode_snapshot(CalculationSnapshot(tag, document))
        payload = json.loads(encoded)
        payload["full"] = False
        if len(frame(_UUID, "request", payload)) > MAX_REQUEST_BYTES:
            raise ValueError("Превышен размер запроса сессии")
        del payload
        # The receiver has its own bounds on the serialized editor tree.
        decode_snapshot(encoded)
    except (ValueError, RecursionError) as error:
        raise DocumentError(Code.WORKER_REQUEST, str(error), path="$.regions") from error


def _load(source: str) -> Worksheet:
    source = source.removeprefix(_BOM)
    if source.startswith(_BOM):
        raise DocumentError(Code.INVALID_ENCODING, "Допускается один начальный UTF-8 BOM")
    document = restore_worksheet(validate_schema(parse_yaml(source)))
    _check_worker_request(document)
    return document


def load_text(source: str) -> Worksheet:
    """Load a single YAML 1.2 document from Unicode text."""
    _check_text_size(source)
    return _load(source)


def load_bytes(data: bytes) -> Worksheet:
    """Decode and load a UTF-8 document, with an optional initial BOM."""
    return _load(_decode(data))


def load_file(path: str | Path) -> Worksheet:
    """Read a regular file, applying the byte ceiling to stat and actual reads."""
    return _load(_decode(_read_file(Path(path))))


def load_file_versioned(path: str | Path) -> tuple[Worksheet, FileRevision]:
    data, revision = _read_regular(Path(path), fingerprint=True)
    return load_bytes(data), revision


def file_revision(path: str | Path) -> FileRevision | None:
    """Return None for absence and metadata alone for oversized external files."""
    path = Path(path)
    try:
        return _read_regular(path, fingerprint=True)[1]
    except DocumentError as error:
        if error.code == Code.FILE_NOT_FOUND:
            return None
        if error.code == Code.FILE_TOO_LARGE:
            try:
                info = path.stat()
            except FileNotFoundError:
                return None
            except OSError as stat_error:
                raise DocumentError(Code.READ_ERROR, str(stat_error)) from stat_error
            if S_ISREG(info.st_mode) and info.st_size > MAX_FILE_BYTES:
                return FileRevision.oversized(info)
        raise


def validate_document(source: str) -> None:
    """Check all load-time constraints, raising DocumentError on failure."""
    load_text(source)
