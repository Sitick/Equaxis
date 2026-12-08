"""Read a bounded YAML 1.2 event stream without resolving references."""

from collections.abc import Iterator
from dataclasses import dataclass
import re

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.events import (
    AliasEvent, DocumentEndEvent, DocumentStartEvent, Event, MappingEndEvent,
    MappingStartEvent, ScalarEvent, SequenceEndEvent, SequenceStartEvent,
    StreamEndEvent,
)
from ruamel.yaml.nodes import ScalarNode

from equaxis.worksheet.text import MAX_PARAGRAPHS, MAX_RUNS

from .errors import DocumentError, DocumentErrorCode as Code
from .limits import MAX_REGIONS, MAX_YAML_DEPTH, MAX_YAML_NODES


_TAG = "tag:yaml.org,2002:"
_SCALARS = frozenset(_TAG + kind for kind in ("str", "null", "bool", "int", "float"))
_NULLS = frozenset(("", "~", "null", "Null", "NULL"))
_BOOLEANS = frozenset(("true", "True", "TRUE", "false", "False", "FALSE"))
_INTEGER = re.compile(r"(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)")
_FLOAT = re.compile(
    r"(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"
    r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))"
)
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_FIELD = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\Z")
_REGION_SEQUENCE = re.compile(r"\$\.regions\[\d+\]\.paragraphs\Z")
_RUN_SEQUENCE = re.compile(r"(\$\.regions\[\d+\])\.paragraphs\[\d+\]\.runs\Z")


def field_path(path: str, key: str) -> str:
    if len(key) <= 80 and _FIELD.fullmatch(key):
        return f"{path}.{key}"
    return f"{path}[{key[:80]!r}]"


def _core_tag(value: str) -> str:
    # ruamel's resolver enables additional formats such as 0b10 and 1_000.
    if value in _NULLS:
        return _TAG + "null"
    if value in _BOOLEANS:
        return _TAG + "bool"
    if value[0] in "-+.0123456789":
        if _INTEGER.fullmatch(value):
            return _TAG + "int"
        if _FLOAT.fullmatch(value):
            return _TAG + "float"
    return _TAG + "str"


@dataclass(frozen=True, slots=True)
class Node:
    value: object
    line: int | None = None
    column: int | None = None

    def error(self, code: Code, message: str, path: str) -> DocumentError:
        return DocumentError(code, message, path=path, line=self.line, column=self.column)


def _event_error(event: Event, message: str, path: str = "$", code: Code = Code.INVALID_YAML) -> DocumentError:
    mark = event.start_mark
    return DocumentError(code, message, path=path, line=mark.line + 1, column=mark.column + 1)


class _Reader:
    def __init__(self, yaml: YAML, events: Iterator[Event]) -> None:
        self.yaml = yaml
        self.events = events
        self.remaining = MAX_YAML_NODES
        self.run_counts: dict[str, int] = {}

    def _check(self, event: Event, path: str) -> None:
        self.remaining -= 1
        if self.remaining < 0:
            raise _event_error(event, "Превышено число узлов YAML", path, Code.RESOURCE_LIMIT)
        if isinstance(event, AliasEvent) or getattr(event, "anchor", None) is not None:
            raise _event_error(event, "Якоря и псевдонимы YAML запрещены", path)
        allowed = _SCALARS
        if isinstance(event, MappingStartEvent):
            allowed = {_TAG + "map"}
        elif isinstance(event, SequenceStartEvent):
            allowed = {_TAG + "seq"}
        tag = getattr(event, "tag", None)
        if tag not in (None, "!") and tag not in allowed:
            raise _event_error(event, "Недопустимый тег YAML", path)

    def _scalar(self, event: ScalarEvent, path: str) -> object:
        value = event.value
        if _SURROGATE.search(value):
            raise _event_error(event, "Строка содержит недопустимый суррогат Unicode", path)
        tag = event.tag
        if tag in ("!", _TAG + "str") or (tag is None and not event.implicit[0]):
            return value
        resolved = _core_tag(value)
        if tag is None:
            tag = resolved
        elif tag != resolved and not (tag == _TAG + "float" and _FLOAT.fullmatch(value)):
            raise _event_error(event, "Значение не соответствует тегу YAML", path)
        if tag == _TAG + "str":
            return value
        node = ScalarNode(tag, value, event.start_mark, event.end_mark)
        constructor = self.yaml.constructor
        try:
            return constructor.yaml_constructors[tag](constructor, node)
        except (ValueError, KeyError, OverflowError, YAMLError) as error:
            raise _event_error(event, "Недопустимый скаляр YAML", path) from error

    def _mapping(self, path: str, depth: int) -> dict[str, Node]:
        values = {}
        for event in self.events:
            if isinstance(event, MappingEndEvent):
                return values
            self._check(event, path)
            if not isinstance(event, ScalarEvent):
                raise _event_error(event, "Ключ YAML должен быть строкой", path)
            if event.tag is None and event.implicit[0] and event.value == "<<":
                raise _event_error(event, "Ключи слияния YAML запрещены", field_path(path, "<<"))
            key = self._scalar(event, path)
            if not isinstance(key, str):
                raise _event_error(event, "Ключ YAML должен быть строкой", path)
            child_path = field_path(path, key)
            if key in values:
                raise _event_error(event, "Повторяющийся ключ YAML", child_path)
            values[key] = self.node(next(self.events), child_path, depth)
        raise StopIteration

    def _sequence(self, path: str, depth: int) -> list[Node]:
        maximum = MAX_YAML_NODES
        run_sequence = _RUN_SEQUENCE.fullmatch(path)
        region_path = run_sequence[1] if run_sequence else None
        previous_runs = self.run_counts.get(region_path, 0) if region_path else 0
        if path == "$.regions":
            maximum = MAX_REGIONS
        elif _REGION_SEQUENCE.fullmatch(path):
            maximum = MAX_PARAGRAPHS
        elif region_path:
            maximum = MAX_RUNS - previous_runs
        values = []
        for event in self.events:
            if isinstance(event, SequenceEndEvent):
                if region_path:
                    self.run_counts[region_path] = previous_runs + len(values)
                return values
            child_path = f"{path}[{len(values)}]"
            if len(values) >= maximum:
                message = ("Превышено число фрагментов текстовой области" if region_path
                           else f"Последовательность превышает {maximum} элементов")
                raise _event_error(event, message, child_path, Code.RESOURCE_LIMIT)
            values.append(self.node(event, child_path, depth))
        raise StopIteration

    def node(self, event: Event, path: str, depth: int = 0) -> Node:
        self._check(event, path)
        if isinstance(event, ScalarEvent):
            value = self._scalar(event, path)
        elif isinstance(event, (MappingStartEvent, SequenceStartEvent)):
            if depth >= MAX_YAML_DEPTH:
                raise _event_error(event, "Превышена глубина YAML", path, Code.RESOURCE_LIMIT)
            if isinstance(event, MappingStartEvent):
                value = self._mapping(path, depth + 1)
            else:
                value = self._sequence(path, depth + 1)
        else:
            raise _event_error(event, "Ожидалось значение YAML", path)
        mark = event.start_mark
        return Node(value, mark.line + 1, mark.column + 1)


def parse_yaml(source: str) -> Node:
    yaml = YAML(typ="safe", pure=True)
    yaml.version = (1, 2)
    events = yaml.parse(source)
    try:
        next(events)  # Stream start
        start = next(events)
        if not isinstance(start, DocumentStartEvent):
            raise _event_error(start, "Ожидался один документ YAML")
        if start.version not in (None, (1, 2)):
            raise _event_error(start, "Поддерживается только YAML 1.2")
        if start.tags:
            raise _event_error(start, "Директивы тегов YAML запрещены")
        document = _Reader(yaml, events).node(next(events), "$")
        end = next(events)
        if not isinstance(end, DocumentEndEvent) or not isinstance(end := next(events), StreamEndEvent):
            raise _event_error(end, "Ожидался ровно один документ YAML")
        return document
    except YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        message = getattr(error, "problem", None) or "Некорректный YAML"
        raise DocumentError(Code.INVALID_YAML, message, line=mark.line + 1 if mark else None,
                            column=mark.column + 1 if mark else None) from error
    except DocumentError:
        raise
    except (StopIteration, ValueError, OverflowError) as error:
        raise DocumentError(Code.INVALID_YAML, "Некорректный YAML") from error
    finally:
        events.close()
