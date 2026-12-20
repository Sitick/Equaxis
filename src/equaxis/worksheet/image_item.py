"""Qt decoding and shared sheet and paper rendering for raster regions."""

from pathlib import Path

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QRectF, Qt
from PySide6.QtGui import QImage, QImageReader, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import QApplication, QGraphicsItem

from .geometry import DISPLAY_UNITS_PER_MM
from .image import MAX_IMAGE_BYTES, ImageData, ImageRegion, check_image_dimensions


def decode_image(data: ImageData) -> QImage:
    buffer = QBuffer()
    buffer.setData(data.content)
    if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
        raise ValueError("Не удалось прочитать изображение")
    reader = QImageReader(buffer, QByteArray(data.format.encode("ascii")))
    size = reader.size()
    if (size.width(), size.height()) != (data.width, data.height):
        raise ValueError("Размеры изображения не совпадают с заголовком")
    image = reader.read()
    if image.isNull() or image.size() != size:
        raise ValueError("Не удалось декодировать изображение")
    image.setDevicePixelRatio(1)
    return image


def read_image_file(path: Path) -> ImageData:
    with path.open("rb") as stream:
        data = ImageData(stream.read(MAX_IMAGE_BYTES + 1))
    decode_image(data)
    return data


def has_image_data(mime) -> bool:
    return mime.hasImage() or mime.hasFormat("image/png") or mime.hasFormat("image/jpeg")


def copy_image_to_clipboard(image: QImage) -> None:
    clipboard = QApplication.clipboard()
    clipboard.setImage(image)
    if clipboard.image().size() != image.size():
        raise OSError("Не удалось подтвердить запись изображения в буфер обмена.")


def read_image_clipboard(mime) -> ImageData:
    for kind in ("image/png", "image/jpeg"):
        if mime.hasFormat(kind):
            payload = mime.data(kind)
            if payload.size() > MAX_IMAGE_BYTES:
                raise ValueError("Файл изображения должен занимать не более 2 МиБ")
            if not payload.isEmpty():
                data = ImageData(bytes(payload))
                decode_image(data)
                return data
    image = mime.imageData()
    if isinstance(image, QPixmap):
        image = image.toImage()
    if not isinstance(image, QImage) or image.isNull():
        raise ValueError("Буфер обмена не содержит читаемого изображения")
    check_image_dimensions(image.width(), image.height())
    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly) or not image.save(buffer, "PNG"):
        raise ValueError("Не удалось сохранить изображение из буфера обмена")
    return ImageData(bytes(buffer.data()))


class ImageItem(QGraphicsItem):
    def __init__(self, region: ImageRegion, view):
        super().__init__()
        self.view = view
        self.region = region
        self._decoded: QImage | None = None
        self.set_region(region)

    def set_region(self, region: ImageRegion, box=None):
        self.prepareGeometryChange()
        if region.image != self.region.image:
            self._decoded = None
        self.region = region
        self.setPos(region.position.x_mm, region.position.y_mm)
        self.update()

    def boundingRect(self) -> QRectF:
        return QRectF(0, 0, self.region.width_mm, self.region.height_mm)

    def image(self) -> QImage:
        if self._decoded is None:
            try:
                self._decoded = decode_image(self.region.image)
            except ValueError as error:
                self.setToolTip(str(error))
                self._decoded = QImage()
        return self._decoded

    def paint(self, painter, option, widget=None):
        image = self.image()
        bounds = self.boundingRect()
        painter.save()
        if image.isNull():
            painter.setClipRect(bounds)
            painter.scale(1 / DISPLAY_UNITS_PER_MM, 1 / DISPLAY_UNITS_PER_MM)
            painter.setPen(self.view.palette().color(QPalette.ColorRole.Text))
            painter.drawText(QRectF(0, 0, bounds.width() * DISPLAY_UNITS_PER_MM,
                                    bounds.height() * DISPLAY_UNITS_PER_MM), Qt.AlignmentFlag.AlignCenter,
                             "Повреждённое изображение")
        else:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(bounds, image)
        painter.restore()
