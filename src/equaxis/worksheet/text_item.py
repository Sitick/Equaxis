"""A cached QTextDocument display with no per-region QWidget."""

from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QAbstractTextDocumentLayout
from PySide6.QtWidgets import QGraphicsItem

from .text_qt import make_document
from .geometry import DISPLAY_UNITS_PER_MM


class TextItem(QGraphicsItem):
    def __init__(self,region,view,box=None,*,paper=False):
        super().__init__()
        self.view = view
        self.paper = paper
        self.region = region
        self.doc = None
        self._bounds = QRectF()
        self.set_region(region)

    def set_region(self,region,box=None):
        self.prepareGeometryChange()
        before = self.region
        if (self.doc is None or (before.paragraphs,before.style,before.width_mm) !=
                (region.paragraphs,region.style,region.width_mm)):
            self.doc = make_document(region, paper=self.paper)
        self.region = region
        size = self.doc.size()
        width = max(self.doc.textWidth(), size.width()) if self.paper else self.doc.textWidth()
        self._bounds = QRectF(0, 0, width / DISPLAY_UNITS_PER_MM, max(20, size.height()) / DISPLAY_UNITS_PER_MM)
        self.setPos(region.position.x_mm,region.position.y_mm)
        self.setToolTip('Двойной щелчок: редактировать текст')
        self.update()

    def boundingRect(self):
        return QRectF(self._bounds)

    def adopt_document(self, region, document) -> bool:
        bounds = QRectF(0, 0, document.textWidth() / DISPLAY_UNITS_PER_MM,
                        max(20, document.size().height()) / DISPLAY_UNITS_PER_MM)
        geometry_changed = self._bounds != bounds
        if geometry_changed:
            self.prepareGeometryChange()
            self._bounds = bounds
        self.region = region
        self.doc = document
        return geometry_changed

    def result_rect(self):
        return QRectF()

    def paint(self,painter,option,widget=None):
        if not self.paper and self.view.active_id == self.region.id:
            return
        if self.region.background:
            painter.fillRect(self.boundingRect(), QColor(self.region.background))
        painter.save()
        painter.scale(1/DISPLAY_UNITS_PER_MM,1/DISPLAY_UNITS_PER_MM)
        context = QAbstractTextDocumentLayout.PaintContext()
        context.palette = self.view.palette()
        self.doc.documentLayout().draw(painter,context)
        painter.restore()
