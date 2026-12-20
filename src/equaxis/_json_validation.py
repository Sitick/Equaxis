"""Shared structural checks for bounded JSON inputs."""

import re


_STRUCTURE = re.compile(r'["\\{}\[\]]')


def check_depth(source: str, maximum: int, too_deep: ValueError, *, unbalanced: ValueError | None = None) -> None:
    depth = 0
    quoted = False
    escaped_at = -1
    for token in _STRUCTURE.finditer(source):
        index = token.start()
        char = source[index]
        if quoted:
            if index == escaped_at:
                continue
            if char == '\\':
                escaped_at = index + 1
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "{[":
            depth += 1
            if depth > maximum:
                raise too_deep
        elif char in "}]":
            depth -= 1
            if depth < 0 and unbalanced is not None:
                raise unbalanced


def unique_fields(pairs: list[tuple[str, object]], message: str, *, error=ValueError) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise error(message)
    return fields
