"""Modeless Qt Widgets help and the bundled worksheet chooser."""

import platform
import re
from functools import partial
from importlib.metadata import PackageNotFoundError, metadata, version
from weakref import ref

import PySide6
from PySide6.QtCore import Qt, qVersion
from PySide6.QtGui import QColor, QIcon, QPalette, QTextCharFormat, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QSplitter, QTextBrowser, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout,
)

from .help_content import HOME, INSTALL_ROOT, RESOURCES, example_catalog, help_pages


_KEY = Qt.ItemDataRole.UserRole
_CODE_BLOCK = re.compile(r"(?m)^```equaxis\n(.*?)\n^```$", re.DOTALL)


class HelpBrowser(QTextBrowser):
    def loadResource(self, resource_type, name):
        # The guide is entirely local text. All link targets go through the window.
        return None


class HelpWindow(QDialog):
    def __init__(self):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setWindowTitle("Справка — Equaxis")
        self.setWindowIcon(QIcon(str(RESOURCES / "Equaxis.ico")))
        available = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1020, available.width() - 40), min(720, available.height() - 80))
        self.pages = {page.key: page for page in help_pages()}
        self.items = {}
        self.page = None
        self.history = []
        self.history_index = -1
        self.owner = None
        self.copies = []
        self.matches = []

        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.back = QPushButton("Назад", self)
        self.forward = QPushButton("Вперёд", self)
        home = QPushButton("К началу", self)
        self.back.clicked.connect(partial(self._step, -1))
        self.forward.clicked.connect(partial(self._step, 1))
        home.clicked.connect(lambda: self.navigate(HOME))
        for button in (self.back, self.forward, home):
            button.setAutoDefault(False)
            controls.addWidget(button)
        self.search = QLineEdit(self)
        self.search.setAccessibleName("Поиск по справке")
        self.search.setPlaceholderText("Поиск по справке")
        self.search.setClearButtonEnabled(True)
        controls.addWidget(self.search, 1)
        layout.addLayout(controls)

        splitter = QSplitter(self)
        self.tree = QTreeWidget(splitter)
        self.tree.setAccessibleName("Содержание")
        self.tree.setHeaderHidden(True)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.browser = HelpBrowser(splitter)
        self.browser.setAccessibleName("Текст справки")
        self.browser.setOpenLinks(False)
        self.browser.setOpenExternalLinks(False)
        self.browser.anchorClicked.connect(self._follow)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([305, 700])
        layout.addWidget(splitter)
        self.search_status = QLabel(self)
        self.search_status.hide()
        layout.addWidget(self.search_status)

        groups = {(): self.tree.invisibleRootItem()}
        for key, page in self.pages.items():
            path = ()
            for group in page.group:
                parent = groups[path]
                path = (*path, group)
                if path not in groups:
                    groups[path] = QTreeWidgetItem(parent, [group])
                    groups[path].setToolTip(0, group)
            item = QTreeWidgetItem(groups[path], [page.title])
            item.setData(0, _KEY, key)
            item.setToolTip(0, page.title)
            self.items[key] = item
            if key == "functions":
                groups[(page.title,)] = item
        self.tree.expandToDepth(0)
        self.tree.currentItemChanged.connect(self._select)
        self.search.textChanged.connect(self._filter)
        self.search.returnPressed.connect(self._first_match)
        self.navigate(HOME)

    def show_page(self, owner, key: str) -> None:
        self.owner = ref(owner)
        self.apply_theme(owner.palette())
        self.navigate(key)
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def apply_theme(self, palette: QPalette) -> None:
        palette = QPalette(palette)
        dark = palette.color(QPalette.ColorRole.Base).lightness() < 128
        palette.setColor(QPalette.ColorRole.Link, QColor("#99c4ff" if dark else "#16549a"))
        palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#aab2bf" if dark else "#576273"))
        self.setPalette(palette)
        self._color_links()

    def _color_links(self) -> None:
        # Qt's Markdown importer sets the foreground of anchors explicitly.
        document = self.browser.document()
        anchors = []
        block = document.begin()
        while block.isValid():
            fragments = block.begin()
            while not fragments.atEnd():
                fragment = fragments.fragment()
                if fragment.charFormat().isAnchor():
                    anchors.append((fragment.position(), fragment.length()))
                fragments += 1
            block = block.next()
        link_format = QTextCharFormat()
        link_format.setForeground(self.palette().color(QPalette.ColorRole.Link))
        link_format.setFontUnderline(True)
        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        for start, length in anchors:
            cursor.setPosition(start)
            cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.mergeCharFormat(link_format)
        cursor.endEditBlock()

    def navigate(self, key: str) -> None:
        if key not in self.pages or key == self.page:
            return
        del self.history[self.history_index + 1:]
        self.history.append(key)
        self.history_index += 1
        self._display(key)

    def _step(self, offset: int) -> None:
        index = self.history_index + offset
        if 0 <= index < len(self.history):
            self.history_index = index
            self._display(self.history[index])

    def _display(self, key: str) -> None:
        self.page = key
        self.copies.clear()
        markdown = _CODE_BLOCK.sub(self._copy_link, self.pages[key].markdown)
        self.browser.document().setMarkdown(
            markdown, QTextDocument.MarkdownFeature.MarkdownDialectGitHub | QTextDocument.MarkdownFeature.MarkdownNoHTML,
        )
        self._color_links()
        self.browser.moveCursor(QTextCursor.MoveOperation.Start)
        item = self.items[key]
        if item.isHidden():
            self.search.clear()
        self.tree.setCurrentItem(item)
        self.back.setEnabled(self.history_index > 0)
        self.forward.setEnabled(self.history_index < len(self.history) - 1)

    def _copy_link(self, match: re.Match) -> str:
        self.copies.append(match[1])
        return f"{match[0]}\n\n[Копировать выражение](copy:{len(self.copies) - 1})\n"

    def _follow(self, url) -> None:
        scheme, target = url.scheme(), url.path()
        if scheme == "help":
            self.navigate(target)
        elif scheme == "copy" and target.isascii() and target.isdecimal():
            index = int(target)
            if index < len(self.copies):
                QApplication.clipboard().setText(self.copies[index])
        elif scheme == "example" and self.owner is not None:
            owner = self.owner()
            if owner is not None and owner.isVisible():
                open_example(owner, target)

    def _select(self, current, previous) -> None:
        if current is not None:
            self.navigate(current.data(0, _KEY))

    def _filter(self, query: str) -> None:
        words = query.casefold().split()
        self.matches = []

        def filter_item(item) -> bool:
            key = item.data(0, _KEY)
            page = self.pages.get(key)
            own_match = page is not None and all(word in page.markdown.casefold() for word in words)
            if own_match:
                self.matches.append(key)
            child_matches = [filter_item(item.child(index)) for index in range(item.childCount())]
            visible = own_match or any(child_matches)
            item.setHidden(not visible)
            if words and any(child_matches):
                item.setExpanded(True)
            return visible

        for index in range(self.tree.topLevelItemCount()):
            filter_item(self.tree.topLevelItem(index))
        if not words:
            self.tree.collapseAll()
            item = self.items[self.page]
            while (item := item.parent()) is not None:
                item.setExpanded(True)
        self.search_status.setText(f"Найдено страниц — {len(self.matches)}" if self.matches else "Совпадений нет")
        self.search_status.setVisible(bool(words))

    def _first_match(self) -> None:
        query = self.search.text().strip().casefold()
        if query and self.matches:
            key = next((key for key in self.matches if self.pages[key].title.casefold() == query), self.matches[0])
            self.navigate(key)
            self.tree.setFocus()


def show_help(owner, key: str = HOME) -> None:
    application = QApplication.instance()
    window = getattr(application, "equaxis_help", None)
    if window is None:
        try:
            window = HelpWindow()
        except (OSError, ValueError) as error:
            owner.files._show_error("Не удалось открыть справку", error)
            return
        application.equaxis_help = window
    window.show_page(owner, key)


def update_help_theme(owner, palette: QPalette) -> None:
    window = getattr(QApplication.instance(), "equaxis_help", None)
    if window is not None and window.owner is not None and window.owner() is owner:
        window.apply_theme(palette)


def _examples(owner):
    try:
        return example_catalog()
    except (OSError, ValueError) as error:
        owner.files._show_error("Не удалось открыть каталог примеров", error)
        return ()


def open_example(owner, key: str) -> None:
    for example in _examples(owner):
        if example.key == key:
            owner.files.open_example(example.path)
            break


class ExampleDialog(QDialog):
    def __init__(self, examples, parent):
        super().__init__(parent)
        self.setPalette(parent.palette())
        self.setWindowTitle("Примеры расчётов")
        available = self.screen().availableGeometry()
        self.resize(min(690, available.width() - 40), min(570, available.height() - 80))
        layout = QVBoxLayout(self)
        self.tree = QTreeWidget(self)
        self.tree.setHeaderLabel("Расчётный лист")
        layout.addWidget(self.tree)
        self.description = QLabel(self)
        self.description.setWordWrap(True)
        self.description.setMinimumHeight(2 * self.description.fontMetrics().lineSpacing())
        layout.addWidget(self.description)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, self)
        self.open_button = buttons.addButton("Открыть", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.example = None
        groups = {}
        for example in examples:
            if example.category not in groups:
                groups[example.category] = QTreeWidgetItem(self.tree, [example.category])
            item = QTreeWidgetItem(groups[example.category], [example.title])
            item.setData(0, _KEY, example)
        self.tree.expandAll()
        self.tree.currentItemChanged.connect(self._select)
        self.tree.itemDoubleClicked.connect(self._activate)
        self.tree.setCurrentItem(self.tree.topLevelItem(0).child(0))

    def _select(self, item, previous) -> None:
        self.example = item.data(0, _KEY) if item else None
        self.description.setText(self.example.description if self.example else "")
        self.open_button.setEnabled(self.example is not None)

    def _activate(self, item, column) -> None:
        if item.data(0, _KEY) is not None:
            self.accept()


def show_examples(owner) -> None:
    examples = _examples(owner)
    if examples:
        dialog = ExampleDialog(examples, owner)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.example is not None:
            owner.files.open_example(dialog.example.path)
        dialog.deleteLater()


def show_about(owner) -> None:
    try:
        release = version("equaxis")
    except PackageNotFoundError:
        release = QApplication.applicationVersion() or "сборка из исходников"
    licenses = ["Equaxis — GNU General Public License v3.0 (GPL-3.0-only)",
                "Дополнительное разрешение для Microsoft Visual C++ Runtime: LICENSE-EXCEPTION.txt",
                "Python — Python Software Foundation License"]
    for component in ("PySide6-Essentials", "shiboken6", "numpy", "pyqtgraph", "sympy",
                      "mpmath", "lark", "ruamel.yaml", "colorama", "pip"):
        try:
            info = metadata(component)
        except PackageNotFoundError:
            continue
        license_name = info.get("License-Expression") or info.get("License")
        if not license_name:
            license_name = next((line.rsplit(" :: ", 1)[-1] for line in info.get_all("Classifier", [])
                                 if line.startswith("License ::")), "")
        if license_name:
            licenses.append(f"{component} — {license_name.strip().splitlines()[0]}")
    folder = INSTALL_ROOT / "licenses"
    details = "\n".join(licenses)
    if folder.is_dir():
        details += f"\n\nТексты лицензий и сведения о соответствующих исходниках:\n{folder}"
    dialog = QMessageBox(owner)
    dialog.setPalette(owner.palette())
    dialog.setWindowTitle("О программе")
    icon = QIcon(str(RESOURCES / "Equaxis.ico"))
    dialog.setWindowIcon(icon)
    dialog.setIconPixmap(icon.pixmap(64, 64))
    dialog.setTextFormat(Qt.TextFormat.PlainText)
    dialog.setText(f"Equaxis {release}")
    dialog.setInformativeText(
        "GNU General Public License v3.0 (GPL-3.0-only)\n"
        "Дополнительное разрешение для Microsoft Visual C++ Runtime\n"
        f"Python {platform.python_version()}\nQt {qVersion()} · PySide6 {PySide6.__version__}"
    )
    dialog.setDetailedText(details)
    dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
    dialog.exec()
    dialog.deleteLater()
