"""Native shell and one shared editor for mathematical document regions."""

from functools import partial
from pathlib import Path

from PySide6.QtCore import QObject, QEvent, QMimeData, QPointF, QRectF, QSettings, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QCloseEvent, QKeyEvent, QKeySequence, QColor, QPalette
from PySide6.QtWidgets import (
    QFileDialog,
    QApplication, QMainWindow, QMenu, QMessageBox, QDialog, QLabel, QGraphicsProxyWidget, QStyle, QToolTip,
)

from equaxis.document_io.revision import FileRevision
from equaxis.engine import EngineError
from equaxis.engine.ast import DerivativeNotation, DiscreteNotation, LimitDirection
from equaxis.engine.functions import (
    MAX_TAYLOR_ORDER, SERIES_NOTICE, SERIES_TRANSFORMATIONS, SYMBOLIC_TRANSFORMATIONS, TRANSFORMATION_NOTICE,
)
from equaxis.engine.limits import DEFAULT_LIMITS
from equaxis.engine.matrix_display import VectorOrientation, check_matrix_unit_signature
from equaxis.math_editor.catalog_dialog import CatalogDialog
from equaxis.math_editor.diagnostic_location import diagnostic_text
from equaxis.math_editor.layout import layout_calculus_operator
from equaxis.math_editor.structural import Command, limit_address
from equaxis.math_editor.unit_catalog import catalog_registry, result_unit_kind, result_unit_source, unit_catalog
from equaxis.math_editor.vectorization_ui import (
    VECTORIZATION, VECTORIZATION_WITH_GAPS, configure_vectorization_button, set_vectorization_icons,
)
from equaxis.worksheet import MathRegion, Position, Worksheet
from equaxis.worksheet.plot import CurveSeries, NamedSeries, PlotCurve, PlotRegion
from equaxis.worksheet.image import ImageData, ImageRegion
from equaxis.worksheet.image_item import has_image_data, read_image_clipboard, read_image_file
from equaxis.worksheet.pages import MARGIN_SNAP_PIXELS, PageSettings, PageViewSettings
from equaxis.worksheet.geometry import display_to_mm, snap_position
from equaxis.worksheet.controller import CommandRouter
from equaxis.worksheet.session import CommandContext, Interaction, RegionEdit, WorksheetSession
from equaxis.worksheet.clipboard import MIME_TYPE as REGIONS_MIME, MAX_BYTES, decode_regions, encode_regions, instantiate_regions
from equaxis.math_editor.clipboard import ClipboardError, EXPRESSION_MIME_TYPES, MIME_TYPE as EXPRESSION_MIME, encode_tree, plain_expression
from equaxis.math_editor.cursor_layout import CursorGeometry
from equaxis.math_editor.editor_widget import SOLVER_LAYOUT_LABEL
from equaxis.math_editor.layout import layout_editable
from equaxis.math_editor.model import Placeholder, from_ast, get_at
from equaxis.qt_dialogs import select_color
from hashlib import sha256
from equaxis.worksheet.editor import WorksheetEditor
from equaxis.worksheet.view import MM_PER_UNIT, FormulaItem, VectorPlotItem, WorksheetView, formula_font
from equaxis.worksheet.settings import MAX_COORDINATE_MM, DEFAULT_DEBOUNCE_MS

from .actions import MathActions
from .constants_panel import ConstantsPanel
from .settings import (
    InterfaceSettings, LAYOUT_VERSION, ensure_accessible, theme_palette,
    user_display_defaults, save_user_display_defaults, user_text_defaults, save_user_text_defaults,
)
from .help_content import CHANGELOG, FUNCTIONS, HOME, LICENSES, SHORTCUTS
from .toolbars import action_grid, configure_action_menu, dock, toolbar
from .worksheet_controls import WorksheetControls
from .greek_panel import greek_panel
from .calculation_controls import CalculationDialog, MODE_LABELS, ResultDisplayDialog, computation_mode_combo
from .calculation_preferences import CalculationPreferences, load_calculation_defaults, save_calculation_defaults
from .unit_favorites import load_favorites, save_favorites, FavoritesDialog
from equaxis.units.registry import SI_REGISTRY
from equaxis.worksheet.calculation_process import WorksheetCalculation
from equaxis.worksheet.calculation import ResultPhase
from equaxis.worksheet.order import ordered_regions
from equaxis.worksheet.result_clipboard import ResultCopyMode, copy_results_text, copyable_symbolic_expression, has_current_result
from equaxis.engine import CalculationSettings, ComputationMode
from equaxis.units.display import base_unit_source
from equaxis.units.parser import unit_signature
from dataclasses import replace
from equaxis.worksheet.text import TextRegion, TextParagraph, TextRun, TextFormat, TextStyle
from equaxis.worksheet.text_editor import TextEditor
from .text_controls import TextControls, TextDefaultsDialog
from .page_dialog import PageDialog
from .source_dialog import SourceDialog
from .document_files import DocumentFiles
from .update_controls import UpdateControls


_ACCELERATION_SETTING = "application/calculation/allow_acceleration"


def demonstration_document() -> Worksheet:
    return Worksheet(tuple(MathRegion(source, Position(x, y), id=identifier) for identifier, source, x, y in (
        ("voltage", "U := 24{V}", 15, 15), ("resistance", "R := 4.7{kohm}", 15, 35),
        ("current", "to(U/R,{mA}) =", 15, 55), ("matrix", "[[1,2],[3,4]]", 100, 15),
        ("function", "f(x) := (x^2+1)/sqrt(x+2)", 15, 75),
    )), title="Демонстрационный лист")


class MainWindow(QMainWindow):
    edit_finished = Signal(object)
    document_changed = Signal(object)

    @property
    def document(self) -> Worksheet:
        return self.session.document

    @document.setter
    def document(self, document: Worksheet) -> None:
        self.session.document = document

    @property
    def active_region_id(self) -> str | None:
        return self.session.active_id

    @property
    def editing_text(self) -> bool:
        return self.active_region_id is not None and isinstance(self.document.region(self.active_region_id),TextRegion)

    def __init__(self, *, settings: QSettings | None = None, document: Worksheet | None = None,
                 automatic: bool | None = None, source_document: Worksheet | None = None,
                 formula_layouts=None) -> None:
        super().__init__()
        # The Windows native dark style can ignore a light palette for menu/button text.
        # Fusion honours both application themes while retaining the native Qt platform.
        if QApplication.style().name() != "fusion":
            QApplication.setStyle("Fusion")
        self.setWindowTitle("Equaxis[*]")
        self.resize(1180, 820)
        self.setDockOptions(self.DockOption.AllowTabbedDocks | self.DockOption.AllowNestedDocks)
        self.interface_settings = InterfaceSettings(settings)
        debounce_ms = DEFAULT_DEBOUNCE_MS
        if document is None:
            preferences = load_calculation_defaults(self.interface_settings.store)
            debounce_ms = preferences.debounce_ms
            template = source_document.display if source_document is not None else user_display_defaults(self.interface_settings.store)
            text_defaults = user_text_defaults(self.interface_settings.store)
            if text_defaults is None:
                text_defaults = replace(source_document.text_defaults) if source_document is not None else TextStyle()
            document = Worksheet(calculation=preferences.calculation, row_height_mm=preferences.row_height_mm,
                                 display=replace(template), text_defaults=text_defaults)
            if source_document is not None:
                document = replace(document, pages=replace(source_document.pages),
                                   grid=replace(document.grid, step_mm=source_document.grid.step_mm))
        self.session = WorksheetSession(document, debounce_ms=debounce_ms)
        self._document_windows = []
        self._closing = False
        self.recent_result_units: tuple[str, ...] = ()
        self.router = CommandRouter()
        self._loading_editor = False
        self._paste_digest: bytes | None = None
        self._paste_base: Position | None = None
        self._paste_count = 0
        self._pasting = False
        self._paste_anchors: set[tuple[float, float]] = set()
        self.theme = "system"
        self.view = WorksheetView(self.document, self, formula_layouts=formula_layouts,
                                  plot_antialias=self.interface_settings.store.value(
            "application/plot/antialias", True, type=bool))
        self.setCentralWidget(self.view)
        self.editor = WorksheetEditor(self.view.viewport())
        self.editor.setFont(formula_font())
        self.editor.setEnabled(False)
        self.editor.hide()
        self.text_editor = TextEditor()
        self.text_proxy = QGraphicsProxyWidget()
        self.text_proxy.setParent(self)
        self.text_proxy.setWidget(self.text_editor)
        self.text_proxy.setScale(MM_PER_UNIT)
        self.text_proxy.setZValue(1_000_000_000)
        self.text_proxy.hide()
        self.text_editor.changed.connect(self._text_changed)
        self.text_editor.cursorPositionChanged.connect(self._text_cursor_moved)
        self.text_editor.finished.connect(self.finish_editing)
        self.text_editor.issue.connect(lambda message:self.statusBar().showMessage(message))
        self.text_editor.undoAvailable.connect(self._sync_history_actions)
        self.text_editor.redoAvailable.connect(self._sync_history_actions)
        self.calculation = WorksheetCalculation(self.document, self, debounce_ms=debounce_ms, acceleration_allowed=
            self.interface_settings.store.value(_ACCELERATION_SETTING, True, type=bool))
        self.math = MathActions(self, self.router)
        self.menus = {name: self.menuBar().addMenu(name) for name in (
            "Файл", "Правка", "Вставка", "Вычисления", "Вид", "Настройки", "Справка",
        )}
        self.toolbars = {}
        self.docks = {}
        self.files = DocumentFiles(self)
        self._build_actions()
        self.updates = UpdateControls(self)
        self.updates.add_actions()
        self._build_panels()
        self._build_page_actions()
        self.text_controls = TextControls(self)
        self.text_editor.region_actions = [self.text_controls.background_action]
        self.toolbars['text_formatting'] = self.text_controls.bar
        self.menus['Вид'].addAction(self.text_controls.bar.toggleViewAction())
        self.text_controls.sync()
        self._build_theme_menu()
        self.view.edit_requested.connect(self.activate_region)
        self.view.plot_view_changed.connect(self._set_plot_view_state)
        self.view.result_unit_requested.connect(self._result_unit_catalog)
        self.view.result_cell_unit_requested.connect(self._result_cell_unit_catalog)
        self.view.region_chosen.connect(self.select_region)
        self.view.region_toggled.connect(lambda identifier: self.select_region(identifier, toggle=True))
        self.view.prepare_gesture.connect(self.finish_editing)
        self.view.move_started.connect(self._begin_move)
        self.view.move_previewed.connect(self._preview_move)
        self.view.move_finished.connect(self._commit_move)
        self.view.resize_started.connect(self._begin_region_resize)
        self.view.resize_previewed.connect(self._preview_region_resize)
        self.view.resize_finished.connect(self._commit_region_resize)
        self.view.gesture_cancelled.connect(self._cancel_gesture)
        self.view.marquee_started.connect(self._begin_marquee)
        self.view.marquee_previewed.connect(self._preview_marquee)
        self.view.marquee_finished.connect(self._finish_marquee)
        self.view.insertion_requested.connect(self.place_insertion)
        self.view.first_key.connect(self._first_key)
        self.view.text_committed.connect(self._text_committed)
        self.view.escape_requested.connect(self._escape)
        self.view.viewport_changed.connect(self._position_editor)
        self.editor.state_changed.connect(self._editor_changed)
        self.editor.finished.connect(self.finish_editing)
        self.editor.undo_action.changed.connect(self._sync_history_actions)
        self.editor.redo_action.changed.connect(self._sync_history_actions)
        self._clipboard_connection = QApplication.clipboard().dataChanged.connect(self._sync_context)
        self.editor.unit_catalog_requested.connect(self._unit_catalog)
        self.editor.command_issue_changed.connect(
            lambda issue: self.statusBar().showMessage(issue.message if issue else "Редактирование формулы"))
        self.calculation_status = QLabel("Не вычислено")
        self.statusBar().addPermanentWidget(self.calculation_status)
        self.calculation.changed.connect(self._calculation_changed)
        self.view.results_applied.connect(self._calculation_status_changed)
        self.view.results_applied.connect(self._prune_plot_pins, Qt.ConnectionType.QueuedConnection)
        self._default_state = self.saveState(LAYOUT_VERSION)
        self._default_geometry = self.saveGeometry()
        valid, theme = self.interface_settings.restore(self)
        if not valid:
            self.restoreGeometry(self._default_geometry)
            self.reset_layout()
        self.set_theme(theme)
        self.statusBar().showMessage(
            "Щёлкните по листу и начните ввод. Ctrl+колесо: масштаб · средняя кнопка: перемещение."
            if valid else "Настройки интерфейса повреждены или несовместимы: восстановлено стандартное расположение.")
        ensure_accessible(self)
        QApplication.instance().installEventFilter(self)
        self._restore_timer = QTimer(self)
        self._restore_timer.setSingleShot(True)
        self._restore_timer.timeout.connect(self._after_restore)
        self._restore_timer.start(0)
        enabled = (self.interface_settings.store.value('application/calculation/automatic', True, type=bool)
                   if automatic is None else automatic)
        self.automatic_action.setChecked(enabled)
        self.calculation.set_automatic(enabled)
        self.files.title_changed()

    def _after_restore(self) -> None:
        if self._closing:
            return
        ensure_accessible(self)
        self.view.home()

    def _action(self, key: str, label: str, callback, shortcut=None) -> QAction:
        action = QAction(label, self)
        action.setObjectName(f"action.{key}")
        action.triggered.connect(callback)
        if shortcut is not None:
            action.setShortcut(shortcut)
        return action

    def _build_actions(self) -> None:
        file_menu = self.menus["Файл"]
        self.new_document_action = self._action('new_document', 'Создать', self.files.new,
                                                QKeySequence.StandardKey.New)
        self.open_document_action = self._action("open_document", "Открыть…", lambda: self.files.open(),
                                                 QKeySequence.StandardKey.Open)
        self.open_in_new_window_action = self._action(
            "open_in_new_window", "Открыть в новом окне…", lambda: self.files.open(new_window=True),
        )
        self.save_document_action = self._action("save_document", "Сохранить", lambda: self.files.save(),
                                                 QKeySequence.StandardKey.Save)
        self.save_as_action = self._action("save_as", "Сохранить как…", lambda: self.files.save(as_new=True),
                                          QKeySequence.StandardKey.SaveAs)
        self.print_preview_action = self._action("print_preview", "Предварительный просмотр…", self.files.preview_print)
        self.export_pdf_action = self._action("export_pdf", "Экспорт в PDF…", self.files.export_pdf)
        self.print_action = self._action("print", "Печать…", self.files.print_document, QKeySequence.StandardKey.Print)
        file_menu.addActions([self.new_document_action, self.open_document_action, self.open_in_new_window_action,
                              self.save_document_action, self.save_as_action,
                              self.print_preview_action, self.export_pdf_action, self.print_action])
        self.recent_menu = file_menu.addMenu("Недавние документы")
        self.recent_menu.setToolTipsVisible(True)
        self.recent_menu.aboutToShow.connect(self.files.update_recent_menu)
        self.files.update_recent_menu()
        file_menu.addAction(self._action("recover_document", "Восстановить документ…", self.files.recovery.offer))
        self.menus["Настройки"].addAction(self._action("autosave", "Автосохранение…", self.files.recovery.show_settings))
        self.plot_antialias_action = self._action("plot_antialias", "Сглаживание графиков", self._set_plot_antialias)
        self.plot_antialias_action.setCheckable(True)
        self.plot_antialias_action.setChecked(self.view.plot_antialias)
        self.menus["Настройки"].addAction(self.plot_antialias_action)
        for action, icon, tip in (
            (self.new_document_action, QStyle.StandardPixmap.SP_FileIcon, "Создать расчётный лист"),
            (self.open_document_action, QStyle.StandardPixmap.SP_DialogOpenButton, "Открыть документ Equaxis"),
            (self.save_document_action, QStyle.StandardPixmap.SP_DialogSaveButton, "Сохранить текущий документ"),
        ):
            action.setIcon(self.style().standardIcon(icon))
            action.setToolTip(tip)
        file_menu.addSeparator()
        self.exit_action = self._action("exit", "Выход", self.close, QKeySequence.StandardKey.Quit)
        shortcuts = self.exit_action.shortcuts()
        if QKeySequence("Alt+F4") not in shortcuts:
            self.exit_action.setShortcuts([*shortcuts, QKeySequence("Alt+F4")])
        file_menu.addAction(self.exit_action)
        self.new_math_action = self._action("new_math", "Математическая область", self.new_math_region, "Ctrl+Alt+M")
        self.menus["Вставка"].addAction(self.new_math_action)
        self.new_text_action = self._action('new_text','Текстовая область',self.new_text_region,'Ctrl+T')
        self.menus['Вставка'].addAction(self.new_text_action)
        self.new_plot_action = self._action("new_plot", "Вставить график", self.new_plot_region, "Ctrl+Shift+G")
        self.menus["Вставка"].addAction(self.new_plot_action)
        self.new_image_action = self._action("new_image", "Изображение…", self.new_image_region)
        self.menus["Вставка"].addAction(self.new_image_action)
        self.text_defaults_action = self._action('text_defaults','Общий стиль текста документа…',self._text_defaults)
        self.text_background_action = self._action('text_background','Фон текстовой области…',self._text_background)
        self.text_transparent_action = self._action('text_transparent','Прозрачный фон текста',lambda:self.set_text_background(None))
        self.text_whole_style_action = self._action('text_whole_style','Применить общий стиль ко всему выбранному тексту',self._whole_text_style)
        self.menus['Настройки'].addAction(self.text_defaults_action)
        self.application_settings_action = self._action(
            "application_settings", "Настройки программы…", self._application_settings,
        )
        self.menus["Настройки"].addAction(self.application_settings_action)
        self.finish_action = self._action("finish_editing", "Завершить редактирование (Esc)", self.finish_editing)
        self.cancel_edit_action = self._action("cancel_editing", "Отменить текущий сеанс редактирования", self.cancel_editing)
        self.paste_action = self._action("paste", "Вставить", self.paste, QKeySequence.StandardKey.Paste)
        self.copy_action = self._action("copy", "Копировать формулу", self.copy, QKeySequence.StandardKey.Copy)
        self.copy_result_action = self._action('copy_result', 'Копировать результат',
            lambda: self.copy_results(ResultCopyMode.RESULT))
        self.copy_formula_result_action = self._action('copy_formula_result', 'Копировать формулу с результатом',
            lambda: self.copy_results(ResultCopyMode.FORMULA_RESULT))
        self.copy_number_action = self._action('copy_number', 'Копировать числовое значение без единицы',
            lambda: self.copy_results(ResultCopyMode.NUMBER))
        self.copy_polynomial_action = self._action('copy_polynomial', 'Полином без O(…)',
            lambda: self.copy_results(ResultCopyMode.POLYNOMIAL))
        self.result_copy_actions = (self.copy_result_action, self.copy_formula_result_action,
                                    self.copy_number_action, self.copy_polynomial_action)
        self.editor.context_menu_requested.connect(self._editor_formula_context_menu)
        self.cut_action = self._action("cut", "Вырезать", self.cut, QKeySequence.StandardKey.Cut)
        self.undo_action = self._action("undo", "Отменить", self.undo, QKeySequence.StandardKey.Undo)
        self.redo_action = self._action("redo", "Повторить", self.redo)
        self.redo_action.setShortcuts([QKeySequence("Ctrl+Y"), QKeySequence("Ctrl+Shift+Z")])
        self.select_all_action = self._action("select_all", "Выделить всё", self.select_all, QKeySequence.StandardKey.SelectAll)
        self.delete_action = self._action("delete_regions", "Удалить области", self.delete_selected, "Delete")
        self.edit_region_action = self._action("edit_region", "Редактировать область", self._edit_selected)
        self.menus["Правка"].addActions([self.undo_action, self.redo_action,
                                       self.copy_action, *self.result_copy_actions, self.cut_action, self.paste_action,
                                       self.select_all_action, self.delete_action, self.finish_action, self.cancel_edit_action])
        self.menus['Правка'].addActions([self.text_background_action,self.text_transparent_action,self.text_whole_style_action])
        self.home_action = self._action("home", "К началу листа", self.view.home)
        self.reset_action = self._action("reset_layout", "Стандартное расположение панелей", self.reset_layout)
        self.recalculate_action = self._action("recalculate", "Пересчитать весь лист", self.recalculate, "F9")
        self.stop_calculation_action = self._action("stop_calculation", "Остановить вычисление", self.calculation.cancel)
        self.automatic_action = self._action('automatic_calculation', 'Автоматический пересчёт', self._set_automatic)
        self.automatic_action.setCheckable(True)
        self.calculation_settings_action = self._action("calculation_settings", "Настройки вычисления…", self._calculation_settings)
        self.acceleration_action = self._action("allow_acceleration", "Разрешить ускоренные вычислители", self._set_acceleration_allowed)
        self.acceleration_action.setCheckable(True)
        self.acceleration_action.setChecked(self.calculation.acceleration_allowed)
        self.menus["Настройки"].addAction(self.acceleration_action)
        self.reset_calculation_defaults_action = self._action(
            "reset_calculation_defaults", "Восстановить заводские настройки новых документов",
            self._reset_calculation_defaults,
        )
        self.menus["Настройки"].addAction(self.reset_calculation_defaults_action)
        self.result_display_action = self._action("result_display", "Представление результата…", self._result_display)
        self.document_display_action = self._action('document_display','Общее представление документа…',self._document_display)
        self.result_unit_action = self._action("result_unit", "Единица результата…", self._result_unit_catalog)
        self.reset_cell_units_action = self._action(
            "reset_cell_units", "Сбросить единицы всех элементов", self._reset_result_cell_units,
        )
        self.menus["Вычисления"].addActions([self.automatic_action, self.recalculate_action, self.stop_calculation_action,
            self.calculation_settings_action, self.result_display_action, self.result_unit_action, self.reset_cell_units_action])
        self.menus['Вычисления'].addAction(self.document_display_action)
        self.order_action = self._action("calculation_order", "Показать порядок вычислений", self.view.set_order_visible)
        self.order_action.setCheckable(True)
        self.menus["Вид"].addAction(self.order_action)
        self.menus["Справка"].addActions([
            self._action("help", "Руководство пользователя", lambda: self._show_help(), "F1"),
            self._action("help_functions", "Математические функции", lambda: self._show_help(FUNCTIONS)),
            self._action("help_shortcuts", "Горячие клавиши", lambda: self._show_help(SHORTCUTS)),
            self._action("help_examples", "Примеры расчётов…", self._show_examples),
            self._action("help_changelog", "История изменений", lambda: self._show_help(CHANGELOG)),
            self._action("help_licenses", "Лицензии", lambda: self._show_help(LICENSES)),
            self._action("about", "О программе", self._show_about),
        ])

    def _show_help(self, key: str = HOME) -> None:
        from .help_window import show_help

        show_help(self, key)

    def _show_examples(self) -> None:
        from .help_window import show_examples

        show_examples(self)

    def _show_about(self) -> None:
        from .help_window import show_about

        show_about(self)

    def _build_panels(self) -> None:
        groups = {
            "arithmetic": ("Арифметика", [(Command.FRACTION, "a/b"), (Command.POWER, "xⁿ"),
                (Command.SQUARE_ROOT, "√"), (Command.OPEN, "( )"), (Command.ASSIGN, ":="),
                (Command.NAME_SUBSCRIPT,'aᵢ'), (Command.INDEX_OPEN,'A[i]'), (Command.COMMA,','), (Command.INDEX_CLOSE,']'),
                (Command.RESULT, '='), (Command.RANGE, 'a..b')]),
            "functions": ("Математические функции", [
                (Command.ROOT, "ⁿ√"), (Command.FACTORIAL, "n!"), (Command.VECTORIZE, VECTORIZATION),
            ]),
            "logic": ("Логические операции", [(Command.EQUAL, "=="), (Command.LESS, "<"),
                (Command.GREATER, ">"), (Command.NOT_EQUAL, "!="), (Command.LESS_EQUAL, "≤"), (Command.GREATER_EQUAL, "≥"),
                (Command.AND, "and"), (Command.OR, "or"), (Command.XOR, "xor"), (Command.NOT, "not"),
                (Command.TRUE, "true"), (Command.FALSE, "false")]),
        }
        self.toolbars["main"] = toolbar(self, "main", "Основная панель", [
            self.new_document_action, self.open_document_action, self.save_document_action,
            self.undo_action, self.redo_action])
        self.toolbars["plot"] = toolbar(self, "plot", "Графики", [self.new_plot_action])
        self.toolbars["calculation"] = toolbar(self, "calculation", "Вычисления", [
            self.recalculate_action, self.stop_calculation_action, self.automatic_action])
        self.computation_mode = computation_mode_combo()
        self.computation_mode.activated.connect(self._select_computation_mode)
        self.toolbars["calculation"].addWidget(self.computation_mode)
        self.addToolBarBreak()
        insert_menu = self.menus["Вставка"]
        self.insert_menus = []
        for key, (title, commands) in groups.items():
            actions = [self.math.command(command, label) for command, label in commands]
            for command,action in zip((command for command,_ in commands),actions):
                if command == Command.RESULT:
                    action.setText("Численное вычисление\tShift+Enter")
                    action.setIconText("=")
                    action.setToolTip("Численное вычисление · Shift+Enter")
                if command in (Command.NAME_SUBSCRIPT,Command.INDEX_OPEN,Command.INDEX_CLOSE,Command.COMMA):
                    action.setToolTip(('Нижний индекс имени' if command==Command.NAME_SUBSCRIPT else 'Вычисляемый индекс матрицы')+f' · {command.value}')
            self.toolbars[key] = toolbar(self, key, title, actions)
            menu = insert_menu.addMenu(title)
            menu.addActions(actions)
            if key == "functions":
                strict = self.math.actions[Command.VECTORIZE.name.lower()]
                gaps = self.math.command(Command.VECTORIZE_UNDEFINED, VECTORIZATION_WITH_GAPS)
                configure_vectorization_button(self.toolbars[key].widgetForAction(strict), strict, gaps)
                menu.addAction(gaps)
                self._build_transformation_calls(menu)
                self._build_solver_tools(menu)
            self.insert_menus.append(menu)
        matrix = self.math.add("matrix", "Матрица…", self.editor.insert_matrix_dialog)
        self.toolbars["matrices"] = toolbar(self, "matrices", "Матрицы", [matrix])
        insert_menu.addAction(matrix)
        self.addToolBarBreak()
        self._build_symbolic_tools(insert_menu)
        self._build_calculus_tools(insert_menu)
        self.navigation = WorksheetControls(self)
        self.toolbars["navigation"] = toolbar(self, "navigation", "Навигация по листу", self.navigation.actions)
        self.toolbars["navigation"].addWidget(self.navigation.percent)
        self.favorite_units=load_favorites(self.interface_settings.store)
        self.favorite_actions=[]
        units=[]
        self._unit_menu=insert_menu.addMenu('Физические единицы')
        self._rebuild_favorite_actions()
        units.extend(self.favorite_actions)
        units.append(self.math.add('unit_empty','Пустая единица { }',lambda:self.editor.insert_unit()))
        units[-1].setToolTip('Вставить пустую область единицы · {')
        units.append(self.math.add("unit_catalog", "Каталог…", self._unit_catalog))
        units[-1].setShortcut(QKeySequence('Ctrl+U'))
        units[-1].setToolTip('Каталог физических единиц · Ctrl+U')
        units.append(self.math.add("unit_convert", "Преобразовать to()", lambda: self.editor.insert_unit(convert=True)))
        units.append(self.math.add("unit_declare", "Объявить единицу", self.editor.declare_unit))
        units.append(self._action('unit_favorites','Избранное…',self._favorites_dialog))
        self._unit_fixed_actions=units[len(self.favorite_actions):]
        self.docks["units"] = dock(self, "units", "Физические единицы", action_grid(units))
        self._unit_menu.addActions(units)
        constants = ConstantsPanel(
            self.math, self.editor.insert_constant, insert_menu.addMenu("Константы"),
        )
        constants_dock = self.docks["constants"] = dock(self, "constants", "Константы", constants)
        self.tabifyDockWidget(self.docks["units"], constants_dock)
        greek_menu = insert_menu.addMenu("Греческий алфавит")
        self.docks["greek"] = dock(self, "greek", "Греческий алфавит",
                                   greek_panel(self.math, self._text_committed, greek_menu))
        self.tabifyDockWidget(self.docks["units"], self.docks["greek"])
        self.docks["units"].raise_()
        constants_dock.visibilityChanged.connect(constants.populate)
        constants_dock.topLevelChanged.connect(lambda floating: constants.populate(
            floating and constants_dock.isVisible()))
        self.resizeDocks([self.docks["units"]], [330], Qt.Orientation.Horizontal)
        view_menu = self.menus["Вид"]
        for panel in (*self.toolbars.values(), *self.docks.values()):
            view_menu.addAction(panel.toggleViewAction())
        view_menu.addSeparator()
        view_menu.addActions([self.home_action, self.reset_action])
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._context_menu)
        self._sync_context()

    def _build_symbolic_tools(self, insert_menu) -> None:
        title = "Символьная математика"
        arrow = self.math.add("symbolic_result", "Символьное вычисление\tCtrl+Enter", self.editor.set_symbolic_operator)
        arrow.setIconText("→")
        arrow.setToolTip("Символьное вычисление · выражение ->\n"
                         "Кнопка убирает преобразование над стрелкой. Ctrl+Enter сохраняет его.")
        actions = [arrow]
        for name, operation in SYMBOLIC_TRANSFORMATIONS.items():
            action = self.math.add(name, name, lambda identifier=name: self.editor.set_symbolic_operator(identifier))
            arguments = operation.parameters[1:]
            suffix = f"({', '.join(arguments)})" if arguments else ""
            syntax = f"выражение -> {name}{suffix}"
            if name in SERIES_TRANSFORMATIONS:
                action.setToolTip(self._series_tooltip(name, syntax))
            else:
                action.setToolTip(f"{operation.title}\n{syntax}\nДля матриц применяется к каждому элементу.\n{TRANSFORMATION_NOTICE}")
            actions.append(action)
        self.toolbars["symbolic"] = toolbar(self, "symbolic", title, actions)
        group = insert_menu.addMenu(title)
        group.setToolTipsVisible(True)
        group.addActions(actions)
        self.insert_menus.append(group)

    @staticmethod
    def _series_tooltip(name: str, syntax: str) -> str:
        return (f"{SYMBOLIC_TRANSFORMATIONS[name].title}\n{syntax}\n"
                "Центр — конечная вещественная точка. Центр 0 задаёт разложение Маклорена.\n"
                f"Порядок — максимальная степень от 0 до {MAX_TAYLOR_ORDER} включительно.\n" + SERIES_NOTICE)

    def _build_solver_tools(self, menu) -> None:
        solve = self.math.add("solve", "solve()", self._insert_solve)
        solve.setIconText("solve")
        solve.setToolTip("Символьное решение уравнения\nsolve(уравнение ==, переменная[, real или complex])\n"
                         "solve(вектор уравнений, вектор неизвестных[, real или complex])\n"
                         "Векторы вставляются обычными командами матрицы.\n"
                         "Укажите единицу размерной неизвестной, например I{A}.\n"
                         "По умолчанию используются действительные числа.")
        literal = self.math.add(Command.SOLVE_SYMBOLIC.value, "solve · буквенное",
                                lambda: self._insert_solver(Command.SOLVE_SYMBOLIC))
        literal.setToolTip("Буквенное решение без подстановки переменных\n"
                           "solve(уравнение ==, переменная, symbolic[, real или complex]) →")
        actions = [solve, literal]
        for command, label, description, syntax in (
            (Command.NSOLVE_INITIAL, "nsolve · x₀", "Численное решение по начальному приближению",
             "nsolve(уравнение ==, переменная, приближение)\n"
             "nsolve(вектор уравнений, вектор неизвестных, вектор приближений)\n"
             "Для системы вставьте векторы одинаковой длины. Результат — один приближённый столбец.\n"
             "Размерность неизвестной задаёт аннотация I{A} или начальное приближение."),
            (Command.NSOLVE_INTERVAL, "nsolve · [a,b]", "Численное решение в интервале",
             "nsolve(уравнение ==, переменная, нижняя, верхняя)\n"
             "Для размерной неизвестной укажите обе границы в совместимых единицах."),
        ):
            action = self.math.add(command.value, label, lambda selected=command: self._insert_solver(selected))
            action.setToolTip(f"{description}\n{syntax}")
            actions.append(action)
        bar = self.toolbars["functions"]
        bar.addAction(solve)
        configure_action_menu(bar, actions)
        menu.addActions(actions)

    def _build_calculus_tools(self, insert_menu) -> None:
        title = "Математический анализ"
        templates = (
            ("diff", False, "d/dx", "Обычная производная", "diff(expr,x)"),
            ("diff", True, "dⁿ/dxⁿ", "Производная высшего порядка", "diff(expr,x,n)"),
            ("partial", False, "∂/∂x", "Частная производная", "partial(expr,x)"),
            ("partial", True, "∂ⁿ/∂xⁿ", "Частная производная высшего порядка", "partial(expr,x,n)"),
            ("diffat", False, "d/dx│ₓ₌ₐ", "Производная в точке", "diffat(expr,x,value)"),
            ("diffat", True, "dⁿ/dxⁿ│ₓ₌ₐ", "Производная высшего порядка в точке", "diffat(expr,x,value,n)"),
        )
        derivative_actions = []
        derivative_labels = {}
        notation_font = formula_font()
        for notation, higher, label, name, syntax in templates:
            key = f"{notation}_higher" if higher else notation
            action = self.math.add(key, label, lambda kind=notation, order=higher: self._insert_derivative(kind, higher=order))
            action.setToolTip(f"{name}\nВставить шаблон с редактируемыми аргументами\n{syntax}")
            derivative_actions.append(action)
            derivative_labels[label] = partial(layout_calculus_operator, notation, higher, notation_font)
        indefinite = self.math.add("integrate", "∫", lambda: self._insert_integral(definite=False))
        indefinite.setToolTip("Неопределённый интеграл\nintegrate(expr,x)\n"
                              "Возвращает одну первообразную. Общее семейство отличается на произвольную постоянную.")
        definite = self.math.add("integrate_definite", "∫ₐᵇ", lambda: self._insert_integral(definite=True))
        definite.setToolTip("Определённый интеграл\nВычислить интеграл от a до b\nintegrate(expr,x,a,b)")
        infinity = self.math.add("integral_infinity", "∞", self.editor.insert_infinite_bound)
        infinity.setToolTip("Вставить бесконечность в точку стремления или границу\n"
                            "infinity или -infinity после знака минус там, где он допустим")
        limit_actions = []
        for key, direction, label, name, syntax in (
            ("lim", None, "lim", "Двусторонний предел", "lim(expr,x,a)"),
            ("lim_left", "left", "lim⁻", "Левосторонний предел", "lim(expr,x,a,left)"),
            ("lim_right", "right", "lim⁺", "Правосторонний предел", "lim(expr,x,a,right)"),
        ):
            action = self.math.add(key, label, lambda side=direction: self._insert_limit(side))
            tip = f"{name}\n{syntax}"
            if direction is None:
                tip += "\nВведите + или − после точки стремления и нажмите Tab для задания одностороннего предела"
            action.setToolTip(tip)
            limit_actions.append(action)
        sum_action = self.math.add("sum_range", "∑", lambda: self._insert_discrete_range("sum_range"))
        sum_action.setToolTip("Сумма по целым индексам\nsum_range(expr,k,a,b)\nОбе границы включены.")
        product_action = self.math.add("prod_range", "∏", lambda: self._insert_discrete_range("prod_range"))
        product_action.setToolTip("Произведение по целым индексам\nprod_range(expr,k,a,b)\nОбе границы включены.")
        integral_actions = (indefinite, definite)
        integral_labels = {
            action.text(): partial(layout_calculus_operator, "integrate", extended, notation_font)
            for action, extended in zip(integral_actions, (False, True), strict=True)
        }
        actions = [derivative_actions[0], indefinite, limit_actions[0], sum_action, product_action, infinity]
        bar = self.toolbars["calculus"] = toolbar(self, "calculus", title, actions)
        configure_action_menu(bar, derivative_actions, labels=derivative_labels)
        configure_action_menu(bar, integral_actions, labels=integral_labels)
        configure_action_menu(bar, limit_actions)
        group = insert_menu.addMenu(title)
        group.setToolTipsVisible(True)
        group.addActions([*derivative_actions, *integral_actions, *limit_actions, sum_action, product_action, infinity])
        self.insert_menus.append(group)

    def _insert_derivative(self, notation: DerivativeNotation, *, higher: bool) -> None:
        if self._prepare_calculus_insertion():
            self.editor.insert_derivative(notation, higher=higher)

    def _insert_integral(self, *, definite: bool) -> None:
        if self._prepare_calculus_insertion():
            self.editor.insert_integral(definite=definite)

    def _insert_limit(self, direction: LimitDirection | None) -> None:
        existing = self.active_region_id is not None and limit_address(self.editor.state) is not None
        if existing or self._prepare_calculus_insertion():
            self.editor.insert_limit(direction)

    def _insert_discrete_range(self, notation: DiscreteNotation) -> None:
        if self._prepare_calculus_insertion():
            self.editor.insert_discrete_range(notation)

    def _build_transformation_calls(self, menu) -> None:
        menu.setToolTipsVisible(True)
        for name, operation in SYMBOLIC_TRANSFORMATIONS.items():
            if name == "series":
                continue
            action = self.math.add(f"{name}_call", f"{name}(…)",
                                   lambda identifier=name: self._insert_transformation_call(identifier))
            syntax = f"{name}({', '.join(operation.parameters)})"
            action.setToolTip(self._series_tooltip(name, syntax) if name == "taylor" else f"{operation.title}\n{syntax}")
            if name == "taylor":
                self.toolbars["functions"].addAction(action)
            menu.addAction(action)

    def _insert_transformation_call(self, identifier: str) -> None:
        if self._prepare_calculus_insertion():
            self.editor.insert_transformation_call(identifier)

    def _insert_solve(self) -> None:
        self._insert_solver(Command.SOLVE)

    def _insert_solver(self, command: Command) -> None:
        if self._prepare_calculus_insertion(allow_selection=False):
            self.editor.run_command(command)

    def _prepare_calculus_insertion(self, *, allow_selection: bool = True) -> bool:
        state = self.editor.state
        use_current = (allow_selection if state.selected is not None
                       else isinstance(get_at(state.tree, state.cursor.address), Placeholder))
        if not use_current:
            item = self.view.items_by_id[self.active_region_id]
            position = self.document.region(self.active_region_id).position
            below = min(MAX_COORDINATE_MM, item.sceneBoundingRect().bottom() + self.document.row_height_mm)
            self.place_insertion(Position(position.x_mm, below))
            return self._ensure_editor()
        return True

    def _rebuild_favorite_actions(self):
        for action in self.favorite_actions:
            self._unit_menu.removeAction(action)
            self.math.actions.pop(action.objectName().removeprefix('action.'),None)
            action.deleteLater()
        self.favorite_actions=[self.math.add(f'unit.{unit}',SI_REGISTRY.symbol_for(unit),lambda unit=unit:self.editor.insert_unit(unit))
                               for unit in self.favorite_units]
        for action,unit in zip(self.favorite_actions,self.favorite_units):
            action.setToolTip(f'Вставить {unit} · избранная единица')

    def add_favorite(self,source):
        if source in self.favorite_units:
            return
        try:
            self.set_favorites((*self.favorite_units,source))
        except (ValueError,EngineError) as error:
            self.statusBar().showMessage(str(error))

    def set_favorites(self,values):
        self.favorite_units=save_favorites(self.interface_settings.store,values)
        self._rebuild_favorite_actions()
        self._unit_menu.clear()
        actions=[*self.favorite_actions,*self._unit_fixed_actions]
        self._unit_menu.addActions(actions)
        old=self.docks['units'].widget()
        self.docks['units'].setWidget(action_grid(actions))
        if old is not None:
            old.deleteLater()
        self._sync_context()

    def _favorites_dialog(self):
        dialog=FavoritesDialog(self,self.favorite_units)
        if dialog.exec()==QDialog.DialogCode.Accepted:
            self.set_favorites(dialog.values())
        dialog.deleteLater()

    def _context_menu(self, point) -> None:
        self._cancel_gesture()
        if self.editing_text and self.view.itemAt(point) is self.text_proxy:
            self.text_editor.show_menu(self.view.viewport().mapToGlobal(point))
            return
        item = self.view.region_item_at(point)
        select_on_action = isinstance(item, FormulaItem) and item.region.id not in self.session.selected_ids
        if item is not None:
            if not select_on_action and item.region.id not in self.session.selected_ids:
                self.select_region(item.region.id)
        elif self.active_region_id is None:
            scene = self.view.document_point(QPointF(point))
            if abs(scene.x()) <= MAX_COORDINATE_MM and abs(scene.y()) <= MAX_COORDINATE_MM:
                self.place_insertion(Position(scene.x(), scene.y()))
        menu = QMenu(self.view)

        def targeted(callback):
            if select_on_action:
                self.select_region(item.region.id)
            callback()

        def add_actions(container, actions, states=None):
            if not select_on_action:
                container.addActions(actions)
                return
            for action in actions:
                enabled = states.get(action, True) if states is not None else True
                if action is self.copy_polynomial_action and not enabled:
                    continue
                name = action.text()
                if not action.shortcut().isEmpty():
                    name += "\t" + action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
                proxy = container.addAction(action.icon(), name, lambda checked=False, act=action: targeted(act.trigger))
                proxy.setEnabled(enabled)

        if self.session.selected_ids or select_on_action:
            states = None
            if select_on_action:
                identifier = item.region.id
                records = self.calculation.controller.results_for_copy((identifier,))
                record = self.calculation.controller.results.get(identifier)
                states = dict.fromkeys(self.result_copy_actions, has_current_result(records.get(identifier)))
                states[self.copy_polynomial_action] = copyable_symbolic_expression(
                    (identifier,), records, polynomial=True) is not None
                states[self.result_unit_action] = (record is not None and record.phase == ResultPhase.SUCCESS
                                                   and record.presentation is not None
                                                   and record.presentation.dimension is not None)
                states[self.reset_cell_units_action] = bool(item.region.display.cell_units)
            add_actions(menu, [self.edit_region_action, self.copy_action])
            if not isinstance(item, FormulaItem):
                menu.addActions(self.result_copy_actions)
            add_actions(menu, [self.cut_action, self.delete_action])
            if isinstance(item, FormulaItem):
                copy_menu = self._formula_copy_menu(menu, item)
                add_actions(copy_menu, self.result_copy_actions, states)
                calculation = self._formula_calculation_menu(
                    menu, item, lambda: targeted(lambda: self._toggle_math_enabled(item.region.id)))
                add_actions(calculation, [self.result_display_action, self.result_unit_action,
                                          self.reset_cell_units_action], states)
                scene_point = self.view.document_point(QPointF(point))
                address = item.solver_at(scene_point)
                if address is not None:
                    toggle = menu.addAction(SOLVER_LAYOUT_LABEL)
                    toggle.setCheckable(True)
                    toggle.setChecked(get_at(item.region.tree, address).structured_solver)
                    toggle.triggered.connect(lambda: targeted(lambda: self._toggle_solver_layout(item.region.id, address)))
                index = item.result_cell_at(scene_point)
                if index is not None and (cell := item.calculation.presentation.matrix_cell_at(index)) and cell[1]:
                    calculation.addAction("Единица элемента…",
                                          lambda: targeted(lambda: self._result_cell_unit_catalog(item.region.id, index)))
                if item.result_box is not None and item.calculation.presentation.vector_shape is not None:
                    self._add_vector_orientation_menu(calculation, item.region)
            if not select_on_action and any(isinstance(self.document.region(key),TextRegion) for key in self.session.selected_ids):
                menu.addAction(self.text_controls.background_action)
            if isinstance(item, VectorPlotItem):
                from .plot_export import add_plot_output_actions

                add_plot_output_actions(menu, self, item)
                menu.addSeparator()
                menu.addAction("Параметры графика (Enter)", lambda: self.activate_region(item.region.id))
                menu.addAction("Восстановить диапазоны графика (Ctrl+Shift+R)", item.reset_view)
                menu.addAction("Показать всё на графике", lambda: item.reset_view(show_all=True))
                menu.addAction("Снять фиксацию (Esc)", item.clear_pin)
                navigation = menu.addMenu("Масштаб и панорамирование")
                navigation.addAction("Приблизить (+)", lambda: item.zoom_at(item.plot_bounds().center(), 1))
                navigation.addAction("Отдалить (−)", lambda: item.zoom_at(item.plot_bounds().center(), -1))
                for label, x, y in (("Влево (←)", -0.1, 0), ("Вправо (→)", 0.1, 0),
                                    ("Вниз (↓)", 0, -0.1), ("Вверх (↑)", 0, 0.1)):
                    navigation.addAction(label, lambda checked=False, dx=x, dy=y: item.pan_by_fraction(dx, dy))
            menu.addSeparator()
        history = self.session.history
        add_actions(menu, [self.paste_action], {self.paste_action: self.paste_action.isEnabled()})
        insert = self._add_region_menu(menu) if isinstance(item, FormulaItem) else menu
        add_actions(insert, self._region_insert_actions())
        add_actions(menu, [self.select_all_action, self.undo_action, self.redo_action],
                    {self.undo_action: history.can_undo, self.redo_action: history.can_redo})
        if self.active_region_id is not None and not select_on_action:
            menu.addActions([self.finish_action, self.cancel_edit_action])
            for source in self.insert_menus:
                menu.addMenu(source)
        try:
            menu.exec(self.view.viewport().mapToGlobal(point))
        finally:
            menu.deleteLater()

    def _formula_copy_menu(self, menu: QMenu, item: FormulaItem) -> QMenu:
        from .formula_export import add_formula_output_actions

        copy_menu = QMenu("Копировать как", menu)
        menu.addMenu(copy_menu)
        add_formula_output_actions(copy_menu, self, item)
        copy_menu.addSeparator()
        return copy_menu

    def _formula_calculation_menu(self, menu: QMenu, item: FormulaItem, toggle) -> QMenu:
        calculation = QMenu("Вычисление и результат", menu)
        menu.addMenu(calculation)
        calculation.addActions([self.recalculate_action, self.stop_calculation_action])
        calculation.addSeparator()
        label = "Отключить вычисление" if item.region.enabled else "Включить вычисление"
        calculation.addAction(label, toggle)
        return calculation

    def _region_insert_actions(self) -> tuple[QAction, ...]:
        return self.new_math_action, self.new_text_action, self.new_plot_action, self.new_image_action

    def _add_region_menu(self, menu: QMenu) -> QMenu:
        insert = QMenu("Добавить область", menu)
        menu.addMenu(insert)
        return insert

    def _editor_formula_context_menu(self, menu: QMenu) -> None:
        item = self.view.items_by_id.get(self.active_region_id)
        if isinstance(item, FormulaItem):
            self._formula_copy_menu(menu, item).addActions(self.result_copy_actions)
            calculation = self._formula_calculation_menu(menu, item, lambda: self._toggle_math_enabled(item.region.id))
            calculation.addActions([self.result_display_action, self.result_unit_action, self.reset_cell_units_action])
            if item.result_box is not None and item.calculation.presentation.vector_shape is not None:
                self._add_vector_orientation_menu(calculation, item.region)
            self._add_region_menu(menu).addActions(self._region_insert_actions())

    def _add_vector_orientation_menu(self, menu: QMenu, region: MathRegion) -> None:
        submenu = menu.addMenu("Ориентация вектора")
        group = QActionGroup(submenu)
        for orientation, label in (
            (VectorOrientation.BY_SHAPE, "По размерности"),
            (VectorOrientation.VERTICAL, "Вертикально"),
            (VectorOrientation.HORIZONTAL, "Горизонтально"),
        ):
            action = submenu.addAction(label)
            group.addAction(action)
            action.setCheckable(True)
            action.setChecked(orientation == region.display.vector_orientation)
            action.triggered.connect(
                lambda checked=False, value=orientation: self._set_vector_orientation(region.id, value)
            )

    def _set_vector_orientation(self, identifier: str, orientation: VectorOrientation) -> None:
        self.finish_editing()
        display = self.document.region(identifier).display
        self.set_region_display(identifier, replace(display, vector_orientation=orientation))

    def _toggle_math_enabled(self, identifier: str) -> None:
        self.finish_editing()
        region = self.document.region(identifier)
        self.session.set_math_enabled(identifier, not region.enabled)
        self._refresh_document()

    def _set_plot_view_state(self, identifier, state):
        self.finish_editing()
        region = self.document.region(identifier)
        self.session.change_plot(replace(region, view_state=state))
        self._refresh_document()

    def _prune_plot_pins(self):
        missing = {key for key, item in self.view.items_by_id.items()
                   if isinstance(item, VectorPlotItem) and item.missing_pin}
        if self.session.prune_plot_pins(missing):
            self._refresh_document()

    def _toggle_solver_layout(self, identifier, address) -> None:
        if self.active_region_id == identifier:
            self.editor.toggle_solver_layout(address)
        else:
            self.finish_editing()
            self.session.toggle_solver_layout(identifier, address)
            self._refresh_document()

    def _set_plot_antialias(self, enabled):
        store = self.interface_settings.store
        store.setValue("application/plot/antialias", enabled)
        store.sync()
        for window in QApplication.topLevelWidgets():
            if isinstance(window, MainWindow) and window.interface_settings.store.fileName() == store.fileName():
                window.plot_antialias_action.setChecked(enabled)
                window.view.set_plot_antialias(enabled)

    def _build_theme_menu(self) -> None:
        menu = self.menus["Настройки"].addMenu("Тема")
        self.theme_group = QActionGroup(self)
        self.theme_actions = {}
        for key, title in (("system", "Системная"), ("light", "Светлая"), ("dark", "Тёмная")):
            action = self._action(f"theme.{key}", title, lambda checked=False, key=key: self.set_theme(key))
            action.setCheckable(True)
            self.theme_group.addAction(action)
            menu.addAction(action)
            self.theme_actions[key] = action

    def _build_page_actions(self) -> None:
        menu = self.menus["Настройки"].addMenu("Страницы")
        self.page_settings_action = self._action("pages.settings", "Параметры страницы…", self._page_settings)
        self.page_origin_action = self._action("pages.origin", "Начало страниц в точке вставки", self._page_origin)
        self.page_reset_action = self._action("pages.reset_origin", "Сбросить начало страниц к (0, 0)",
                                              lambda: self.set_page_settings(replace(self.document.pages, origin=Position(0, 0))))
        menu.addActions([self.page_settings_action, self.page_origin_action, self.page_reset_action])
        view_menu = self.menus["Вид"].addMenu("Страницы")
        self.page_view_actions = {}
        defaults = PageViewSettings()
        for key, label in (("boundaries", "Границы страниц"), ("margins", "Поля страниц"),
                           ("labels", "Обозначения страниц"), ("warnings", "Предупреждения об оформлении"),
                           ("snap", "Привязка к полям страниц")):
            action = self._action(f"pages.{key}", label, lambda: None)
            action.setCheckable(True)
            action.setChecked(self.interface_settings.store.value(f"application/pages/{key}", getattr(defaults, key), type=bool))
            action.toggled.connect(lambda checked, key=key: self._page_option_toggled(key, checked))
            (menu if key == "snap" else view_menu).addAction(action)
            self.page_view_actions[key] = action
        boundaries = self.page_view_actions["boundaries"]
        boundaries.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon))
        boundaries.setToolTip("Показать или скрыть границы страниц")
        self.page_view_actions["warnings"].setToolTip("Круг — выход за поля, треугольник — пересечение края бумаги")
        self.page_view_actions["snap"].setToolTip("Действует возле видимых полей. Alt временно отключает привязку")
        bar = self.toolbars["navigation"]
        bar.addAction(boundaries)
        button = bar.widgetForAction(boundaries)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._page_options_changed()
        self.page_origin_action.setEnabled(False)
        self.page_reset_action.setEnabled(self.document.pages.origin != Position(0, 0))

    def _page_option_toggled(self, key: str, checked: bool) -> None:
        self.interface_settings.store.setValue(f"application/pages/{key}", checked)
        self._page_options_changed()

    def _page_options_changed(self) -> None:
        options = PageViewSettings(**{key: action.isChecked() for key, action in self.page_view_actions.items()})
        self.view.page_overlay.options = options
        self.view.viewport().update()

    def _page_settings(self) -> None:
        dialog = PageDialog(self, self.document.pages)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.set_page_settings(dialog.value())
        dialog.deleteLater()
        if self.active_region_id is not None:
            self._focus_editor()

    def _page_origin(self) -> None:
        if self.session.insertion is not None:
            point = snap_position(self.session.insertion, self.document.grid, bypass=self.session.bypass_snap)
            self.set_page_settings(replace(self.document.pages, origin=point))

    def set_page_settings(self, pages: PageSettings) -> None:
        self.session.set_pages(pages)
        self.view.set_document(self.document)
        self._sync_context()
        self._notify_change()

    def set_theme(self, theme: str) -> None:
        if theme not in self.theme_actions:
            raise ValueError("Unknown theme")
        self.theme = theme
        palette = theme_palette(theme)
        self.setPalette(palette)
        if getattr(QApplication.instance(), "equaxis_help", None) is not None:
            from .help_window import update_help_theme

            update_help_theme(self, palette)
        if hasattr(self,'text_editor'):
            self.text_editor.setPalette(palette)
        for panel in self.docks.values():
            # Floating docks are top-level windows and stop inheriting the main palette.
            panel.setPalette(palette)
        self.theme_actions[theme].setChecked(True)
        self.text_controls.update_icons()
        set_vectorization_icons(self.math.actions["vectorize"], self.math.actions["vectorize_undefined"],
                                palette.color(QPalette.ColorRole.ButtonText))

    def _focus_editor(self) -> None:
        if self.editing_text:
            self._position_editor()
            if self.text_proxy.scene() is None:
                self.view.scene().addItem(self.text_proxy)
            self.text_proxy.show()
            self.text_proxy.setFocus(Qt.FocusReason.OtherFocusReason)
            self.text_editor.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        if self.active_region_id is not None:
            self._position_editor()
            self.editor.show()
            self.editor.raise_()
            self.editor.setFocus(Qt.FocusReason.OtherFocusReason)

    def _sync_context(self) -> None:
        session = self.session
        self.view.set_context(session.selected_id, session.active_id, session.insertion, session.bypass_snap,
                              selected_ids=session.selected_ids)
        editing = session.active_id is not None
        regions = session.context == CommandContext.REGIONS
        self.copy_action.setText('Копировать текст' if self.editing_text else 'Копировать области' if regions else 'Копировать формулу')
        gesture = session.context == CommandContext.GESTURE
        if hasattr(self, "page_settings_action"):
            self.page_settings_action.setEnabled(not gesture)
            self.page_origin_action.setEnabled(not gesture and session.insertion is not None)
            self.page_reset_action.setEnabled(not gesture and self.document.pages.origin != Position(0, 0))
        self.math.set_enabled(editing and not self.editing_text or session.mode == Interaction.INSERTION)
        self.math.actions["integral_infinity"].setEnabled(editing and not self.editing_text)
        if hasattr(self,'text_controls'):
            self.text_controls.sync()
        try:
            mime = QApplication.clipboard().mimeData()
        except RuntimeError:
            mime = None
        has_regions = mime is not None and mime.hasFormat(REGIONS_MIME)
        has_content = mime is not None and (mime.hasText() or any(mime.hasFormat(kind) for kind in EXPRESSION_MIME_TYPES))
        image_available = mime is not None and not editing and has_image_data(mime)
        self.paste_action.setEnabled(not gesture and (
            editing or session.mode == Interaction.INSERTION or has_regions or has_content or image_available
        ))
        for action in (self.copy_action, self.cut_action):
            action.setEnabled(editing or regions)
        for action in (self.finish_action, self.cancel_edit_action):
            action.setEnabled(editing)
        self.delete_action.setEnabled(regions)
        self.edit_region_action.setEnabled(regions and len(session.selected_ids) == 1
                                           and not isinstance(self.document.region(session.selected_ids[0]), ImageRegion))
        self.select_all_action.setEnabled(not gesture and (editing or bool(self.document.regions)))
        self.navigation.active_action.setEnabled(session.selected_id is not None)
        self.new_math_action.setEnabled(not gesture)
        self.new_text_action.setEnabled(not gesture)
        self.new_plot_action.setEnabled(not gesture)
        self.new_image_action.setEnabled(not gesture)
        text_selected = any(isinstance(self.document.region(key),TextRegion) for key in session.selected_ids)
        for action in (self.text_background_action,self.text_transparent_action,self.text_whole_style_action):
            action.setEnabled(text_selected and not gesture)
        self.setWindowModified(self.session.is_modified)
        self._sync_history_actions()
        self._sync_calculation_actions()

    def _sync_history_actions(self) -> None:
        if not hasattr(self, "undo_action"):
            return
        context = self.session.context
        if self.editing_text:
            self.undo_action.setEnabled(self.text_editor.document().isUndoAvailable())
            self.redo_action.setEnabled(self.text_editor.document().isRedoAvailable())
            self.undo_action.setText('Отменить ввод текста')
            self.redo_action.setText('Повторить ввод текста')
            return
        if context == CommandContext.CONTENT:
            self.undo_action.setEnabled(self.editor.undo_action.isEnabled())
            self.redo_action.setEnabled(self.editor.redo_action.isEnabled())
            self.undo_action.setText("Отменить ввод")
            self.redo_action.setText("Повторить ввод")
        else:
            allowed = context != CommandContext.GESTURE
            history = self.session.history
            self.undo_action.setEnabled(allowed and history.can_undo)
            self.redo_action.setEnabled(allowed and history.can_redo)
            self.undo_action.setText("Отменить" + (": " + history.undo_label if history.can_undo else ""))
            self.redo_action.setText("Повторить" + (": " + history.redo_label if history.can_redo else ""))

    def _notify_change(self) -> None:
        if self._prune_result_cell_units():
            self.view.set_document(self.document)
            self.calculation.synchronize(self.document)
            self._sync_context()
        change = self.session.take_change()
        if change is not None:
            if any(key == "debounce_ms" for key, _ in change.command.before_settings):
                self.calculation.set_debounce_ms(self.session.debounce_ms)
            self.document_changed.emit(change)

    def mark_saved(self) -> None:
        self.session.mark_saved()
        self._sync_context()

    def replace_document(self, document: Worksheet, *, recovered: bool = False,
                         formula_layouts=None, prepared_scene=None) -> None:
        self._cancel_gesture()
        self.finish_editing()
        self.view.reset_gesture()
        grid = replace(self.document.grid, step_mm=document.grid.step_mm)
        self.session = WorksheetSession(replace(document, grid=grid))
        if recovered:
            self.session.mark_recovered()
        self._reset_paste_sequence()
        self.view.replace_scene(self.document, {} if formula_layouts is None else formula_layouts,
                                prepared=prepared_scene)
        self.view.home()
        self.navigation.sync_grid()
        self.calculation.set_debounce_ms(self.session.debounce_ms)
        self.calculation.replace_document(self.document)
        self._sync_context()

    def _refresh_document(self, *, sync_calculation: bool = True) -> None:
        self.view.set_document(self.document)
        self.navigation.sync_grid()
        if sync_calculation:
            self.calculation.synchronize(self.document)
        self._sync_context()
        self._notify_change()

    def place_insertion(self, position: Position, bypass: bool = False) -> None:
        self.finish_editing()
        self.session.place(position, bypass_snap=bypass)
        self._reset_paste_sequence()
        self._sync_context()
        self.statusBar().showMessage("Точка вставки установлена: начните ввод или выберите математический инструмент.")

    def select_region(self, identifier: str, *, toggle: bool = False) -> None:
        self.finish_editing()
        self.session.select(identifier, toggle=toggle)
        self._reset_paste_sequence()
        self._sync_context()

    def activate_region(self, identifier: str, scene_point: QPointF | None = None) -> None:
        if isinstance(self.document.region(identifier), ImageRegion):
            self.select_region(identifier)
            return
        if isinstance(self.document.region(identifier), PlotRegion):
            self.finish_editing()
            region = self.document.region(identifier)
            if (updated := self._plot_parameters(region)) is not None:
                self.session.change_plot(updated)
                self._refresh_document()
            return
        if isinstance(self.document.region(identifier),TextRegion):
            if self.active_region_id != identifier:
                self.finish_editing()
                region = self.session.begin_text(identifier)
                self.text_editor.load_region(region,self.view.items_by_id[identifier].doc)
            self._sync_context()
            self._focus_editor()
            if scene_point is not None:
                origin = self.document.region(identifier).position
                point = (scene_point-QPointF(origin.x_mm,origin.y_mm))/MM_PER_UNIT
                self.text_editor.setTextCursor(self.text_editor.cursorForPosition(point.toPoint()))
            return
        already_active = self.active_region_id == identifier
        if not already_active:
            self.finish_editing()
        try:
            state = self.session.begin(identifier)
        except EngineError:
            self._edit_math_source(identifier)
            return
        original_geometry = None
        if not already_active:
            self._loading_editor = True
            try:
                item = self.view.items_by_id[identifier]
                box = item.box
                self.editor.load_region(state, box, enabled=item.region.enabled)
                if self.editor.box is not box:
                    if scene_point is not None:
                        original_geometry = CursorGeometry(state.tree, box)
                    self.view.update_region(item.region, self.editor.box)
            finally:
                self._loading_editor = False
        self.editor.setEnabled(True)
        self.router.active = self.editor
        self._sync_context()
        self._focus_editor()
        if scene_point is not None:
            region = self.document.region(identifier)
            point = (scene_point - QPointF(region.position.x_mm, region.position.y_mm)) / MM_PER_UNIT
            geometry = original_geometry or self.editor._positions()
            self.editor.set_state(self.editor.state.move(geometry.hit_test(point)))

    def _edit_math_source(self, identifier: str) -> None:
        self.session.select(identifier)
        self._sync_context()
        dialog = SourceDialog(self, self.document.region(identifier).source)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.session.set_math_source(identifier, dialog.source())
            self._refresh_document()
        dialog.deleteLater()
        self.activateWindow()
        self._focus_editor()

    def _ensure_editor(self) -> bool:
        if self.active_region_id is not None:
            return not self.editing_text
        if self.session.mode != Interaction.INSERTION:
            return False
        state = self.session.create()
        identifier = self.session.active_id
        self.view.set_document(self.document)
        self.calculation.synchronize(self.document)
        self._loading_editor = True
        try:
            self.editor.load_region(state, self.view.items_by_id[identifier].box)
        finally:
            self._loading_editor = False
        self.editor.setEnabled(True)
        self.router.active = self.editor
        self._sync_context()
        self._focus_editor()
        return True

    def new_math_region(self) -> None:
        if self.session.mode != Interaction.INSERTION:
            self.finish_editing()
            point = self.view._center()
            self.place_insertion(Position(max(-MAX_COORDINATE_MM, min(MAX_COORDINATE_MM, point.x())),
                                          max(-MAX_COORDINATE_MM, min(MAX_COORDINATE_MM, point.y()))))
        self._ensure_editor()

    def _first_key(self, event) -> None:
        if len(event.text()) > 1:
            self._text_committed(event.text())
            return
        if self._ensure_editor():
            QApplication.sendEvent(self.editor, QKeyEvent(event.type(), event.key(), event.modifiers(),
                                                        event.text(), event.isAutoRepeat(), event.count()))

    def new_text_region(self) -> None:
        if self.session.mode != Interaction.INSERTION:
            self.finish_editing()
            self.place_insertion(self._paste_position())
        region = self.session.create_text()
        self.view.set_document(self.document)
        self.text_editor.load_region(region,self.view.items_by_id[region.id].doc)
        self._sync_context()
        self._focus_editor()

    def new_plot_region(self) -> None:
        self.finish_editing()
        position = snap_position(self.session.insertion or self._paste_position(), self.document.grid,
                                 bypass=self.session.insertion is not None and self.session.bypass_snap)
        if (region := self._plot_parameters(PlotRegion(CurveSeries((PlotCurve("x", "y"),)), position=position))) is not None:
            self.session.insert_regions((region,), "Вставить график")
            self._reset_paste_sequence()
            self._refresh_document()
            self.view.setFocus()

    def new_image_region(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Вставить изображение", "", "Изображения (*.png *.jpg *.jpeg)")
        if path:
            try:
                self._insert_image(read_image_file(Path(path)))
            except (OSError, ValueError) as error:
                self.statusBar().showMessage(str(error))

    def _insert_image(self, image: ImageData) -> None:
        self.finish_editing()
        position = snap_position(self.session.insertion or self._paste_position(), self.document.grid,
                                 bypass=self.session.insertion is not None and self.session.bypass_snap)
        self.session.insert_regions((ImageRegion.at_position(image, position),), "Вставить изображение")
        self._reset_paste_sequence()
        self._refresh_document()
        self.view.setFocus()

    def _plot_parameters(self, region):
        from .plot_dialog import LegacyPlotDialog, PlotDialog

        dialog_type = PlotDialog if isinstance(region.series, NamedSeries) else LegacyPlotDialog
        dialog = dialog_type(self, region)
        try:
            return dialog.value() if dialog.exec() == QDialog.DialogCode.Accepted else None
        finally:
            dialog.deleteLater()

    def _text_changed(self,region) -> None:
        if not self.editing_text or region.id != self.active_region_id:
            return
        self.session.update_text(region)
        self.view.update_region(region, text_document=self.text_editor.document(), preview=True)
        self.setWindowModified(self.session.is_modified)
        self._text_cursor_moved()

    def _text_cursor_moved(self):
        if (self.editing_text and not self.text_editor.loading and self.text_proxy.scene() is not None
                and self.text_proxy.isVisible() and not self._pasting):
            rect = self.text_proxy.mapRectToScene(QRectF(self.text_editor.cursorRect()))
            self.view.ensureVisible(rect,24,24)

    def _begin_region_resize(self, identifier):
        self.session.begin_resize(identifier)
        self._sync_context()

    def _preview_region_resize(self, width, height, bypass):
        if self.session.mode == Interaction.RESIZING:
            snap = self.view.page_overlay.options.snap_active
            tolerance = display_to_mm(MARGIN_SNAP_PIXELS, self.view.zoom) if snap else 0
            region = self.session.preview_size(width, height, bypass, pages=self.document.pages, margin_tolerance=tolerance)
            self.view.update_region(region, preview=True)

    def _commit_region_resize(self):
        region = self.session.commit_width()
        self._refresh_document(sync_calculation=isinstance(region, PlotRegion))

    def _text_defaults(self):
        dialog = TextDefaultsDialog(self,self.document.text_defaults)
        if dialog.exec()==QDialog.DialogCode.Accepted:
            self.set_text_defaults(dialog.value())
        dialog.deleteLater()

    def set_text_defaults(self, style: TextStyle) -> None:
        self.session.set_settings("Изменить общий стиль текста", text_defaults=style)
        self._refresh_document(sync_calculation=False)

    def _application_settings(self) -> None:
        store = self.interface_settings.store
        dialog = TextDefaultsDialog(self, user_text_defaults(store) or TextStyle(), for_new_documents=True)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            save_user_text_defaults(store, dialog.value())
            if store.status() != QSettings.Status.NoError:
                self.statusBar().showMessage("Не удалось сохранить настройки", 5000)
        dialog.deleteLater()

    def set_text_background(self,color):
        self.finish_editing()
        identifiers = tuple(key for key in self.session.selected_ids if isinstance(self.document.region(key),TextRegion))
        self.session.change_text_regions(identifiers,background=color)
        self._refresh_document(sync_calculation=False)
        self.view.setFocus()

    def _text_background(self):
        backgrounds = {self.document.region(key).background for key in self.session.selected_ids
                       if isinstance(self.document.region(key),TextRegion)}
        current = next(iter(backgrounds)) if len(backgrounds)==1 else None
        color = select_color(QColor(current) if current else self.palette().color(QPalette.ColorRole.Base),
                             self, "Фон текстовой области")
        if color.isValid():
            self.set_text_background(color.name())

    def _whole_text_style(self):
        self.finish_editing()
        before = self.document.regions
        selected = self.document.regions_in_storage_order(self.session.selected_ids)
        regions = tuple(replace(region, style=self.document.text_defaults, paragraphs=tuple(
            replace(paragraph, runs=tuple(TextRun(run.text) for run in paragraph.runs))
            for paragraph in region.paragraphs)) for region in selected if isinstance(region, TextRegion))
        if regions:
            self.document = self.document.replace_regions(regions)
            self.session._record(before, 'Применить общий стиль текста')
        self._refresh_document(sync_calculation=False)

    def _text_committed(self, text: str) -> None:
        if self._ensure_editor():
            for character in text:
                QApplication.sendEvent(self.editor, QKeyEvent(QEvent.Type.KeyPress, 0, Qt.KeyboardModifier.NoModifier, character))

    def paste(self) -> None:
        if self.editing_text:
            self.text_editor.paste()
            return
        try:
            mime = QApplication.clipboard().mimeData()
        except RuntimeError as error:
            self.statusBar().showMessage(str(error))
            return
        if mime is None:
            return
        if self.active_region_id is None and mime.hasFormat(REGIONS_MIME):
            self._paste_regions(mime)
            return
        if (self.active_region_id is None and not mime.hasText()
                and not any(mime.hasFormat(kind) for kind in EXPRESSION_MIME_TYPES) and has_image_data(mime)):
            try:
                self._insert_image(read_image_clipboard(mime))
            except (RuntimeError, ValueError) as error:
                self.statusBar().showMessage(str(error))
            return
        self._pasting = True
        try:
            if self.active_region_id is None and self.session.mode != Interaction.INSERTION:
                self.place_insertion(self._paste_position())
            if self._ensure_editor():
                self.editor._paste()
                self._focus_editor()
        finally:
            self._pasting = False

    def _position_editor(self) -> None:
        if self.editing_text:
            position = self.document.region(self.active_region_id).position
            self.text_proxy.setPos(position.x_mm,position.y_mm)
            return
        if self.active_region_id is not None and hasattr(self, "editor"):
            position = self.document.region(self.active_region_id).position
            self.editor.place_at(self.view.viewportTransform().map(QPointF(position.x_mm, position.y_mm)), self.view.zoom)

    def _editor_changed(self, state) -> None:
        if self._loading_editor or self.active_region_id is None:
            return
        changed = self.session.update(state)
        item = self.view.items_by_id[self.active_region_id]
        region = self.document.region(self.active_region_id) if changed else item.region
        if changed or item.box is not self.editor.box:
            self.view.update_region(region, self.editor.box, preview=True)
            self._position_editor()
        if changed:
            self.calculation.synchronize(self.document)
            self.setWindowModified(self.session.is_modified)
        line = self.editor._positions().line(state.cursor)
        position = region.position
        rect = QRectF(line.p1() * MM_PER_UNIT + QPointF(position.x_mm, position.y_mm),
                      line.p2() * MM_PER_UNIT + QPointF(position.x_mm, position.y_mm)).normalized()
        if not self._pasting:
            self.view.ensureVisible(rect, 24, 24)

    def finish_editing(self) -> None:
        if self.active_region_id is None:
            return
        was_text = self.editing_text
        if was_text:
            self.session.update_text(self.text_editor.region)
        else:
            self.editor.finish_input()
            self.session.update(self.editor.state)
            region = self.document.region(self.active_region_id)
            if self.editor.state.tree != region.tree or (self.editor.box and self.editor.box.unit_aliases == "source"):
                # The serializer can introduce groups around nested expressions.
                self.view.update_region(region, layout_editable(region.tree, formula_font()))
        self._after_editing(was_text, self.session.finish())

    def _after_editing(self, was_text: bool, change: RegionEdit | None = None) -> None:
        self.view.set_document(self.document)
        self._hide_editor()
        if not was_text:
            self.calculation.synchronize(self.document)
        self._sync_context()
        if change is not None:
            self.edit_finished.emit(change)
        self._notify_change()

    def _hide_editor(self) -> None:
        # Restore scene painting before hiding either editor overlay.
        session = self.session
        self.view.set_context(session.selected_id, session.active_id, session.insertion, session.bypass_snap,
                              selected_ids=session.selected_ids)
        self.router.active = None
        self.editor.clear_history()
        self.editor.setEnabled(False)
        self.editor.hide()
        self.text_proxy.hide()
        self.text_proxy.clearFocus()
        if self.text_proxy.scene() is not None:
            self.view.scene().removeItem(self.text_proxy)
        self.text_editor.document().clearUndoRedoStacks()
        self.text_editor.document().setUndoRedoEnabled(False)
        self.text_editor.park()
        self.view.setFocus()

    def cancel_editing(self) -> None:
        was_text = self.editing_text
        self.session.cancel()
        self._after_editing(was_text)

    def _escape(self) -> None:
        if self.session.context == CommandContext.GESTURE:
            self._cancel_gesture()
            return
        self.finish_editing()
        self.session.clear_selection()
        self._reset_paste_sequence()
        self._sync_context()

    def _edit_selected(self) -> None:
        if len(self.session.selected_ids) == 1:
            self.activate_region(self.session.selected_ids[0])

    def select_all(self) -> None:
        if self.editing_text:
            self.text_editor.selectAll()
        elif self.active_region_id is not None:
            self.editor.select_all()
        elif self.session.context != CommandContext.GESTURE:
            self.session.select_all()
            self._reset_paste_sequence()
            self._sync_context()

    def delete_selected(self) -> None:
        self.session.delete_selected()
        self._refresh_document()

    def undo(self) -> None:
        if self.editing_text:
            self.text_editor.undo()
        elif self.active_region_id is not None:
            self.editor.undo()
        else:
            self._step_document_history(forward=False)

    def redo(self) -> None:
        if self.editing_text:
            self.text_editor.redo()
        elif self.active_region_id is not None:
            self.editor.redo()
        else:
            self._step_document_history(forward=True)

    def _step_document_history(self, *, forward: bool) -> None:
        command = self.session.redo_document() if forward else self.session.undo_document()
        if command is None:
            return
        self._refresh_document()
        if not command.before_settings:
            previous = command.before if forward else command.after
            self.view.reveal_history_regions(self.session.selected_ids, previous)

    def _begin_move(self) -> None:
        self.session.begin_move()
        QApplication.instance().installEventFilter(self)
        self._sync_context()

    def _preview_move(self, dx: float, dy: float, bypass: bool) -> None:
        tolerance = display_to_mm(MARGIN_SNAP_PIXELS, self.view.zoom) if self.view.page_overlay.options.snap_active else 0
        self.view.preview_positions(self.session.preview_move(dx, dy, bypass_snap=bypass, margin_tolerance=tolerance))

    def _commit_move(self) -> None:
        self.session.commit_move()
        self._refresh_document()

    def _begin_marquee(self, additive: bool) -> None:
        self.session.begin_marquee(additive=additive)
        self._sync_context()

    def _preview_marquee(self, identifiers) -> None:
        self.session.preview_marquee(identifiers)
        self._sync_context()

    def _finish_marquee(self) -> None:
        self.session.finish_marquee()
        self._reset_paste_sequence()
        self._sync_context()
        self._notify_change()

    def _cancel_gesture(self) -> None:
        if self.session.context == CommandContext.GESTURE:
            self.session.cancel_gesture()
            self.view.set_document(self.document)
            self.view.reset_gesture()
            self._sync_context()
            self._notify_change()

    def copy(self) -> bool:
        if self.editing_text:
            return self.text_editor.copy()
        if self.active_region_id is not None:
            self.editor._copy()
            return True
        if self.session.context != CommandContext.REGIONS:
            return False
        selected = set(self.session.selected_ids)
        regions = ordered_regions(self.document, selected)
        try:
            payload = encode_regions(regions)
            mime = QMimeData()
            mime.setData(REGIONS_MIME, payload)
            mime.setText("\n".join(r.clipboard_text if not isinstance(r, MathRegion)
                                   else r.source if r.draft is None else plain_expression(r.draft) for r in regions))
            if len(regions) == 1 and isinstance(regions[0], ImageRegion):
                image = self.view.items_by_id[regions[0].id].image()
                if not image.isNull():
                    mime.setImageData(image)
            QApplication.clipboard().setMimeData(mime)
            actual = QApplication.clipboard().mimeData()
            if actual is None or not actual.hasFormat(REGIONS_MIME) or bytes(actual.data(REGIONS_MIME)) != payload:
                raise ClipboardError("Не удалось подтвердить запись областей в буфер; данные не удалены")
            return True
        except (ClipboardError, RuntimeError) as error:
            self.statusBar().showMessage(str(error))
            return False

    def _result_copy_ids(self):
        return (self.active_region_id,) if self.active_region_id is not None else self.session.selected_ids

    def _result_copy_records(self):
        return self.calculation.controller.results_for_copy(self._result_copy_ids())

    def copy_results(self, mode: ResultCopyMode) -> bool:
        if self.session.context == CommandContext.GESTURE:
            return False
        try:
            mode = ResultCopyMode(mode)
            identifiers = self._result_copy_ids()
            records = self._result_copy_records()
            text = copy_results_text(self.document, identifiers, records, mode)
            mime = QMimeData()
            mime.setText(text)
            payload = mime_type = None
            if mode == ResultCopyMode.FORMULA_RESULT:
                payload = encode_regions(ordered_regions(self.document, identifiers))
                mime_type = REGIONS_MIME
            elif mode in (ResultCopyMode.RESULT, ResultCopyMode.POLYNOMIAL):
                expression = copyable_symbolic_expression(identifiers, records, polynomial=mode == ResultCopyMode.POLYNOMIAL)
                if expression is not None:
                    payload = encode_tree(from_ast(expression))
                    mime_type = EXPRESSION_MIME
            if mime_type is not None:
                mime.setData(mime_type, payload)
            QApplication.clipboard().setMimeData(mime)
            actual = QApplication.clipboard().mimeData()
            if (actual is None or actual.text() != text or mime_type is not None and
                    (not actual.hasFormat(mime_type) or bytes(actual.data(mime_type)) != payload)):
                raise ClipboardError('Не удалось подтвердить запись результатов в буфер обмена')
            return True
        except (ClipboardError, RuntimeError, ValueError) as error:
            self.statusBar().showMessage(str(error))
            return False

    def cut(self) -> None:
        if self.editing_text:
            self.text_editor.cut()
        elif self.active_region_id is not None:
            self.editor._copy(cut=True)
        elif self.session.context == CommandContext.REGIONS and self.copy():
            self.session.delete_selected("Вырезать области")
            self._refresh_document()

    def _paste_regions(self, mime) -> None:
        try:
            data = mime.data(REGIONS_MIME)
            if data.size() > MAX_BYTES:
                raise ClipboardError("Группа превышает предел буфера 4 МиБ")
            payload = bytes(data)
            fragments = decode_regions(payload)
            digest = sha256(payload).digest()
            if self._paste_digest != digest:
                self._paste_count = 0
                self._paste_anchors.clear()
                self._paste_base = self._paste_position()
                self._paste_digest = digest
            step = max(5.0, self.document.grid.step_mm) if self.document.grid.snap else 5.0
            amount = self._paste_count * step
            candidates = ((amount, amount), (-amount, -amount), (amount, -amount), (-amount, amount))
            inserted = None
            for dx, dy in candidates:
                anchor = Position(max(-MAX_COORDINATE_MM, min(MAX_COORDINATE_MM, self._paste_base.x_mm + dx)),
                                  max(-MAX_COORDINATE_MM, min(MAX_COORDINATE_MM, self._paste_base.y_mm + dy)))
                regions = instantiate_regions(fragments, anchor, self.document.grid,
                                              bypass_snap=self.session.bypass_snap and self.session.insertion is not None)
                point = (min(r.position.x_mm for r in regions), min(r.position.y_mm for r in regions))
                if point not in self._paste_anchors:
                    inserted = regions
                    break
            if inserted is None:
                raise ClipboardError("Нет места для смещения повторной вставки у границы листа")
            self.session.insert_regions(inserted)
            self._paste_anchors.add(point)
            self._paste_count += 1
            self._refresh_document()
            self.view.setFocus()
        except (ClipboardError, ValueError, RuntimeError) as error:
            self.statusBar().showMessage(str(error))

    def _reset_paste_sequence(self) -> None:
        self._paste_digest = self._paste_base = None
        self._paste_count = 0
        self._paste_anchors.clear()

    def _paste_position(self) -> Position:
        if self.session.insertion is not None:
            return self.session.insertion
        if self.session.selected_ids:
            bounds = [self.view.items_by_id[key].sceneBoundingRect() for key in self.session.selected_ids]
            x = max(rect.right() for rect in bounds) + 5
            y = min(self.document.region(key).position.y_mm for key in self.session.selected_ids)
        else:
            point = self.view.document_point(QPointF(24, 24))
            x, y = point.x(), point.y()
        return Position(max(-MAX_COORDINATE_MM, min(MAX_COORDINATE_MM, x)),
                        max(-MAX_COORDINATE_MM, min(MAX_COORDINATE_MM, y)))

    def event(self, event) -> bool:
        if event.type() in (QEvent.Type.WindowDeactivate, QEvent.Type.Hide) and hasattr(self, "session"):
            self._cancel_gesture()
        return super().event(event)

    def eventFilter(self, watched, event) -> bool:
        # Qt's menu bar otherwise consumes Alt release and steals the move focus.
        if (hasattr(self, "session") and self.session.mode in (Interaction.MOVING,Interaction.RESIZING)
                and watched in (self.view, self.view.viewport())
                and event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
                and event.key() == Qt.Key.Key_Alt):
            if event.type() == QEvent.Type.ShortcutOverride:
                event.accept()
            elif event.type() == QEvent.Type.KeyPress:
                self.view.keyPressEvent(event)
            else:
                self.view.keyReleaseEvent(event)
            return True
        return super().eventFilter(watched, event)

    def _unit_catalog(self) -> None:
        if self.active_region_id is None:
            return
        custom, available = self.calculation.controller.catalog_for(self.active_region_id)
        dialog = CatalogDialog(self, "Физические единицы" if available else "Физические единицы — окружение требует F9", unit_catalog(custom))
        dialog.chosen.connect(self.editor.insert_unit)
        dialog.favorite_requested.connect(self.add_favorite)
        dialog.exec()
        dialog.deleteLater()
        self.activateWindow()
        self._focus_editor()
        QTimer.singleShot(0, self, self._focus_editor)

    def _result_identifier(self):
        return self.active_region_id or (self.session.selected_ids[0] if len(self.session.selected_ids) == 1 else None)

    def _sync_calculation_actions(self):
        controller = self.calculation.controller
        gesture = self.session.context == CommandContext.GESTURE
        records = self._result_copy_records()
        can_copy = not gesture and not self.editing_text and any(isinstance(self.document.region(key),TextRegion) or has_current_result(records.get(key)) for key in self._result_copy_ids())
        for action in self.result_copy_actions:
            action.setEnabled(can_copy)
        can_copy_polynomial = can_copy and copyable_symbolic_expression(
            self._result_copy_ids(), records, polynomial=True,
        ) is not None
        self.copy_polynomial_action.setVisible(can_copy_polynomial)
        self.copy_polynomial_action.setEnabled(can_copy_polynomial)
        self.recalculate_action.setEnabled(not gesture)
        self.stop_calculation_action.setEnabled(controller.active is not None or controller.phase == 'waiting')
        identifier = self._result_identifier()
        record = controller.results.get(identifier)
        self.result_display_action.setEnabled(identifier is not None and isinstance(self.document.region(identifier),MathRegion) and not gesture)
        self.result_unit_action.setEnabled(record is not None and record.phase == ResultPhase.SUCCESS
            and record.presentation is not None and record.presentation.dimension is not None)
        region = self.document.region(identifier) if identifier is not None else None
        self.reset_cell_units_action.setEnabled(isinstance(region, MathRegion) and bool(region.display.cell_units)
                                                and not gesture)
        if self.active_region_id is not None and not self.editing_text:
            custom, available = controller.catalog_for(self.active_region_id)
            if self.editor._custom_units != custom:
                self.editor.set_custom_units(custom)
            tip = ("Пользовательские единицы текущей позиции доступны" if available
                   else "Окружение позиции недоступно или устарело; F9 для пересчёта")
            if record is not None and record.current_diagnostic is not None:
                tip = diagnostic_text(record.current_diagnostic, region.source) + "\n" + tip
            if has_current_result(record) and record.presentation.symbolic_notice:
                tip += "\n" + record.presentation.symbolic_notice
            if self.editor.toolTip() != tip and QToolTip.isVisible() and QToolTip.text() == self.editor.toolTip():
                QToolTip.hideText()
            self.editor.setToolTip(tip)
            self.editor.set_diagnostic_address(record.address if record is not None and record.phase == ResultPhase.ERROR else None)

    def _calculation_changed(self):
        controller = self.calculation.controller
        self.view.set_calculations(controller.results, keep_plot_preview=controller.phase in ("waiting", "running"))
        self._calculation_status_changed()
        if self._prune_result_cell_units():
            self._refresh_document()

    def _prune_result_cell_units(self) -> bool:
        if self.session.context in (CommandContext.GESTURE, CommandContext.CONTENT):
            return False
        identifiers = tuple(region.id for region in self.document.math_regions if region.display.cell_units)
        records = self.calculation.controller.results_for_copy(identifiers)
        return self.session.prune_result_cell_units({
            key: set(record.presentation.discarded_cell_units) for key, record in records.items()
            if has_current_result(record) and record.presentation.discarded_cell_units
        })

    def _set_automatic(self, enabled):
        self.interface_settings.store.setValue('application/calculation/automatic', enabled)
        self.calculation.set_automatic(enabled)

    def _select_computation_mode(self, index):
        if self.calculation.acceleration_allowed:
            mode = ComputationMode(self.computation_mode.itemData(index))
            self.set_calculation_settings(replace(self.document.calculation, mode=mode))

    def _set_acceleration_allowed(self, enabled):
        store = self.interface_settings.store
        store.setValue(_ACCELERATION_SETTING, enabled)
        store.sync()
        for window in QApplication.topLevelWidgets():
            if isinstance(window, MainWindow):
                window.acceleration_action.setChecked(enabled)
                window.calculation.set_acceleration_allowed(enabled)

    def _calculation_status_changed(self):
        controller = self.calculation.controller
        labels = {"not_calculated": "Не вычислено", "running": "Вычисление…", "stale": "Нужен пересчёт · F9",
                  "ready": "Вычислено", "failed": "Сбой вычисления", "cancelled": "Вычисление отменено", 'waiting': 'Ожидает пересчёта…'}
        errors = sum(record.phase in (ResultPhase.ERROR, ResultPhase.INCOMPLETE) for record in controller.results.values())
        mode = 'Авто' if self.calculation.automatic else 'Вручную'
        effective = controller.document.calculation.mode
        allowed = self.calculation.acceleration_allowed
        with QSignalBlocker(self.computation_mode):
            self.computation_mode.setCurrentIndex(self.computation_mode.findData(effective.value))
        self.computation_mode.setEnabled(allowed)
        self.computation_mode.setToolTip("Режим вычислений" if allowed else "Ускорение отключено в настройках приложения")
        policy = MODE_LABELS[effective] if allowed else f"{MODE_LABELS[effective]} (ускорение отключено)"
        state = 'Обновление результатов…' if self.view.applying_results else labels[controller.phase]
        self.calculation_status.setText(f'{policy} · {mode} · {state}' + (f" · диагностик: {errors}" if errors else ""))
        if controller.diagnostic is not None:
            self.statusBar().showMessage(controller.diagnostic.message)
        selected = controller.results.get(self._result_identifier())
        if selected is not None and selected.phase == ResultPhase.SUCCESS and selected.current_diagnostic is not None:
            self.statusBar().showMessage(selected.current_diagnostic.message)
        self._sync_calculation_actions()

    def recalculate(self):
        if self.session.context == CommandContext.GESTURE:
            return
        if self.active_region_id is not None and not self.editing_text:
            self.session.update(self.editor.state)
        self.calculation.calculate(self.document)

    def set_calculation_settings(self, settings: CalculationSettings, row_height_mm: float | None = None,
                                 *, debounce_ms: int | None = None) -> None:
        self.session.set_settings("Изменить параметры расчёта", calculation=settings,
            row_height_mm=self.document.row_height_mm if row_height_mm is None else row_height_mm,
            debounce_ms=self.session.debounce_ms if debounce_ms is None else debounce_ms)
        self._refresh_document()

    def _calculation_settings(self):
        dialog = CalculationDialog(self, self.document, self.calculation.debounce_ms,
                                   acceleration_allowed=self.calculation.acceleration_allowed)
        dialog.defaults_requested.connect(lambda value: dialog.show_defaults_saved(self._save_calculation_defaults(value)))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            value = dialog.value()
            self.set_calculation_settings(value.calculation, value.row_height_mm, debounce_ms=value.debounce_ms)
        dialog.deleteLater()

    def set_auto_delay(self, milliseconds: int) -> None:
        self.set_calculation_settings(self.document.calculation, debounce_ms=milliseconds)

    def _save_calculation_defaults(self, preferences: CalculationPreferences) -> bool:
        store = self.interface_settings.store
        save_calculation_defaults(store, preferences)
        return store.status() == QSettings.Status.NoError

    def _reset_calculation_defaults(self) -> None:
        saved = self._save_calculation_defaults(CalculationPreferences())
        message = "Восстановлены заводские настройки для новых документов" if saved else "Не удалось сохранить настройки"
        self.statusBar().showMessage(message, 5000)

    def set_region_display(self, identifier, display):
        self.session.set_region_display(identifier, display)
        self._refresh_document()

    def _result_display(self):
        identifier = self._result_identifier()
        if identifier is None:
            return
        current = self.document.region(identifier).display
        dialog = ResultDisplayDialog(self, self.document.effective_display(self.document.region(identifier)).formatting)
        from PySide6.QtWidgets import QCheckBox
        inherit=QCheckBox('Наследовать общие настройки документа')
        inherit.setChecked(current.inherit)
        dialog.layout().insertRow(0,inherit)
        controls=(dialog.number_format,dialog.decimal_places,dialog.separator,dialog.trim_zeros,dialog.compact,dialog.unit_mode,dialog.auto_prefixes)
        def enable_override():
            for control in controls:
                control.setEnabled(not inherit.isChecked())
            dialog.auto_prefixes.setEnabled(not inherit.isChecked() and dialog.unit_mode.currentData()=='derived')
        inherit.toggled.connect(enable_override)
        enable_override()
        if dialog.exec() == QDialog.DialogCode.Accepted:
            formatting = None if inherit.isChecked() else dialog.value()
            self.set_region_display(identifier, replace(current, formatting=formatting, inherit=inherit.isChecked()))
        dialog.deleteLater()

    def set_document_display(self,display):
        self.session.set_settings("Изменить представление документа", display=display)
        save_user_display_defaults(self.interface_settings.store, display)
        self._refresh_document()

    def _document_display(self):
        dialog=ResultDisplayDialog(self,self.document.display)
        dialog.setWindowTitle('Общее представление документа')
        if dialog.exec()==QDialog.DialogCode.Accepted:
            self.set_document_display(dialog.value())
        dialog.deleteLater()

    def new_document_window(self, *, document: Worksheet | None = None,
                            path: Path | None = None, revision: FileRevision | None = None, formula_layouts=None):
        window = MainWindow(settings=self.interface_settings.store, source_document=self.document,
                            document=document, automatic=self.calculation.automatic, formula_layouts=formula_layouts)
        if path is not None:
            window.files.path, window.files.revision = path, revision
            window.files.title_changed()
        self._document_windows.append(window)
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        window.destroyed.connect(lambda: self._document_windows.remove(window) if window in self._document_windows else None)
        window.show()
        window.activateWindow()
        return window

    def remember_result_unit(self, source: str | None) -> None:
        if source:
            self.recent_result_units = (source, *(previous for previous in self.recent_result_units
                                                  if previous != source))[:32]

    def _result_unit_catalog(self, identifier=None):
        identifier = identifier if isinstance(identifier, str) else self._result_identifier()
        self._show_result_unit_catalog(identifier)

    def _result_cell_unit_catalog(self, identifier: str, index: int):
        self._show_result_unit_catalog(identifier, index)

    def _reset_result_cell_units(self):
        if (identifier := self._result_identifier()) is not None:
            region = self.document.region(identifier)
            if isinstance(region, MathRegion) and region.display.cell_units:
                self.set_region_display(identifier, replace(region.display, cell_units=()))

    def _show_result_unit_catalog(self, identifier, index: int | None = None):
        controller = self.calculation.controller
        record = controller.results_for_copy((identifier,)).get(identifier)
        if not has_current_result(record):
            self.statusBar().showMessage("Для выбора единицы нужен актуальный физический результат; выполните F9")
            return
        result = record.presentation
        current = self.document.region(identifier).display
        registry = catalog_registry(record.catalog)
        position = None
        if index is None:
            dimension, kind = result.dimension, result_unit_kind(result, record.catalog)
            current_source, previous = result_unit_source(result), current.result_unit
            title = "Единица результата"
        else:
            cell = result.matrix_cell_at(index)
            if cell is None or not cell[1]:
                return
            position, current_source = cell
            try:
                dimension, kind = unit_signature(current_source, registry=registry)
            except EngineError as error:
                self.statusBar().showMessage(error.diagnostic.message)
                return
            row, col = position
            previous = next((unit for r, c, unit in current.cell_units if (r, c) == position), None)
            title = f"Единица элемента ({row + 1}, {col + 1})"
        if dimension is None:
            self.statusBar().showMessage("У результата нет доступной общей единицы")
            return
        base_source = base_unit_source(dimension, kind)
        entries = unit_catalog(record.catalog, dimension=dimension, kind=kind, current=current_source,
                               preferred=(previous, *self.recent_result_units), favorites=self.favorite_units)
        dialog = CatalogDialog(self, title, entries, result_source=current_source, base_source=base_source,
                               cell_override=position is not None)

        def choose(source):
            if (self.calculation.controller is not controller
                    or controller.results_for_copy((identifier,)).get(identifier) is not record):
                return
            if position is None:
                updated = replace(current, result_unit=source)
            else:
                if source is not None:
                    try:
                        check_matrix_unit_signature(unit_signature(source, registry=registry), dimension, kind)
                    except EngineError as error:
                        self.statusBar().showMessage(error.diagnostic.message)
                        return
                units = tuple((r, c, unit) for r, c, unit in current.cell_units if (r, c) != position)
                if source is not None:
                    units += ((*position, source),)
                updated = replace(current, cell_units=units)
            self.remember_result_unit(previous)
            self.remember_result_unit(source)
            self.set_region_display(identifier, updated)
        dialog.chosen.connect(choose)
        dialog.reset_requested.connect(lambda: choose(None))
        dialog.base_requested.connect(lambda: choose(base_source))
        dialog.favorite_requested.connect(self.add_favorite)
        dialog.exec()
        dialog.deleteLater()
        self._focus_editor()

    def reset_layout(self) -> None:
        if hasattr(self, "_default_state"):
            self.restoreState(self._default_state, LAYOUT_VERSION)
            ensure_accessible(self)

    def close_for_update(self) -> bool:
        self.files._allow_close = True
        try:
            return self.close()
        finally:
            self.files._allow_close = False

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._closing:
            super().closeEvent(event)
            return
        if not self.files.close_requested():
            event.ignore()
            return
        self._closing = True
        self.updates.close()
        self._restore_timer.stop()
        self._cancel_gesture()
        self.finish_editing()
        self.files.shutdown(updating=self.calculation.draining_for_update)
        self.calculation.close()
        self.view.release_document()
        if self._clipboard_connection:
            QObject.disconnect(self._clipboard_connection)
            self._clipboard_connection = None
        QApplication.instance().removeEventFilter(self)
        if not self.interface_settings.save(self, self.theme):
            QMessageBox.warning(self, "Настройки интерфейса", "Не удалось сохранить расположение панелей.")
        self.session = WorksheetSession(Worksheet())
        super().closeEvent(event)
