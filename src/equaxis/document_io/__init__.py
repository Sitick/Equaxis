"""Qt-free entry points for opening Equaxis documents."""

from .errors import DocumentError, DocumentErrorCode
from .loader import load_bytes, load_file, load_text, validate_document
from .writer import dump_bytes, dump_text, save_file

__all__ = [
    "DocumentError", "DocumentErrorCode", "load_bytes", "load_file", "load_text",
    "validate_document",
    "dump_bytes", "dump_text", "save_file",
]
