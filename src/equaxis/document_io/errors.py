"""Diagnostics suitable for a command line or a future open dialog."""

from enum import StrEnum
import re


class DocumentErrorCode(StrEnum):
    FILE_NOT_FOUND = "file_not_found"
    ACCESS_DENIED = "access_denied"
    READ_ERROR = "read_error"
    INVALID_ENCODING = "invalid_encoding"
    FILE_TOO_LARGE = "file_too_large"
    INVALID_YAML = "invalid_yaml"
    UNSUPPORTED_VERSION = "unsupported_version"
    INVALID_SCHEMA = "invalid_schema"
    INVALID_SETTINGS = "invalid_settings"
    DUPLICATE_ID = "duplicate_id"
    INVALID_DRAFT = "invalid_draft"
    RESOURCE_LIMIT = "resource_limit"
    WORKER_REQUEST = "worker_request"
    INVALID_MODEL = "invalid_model"
    SERIALIZATION = "serialization"
    DIRECTORY_NOT_FOUND = "directory_not_found"
    INVALID_DESTINATION = "invalid_destination"
    TEMP_FILE = "temp_file"
    WRITE_ERROR = "write_error"
    SYNC_ERROR = "sync_error"
    CLOSE_ERROR = "close_error"
    REPLACE_ERROR = "replace_error"
    FILE_BUSY = "file_busy"
    CLEANUP_ERROR = "cleanup_error"
    FILE_CHANGED = "file_changed"
    RECOVERY_ERROR = "recovery_error"


class DocumentError(ValueError):
    def __init__(
        self, code: DocumentErrorCode, message: str, *, path: str = "$",
        line: int | None = None, column: int | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.path = path
        self.line = line
        self.column = column
        self.committed = False
        self.cleanup_error: DocumentError | None = None
        region = re.match(r"^\$\.regions\[(\d+)\]", path)
        self.region_index = int(region[1]) if region else None
        location = path if line is None else f"{path} ({line}, {column})"
        super().__init__(f"{location}: {message}")
