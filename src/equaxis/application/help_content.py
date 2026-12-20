"""Local user documentation and the bundled worksheet catalog."""

import re
import sys
from dataclasses import dataclass
from pathlib import Path


RESOURCES = Path(__file__).absolute().parents[1] / "resources"
MANUAL = RESOURCES / "help"
SOURCE_ROOT = RESOURCES.parents[2]
INSTALL_ROOT = Path(sys.prefix).parent
HOME = "start"
FUNCTIONS = "functions"
SHORTCUTS = "shortcuts"
CHANGELOG = "changelog"
LICENSES = "licenses"
GUIDE = (
    HOME, "editor", "operators", "definitions", "matrices", "units", "plots", "symbolic",
    "calculus", "solvers", "precision", "documents", "settings", "print", SHORTCUTS, "errors",
)


@dataclass(frozen=True)
class HelpPage:
    key: str
    title: str
    markdown: str
    group: tuple[str, ...] = ()


@dataclass(frozen=True)
class Example:
    path: Path
    category: str
    title: str
    description: str

    @property
    def key(self) -> str:
        return self.path.name.split("_", 1)[0]


def example_catalog() -> tuple[Example, ...]:
    directory = next((root / "examples" for root in (SOURCE_ROOT, INSTALL_ROOT)
                      if (root / "examples" / "README.md").is_file()), SOURCE_ROOT / "examples")
    markdown = (directory / "README.md").read_text(encoding="utf-8")
    examples = []
    for section in re.split(r"(?m)^## ", markdown)[1:]:
        category, _, content = section.partition("\n")
        for entry in re.split(r"(?m)^### ", content)[1:]:
            title, _, body = entry.partition("\n")
            match = re.match(r"Файл: `([^/`\\]+\.eqx)`\s*\n\s*([^\n]+)", body)
            if match is None:
                raise ValueError(f"В каталоге отсутствует файл или описание примера «{title}».")
            name, description = match.groups()
            examples.append(Example(directory / name, category, title, description))
    return tuple(examples)


def help_pages() -> tuple[HelpPage, ...]:
    pages = []
    for key in GUIDE:
        markdown = (MANUAL / f"{key}.md").read_text(encoding="utf-8")
        pages.append(HelpPage(key, markdown.splitlines()[0].removeprefix("# "), markdown,
                              ("Руководство пользователя",)))
    reference = (MANUAL / "functions.md").read_text(encoding="utf-8")
    introduction, *categories = re.split(r"(?m)^## ", reference)
    title = introduction.splitlines()[0].removeprefix("# ")
    pages.append(HelpPage(FUNCTIONS, title, introduction))
    for category in categories:
        group, _, body = category.partition("\n")
        for entry in re.split(r"(?m)^### ", body)[1:]:
            name = entry.splitlines()[0].strip()
            pages.append(HelpPage(f"fn-{name}", name, f"# {entry}", (title, group)))
    changelog = RESOURCES / "CHANGELOG.md"
    if not changelog.is_file():
        changelog = SOURCE_ROOT / "CHANGELOG.md"
    pages.append(HelpPage(CHANGELOG, "История изменений", changelog.read_text(encoding="utf-8")))
    pages.append(HelpPage(LICENSES, "Лицензии", (MANUAL / "licenses.md").read_text(encoding="utf-8")))
    return tuple(pages)
