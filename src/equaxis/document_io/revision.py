"""Metadata and a digest of the bytes read from a regular document file."""

from dataclasses import dataclass
from hashlib import sha256
from os import stat_result


@dataclass(frozen=True, slots=True)
class FileRevision:
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int
    digest: str | None

    @classmethod
    def from_data(cls, info: stat_result, data: bytes | bytearray) -> "FileRevision":
        return cls(info.st_dev, info.st_ino, len(data), info.st_mtime_ns, info.st_ctime_ns,
                   sha256(data).hexdigest())

    @classmethod
    def oversized(cls, info: stat_result) -> "FileRevision":
        return cls(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, None)
