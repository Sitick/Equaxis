"""Metadata and a digest of the bytes read from a regular document file."""

from dataclasses import dataclass
from os import stat_result


@dataclass(frozen=True, slots=True)
class FileRevision:
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int
    digest: str | None

    def same_content(self, other: "FileRevision | None") -> bool:
        return (other is not None and self.digest is not None
                and self.size == other.size and self.digest == other.digest)

    @classmethod
    def from_stat(cls, info: stat_result) -> "FileRevision":
        return cls(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, None)
