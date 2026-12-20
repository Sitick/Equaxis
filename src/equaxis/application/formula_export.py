"""Export the formula or fragment currently shown by the worksheet."""

from math import ceil, sqrt
from typing import Literal

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QImage, QPainter, QPalette
from PySide6.QtWidgets import QApplication

from equaxis.engine import EngineError
from equaxis.math_editor.clipboard import ClipboardError, MAX_CLIPBOARD_BYTES
from equaxis.math_editor.editing import selected_content
from equaxis.math_editor.latex import expression_latex, result_latex, selection_text_latex
from equaxis.math_editor.layout import layout_editable, layout_text_fragment
from equaxis.math_editor.model import EMPTY, EditNode, Kind, indexed
from equaxis.math_editor.renderer import paint_layout
from equaxis.math_editor.selection import IndexFragment, MatrixFragment, SubtreeRange
from equaxis.worksheet.calculation import ResultPhase
from equaxis.worksheet.image_item import copy_image_to_clipboard
from equaxis.worksheet.view import FormulaItem, formula_font

from .settings import theme_palette


_PADDING = 5
_MAX_SIDE = 8192
_MAX_PIXELS = 16_000_000


def add_formula_output_actions(menu, window, item: FormulaItem) -> None:
    identifier = item.region.id
    session = window.session
    menu.addAction("LaTeX", lambda: _copy(window, session, identifier))
    menu.addAction("LaTeX (Markdown)", lambda: _copy(window, session, identifier, format="markdown"))
    menu.addAction("Изображение", lambda: _copy(window, session, identifier, format="image"))


def _copy(window, session, identifier: str, *, format: Literal["latex", "markdown", "image"] = "latex") -> None:
    item = window.view.items_by_id.get(identifier)
    if window.session is not session or not isinstance(item, FormulaItem):
        return
    try:
        editor = window.editor if window.active_region_id == identifier else None
        content, fragment = _copy_content(item, editor)
        if format == "image":
            copy_image_to_clipboard(_image(item, editor, content, fragment))
            message = "Изображение формулы скопировано."
        else:
            latex = _latex(item, content, fragment)
            if format == "markdown":
                latex = f"$$\n{latex}\n$$"
            if len(latex.encode("utf-8")) > MAX_CLIPBOARD_BYTES:
                raise ClipboardError("Слишком большой объём LaTeX в буфере обмена.")
            clipboard = QApplication.clipboard()
            clipboard.setText(latex)
            if clipboard.text() != latex:
                raise ClipboardError("Не удалось подтвердить запись LaTeX в буфер обмена.")
            message = "LaTeX скопирован."
    except (ValueError, RuntimeError, OSError, EngineError) as error:
        message = error.diagnostic.message if isinstance(error, EngineError) else str(error)
    window.statusBar().showMessage(message, 8000)


def _copy_content(item, editor):
    if editor is not None:
        state = editor.state
        selection = state.selected
        if selection is None or selection == SubtreeRange(()):
            return state.tree, False
        content = selected_content(state)
        if content is None or content == "":
            raise ClipboardError("Выделите подвыражение, которое можно скопировать отдельно.")
        return content, True
    try:
        return item.region.tree, False
    except EngineError:
        return item.region.source, False


def _visible_result(item, fragment: bool):
    if not fragment and item.box is not None and item.result_box is not None:
        return item.calculation.presentation
    return None


def _latex(item, content, fragment: bool) -> str:
    if isinstance(content, str):
        return selection_text_latex(content)
    if isinstance(content, IndexFragment):
        return (r"\left[" + expression_latex(content.first) + ", " + expression_latex(content.second) + r"\right]")
    if isinstance(content, MatrixFragment):
        content = content.tree
    if (result := _visible_result(item, fragment)) is None:
        return expression_latex(content)
    if isinstance(content, EditNode) and content.kind == Kind.RESULT and result.approximate:
        return (expression_latex(content.children[0]) + r" \approx "
                + result_latex(result, item.region.display.vector_orientation))
    marker = r"\approx " if result.approximate else ""
    return expression_latex(content) + " " + marker + result_latex(result, item.region.display.vector_orientation)


def _image(item, editor, content, fragment: bool) -> QImage:
    source_box = None if fragment else (editor.box if editor is not None else item.box)
    if source_box is None:
        font = formula_font()
        if isinstance(content, str):
            source_box = layout_text_fragment(content, font)
        else:
            if isinstance(content, IndexFragment):
                content = indexed(EMPTY, content.first, content.second)
            elif isinstance(content, MatrixFragment):
                content = content.tree
            source_box = layout_editable(content, font)
    layers = [(source_box, QPointF(), not item.region.enabled)]
    if _visible_result(item, fragment) is not None:
        faded = item.calculation.phase in (ResultPhase.RUNNING, ResultPhase.STALE)
        layers.append((item.result_box, item.result_origin, faded))
    bounds = QRectF(source_box.rect)
    for box, origin, _ in layers[1:]:
        bounds = bounds.united(box.rect.translated(origin))
    bounds.adjust(-_PADDING, -_PADDING, _PADDING, _PADDING)
    # Keep small formulas crisp and large matrices within a bounded raster.
    width, height = ceil(bounds.width()), ceil(bounds.height())
    scale = min(3., _MAX_SIDE / max(width, height), sqrt(_MAX_PIXELS / (width * height)))
    image = QImage(max(1, int(width * scale)), max(1, int(height * scale)), QImage.Format.Format_RGB32)
    if image.isNull():
        raise OSError("Не удалось создать изображение формулы.")
    image.setDotsPerMeterX(round(96 * scale / .0254))
    image.setDotsPerMeterY(image.dotsPerMeterX())
    palette = theme_palette("light")
    image.fill(palette.color(QPalette.ColorRole.Base))
    painter = QPainter(image)
    try:
        painter.scale(scale, scale)
        painter.translate(-bounds.left(), -bounds.top())
        for box, origin, faded in layers:
            group = QPalette.ColorGroup.Disabled if faded else QPalette.ColorGroup.Active
            paint_layout(painter, box, origin, palette.color(group, QPalette.ColorRole.Text), placeholders=False)
    finally:
        painter.end()
    return image
