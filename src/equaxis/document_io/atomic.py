"""Publish complete bytes using a temporary file beside the destination."""

from collections.abc import Callable
from errno import EBADF, EINVAL, ENOTSUP
import os
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile

from .errors import DocumentError, DocumentErrorCode as Code


def _failure(code: Code, message: str, error: OSError) -> DocumentError:
    if getattr(error, "winerror", None) in (32, 33):
        code = Code.FILE_BUSY
    elif isinstance(error, PermissionError) and code in (Code.TEMP_FILE, Code.REPLACE_ERROR):
        code = Code.ACCESS_DENIED
    return DocumentError(code, f"{message}. {error}")


def _sync_directory(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as error:
        if error.errno not in (EBADF, EINVAL, ENOTSUP):
            raise


def atomic_write(data: bytes, path: Path, *, before_replace: Callable[[], None] | None = None,
                 temp_prefix: str = ".equaxis-") -> None:
    stage = Code.TEMP_FILE
    temporary = None
    stream = None
    failure = None
    committed = False
    try:
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not S_ISREG(info.st_mode):
                raise DocumentError(Code.INVALID_DESTINATION, "Назначение должно быть обычным файлом")
        try:
            stream = NamedTemporaryFile(mode="wb", prefix=temp_prefix, suffix=".tmp",
                                        dir=path.parent, delete=False)
        except FileNotFoundError as error:
            raise _failure(Code.DIRECTORY_NOT_FOUND, "Каталог назначения не найден", error) from error
        temporary = Path(stream.name)
        stage = Code.WRITE_ERROR
        remaining = memoryview(data)
        while remaining:
            count = stream.write(remaining)
            if not count:
                raise OSError("Запись не продвинулась")
            remaining = remaining[count:]
        stream.flush()
        stage = Code.SYNC_ERROR
        os.fsync(stream.fileno())
        stage = Code.CLOSE_ERROR
        stream.close()
        stream = None
        if before_replace is not None:
            before_replace()
        stage = Code.REPLACE_ERROR
        os.replace(temporary, path)
        temporary = None
        committed = True
        stage = Code.SYNC_ERROR
        _sync_directory(path.parent)
    except DocumentError as error:
        failure = error
    except (OSError, ValueError) as error:
        failure = _failure(stage, "Файл заменён, синхронизация каталога не завершена" if committed
                           else "Не удалось записать документ", error)
        failure.__cause__ = error
    finally:
        for action in (stream.close if stream is not None else None,
                       temporary.unlink if temporary is not None else None):
            if action is None:
                continue
            try:
                action()
            except OSError as error:
                cleanup = _failure(Code.CLEANUP_ERROR, "Не удалось очистить временный файл", error)
                cleanup.__cause__ = error
                if failure is None:
                    failure = cleanup
                else:
                    failure.cleanup_error = cleanup
    if failure is not None:
        failure.committed = committed
        raise failure
