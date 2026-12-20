"""One-time EQX conversion using the original Equaxis 0.15.0a1 reader."""

import argparse
from importlib.metadata import PackageNotFoundError, version
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


def convert(source: Path, destination: Path) -> None:
    from equaxis.document_io import DocumentError, DocumentErrorCode, dump_bytes, load_bytes
    from equaxis.document_io._yaml import parse_yaml
    from equaxis.document_io.atomic import _sync_directory, atomic_write
    from equaxis.document_io.loader import _check_worker_request, _decode, _read_file
    from equaxis.document_io.schema import restore_worksheet, validate_schema

    text = _decode(_read_file(source)).removeprefix("\ufeff")
    if text.startswith("\ufeff"):
        raise DocumentError(DocumentErrorCode.INVALID_ENCODING, "Допускается один начальный UTF-8 BOM")
    tree = parse_yaml(text)
    document = restore_worksheet(validate_schema(tree))
    schema = tree.value["version"].value
    if schema == 22:
        raise ValueError("Документ уже использует схему EQX 22")
    _check_worker_request(document)

    # 0.15 emits a normalized projection. Its schemas 18–21 are subsets of 22.
    original = dump_bytes(document)
    header, separator, contents = original.partition(b"\n")
    if header not in (b"version: 18", b"version: 19", b"version: 20", b"version: 21") or not separator:
        raise ValueError("Неожиданный заголовок записи Equaxis 0.15.0a1")
    upgraded = b"version: 22\n" + contents
    if load_bytes(upgraded) != load_bytes(original):
        raise ValueError("Содержимое после конвертации отличается от проверенного листа")

    with TemporaryDirectory(prefix=".eqx22-", dir=destination.parent) as staging:
        staged = Path(staging) / "document.eqx"
        atomic_write(upgraded, staged)
        # Both operations fail if the destination already exists, even after a concurrent write.
        if os.name == "nt":
            staged.rename(destination)
        else:
            os.link(staged, destination)
        _sync_directory(destination.parent)


def main() -> int:
    parser = argparse.ArgumentParser(description="Конвертация копий EQX схем 1–21 в схему 22")
    parser.add_argument("--output-dir", required=True, type=Path, help="существующий каталог для копий")
    parser.add_argument("documents", nargs="+", type=Path, help="исходные документы EQX")
    options = parser.parse_args()
    try:
        installed = version("equaxis")
    except PackageNotFoundError:
        installed = None
    if installed != "0.15.0a1":
        parser.error("Запустите утилиту в отдельном окружении с Equaxis 0.15.0a1")
    if not options.output_dir.is_dir():
        parser.error("Каталог назначения должен существовать")

    failed = False
    for source in options.documents:
        destination = options.output_dir / source.name
        try:
            if source.suffix.lower() != ".eqx":
                raise ValueError("Ожидался файл с расширением .eqx")
            convert(source, destination)
        except FileExistsError:
            print(f"{source}: файл назначения уже существует: {destination}", file=sys.stderr)
            failed = True
        except (OSError, ValueError) as error:
            print(f"{source}: {error}", file=sys.stderr)
            failed = True
        else:
            print(f"{source} → {destination}")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
