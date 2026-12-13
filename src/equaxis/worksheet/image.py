"""Bounded, self-contained source images and their physical size."""

from base64 import b64decode, b64encode
from binascii import Error, crc32
from dataclasses import dataclass, field
from struct import unpack_from
from typing import Literal
from uuid import uuid4

from .regions import Position
from .settings import finite_number, validate_region_id


MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_IMAGE_DIMENSION = 16_384
MAX_IMAGE_PIXELS = 16_000_000
MAX_DOCUMENT_IMAGE_PIXELS = 48_000_000
MAX_IMAGE_SIZE_MM = 2000
MAX_ENCODED_IMAGE = 4 * ((MAX_IMAGE_BYTES + 2) // 3)
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8"
_JPEG_FRAMES = frozenset((0xC0, 0xC1, 0xC2))


def check_image_dimensions(width: int, height: int) -> None:
    if not (1 <= width <= MAX_IMAGE_DIMENSION and 1 <= height <= MAX_IMAGE_DIMENSION
            and width * height <= MAX_IMAGE_PIXELS):
        raise ValueError("Изображение превышает допустимое разрешение")


def _png_size(content: bytes) -> tuple[int, int]:
    if len(content) >= 33 and content[8:16] == b"\x00\x00\x00\x0dIHDR":
        width, height = unpack_from(">II", content, 16)
        check_image_dimensions(width, height)
        offset, has_data = 8, False
        data = memoryview(content)
        while offset + 12 <= len(data):
            length = unpack_from(">I", data, offset)[0]
            end = offset + 8 + length
            if end + 4 > len(data) or crc32(data[offset + 4:end]) != unpack_from(">I", data, end)[0]:
                break
            kind = content[offset + 4:offset + 8]
            if kind == b"IDAT" and length:
                has_data = True
            if kind == b"IEND":
                if has_data and length == 0 and end + 4 == len(data):
                    return width, height
                break
            offset = end + 4
    raise ValueError("Повреждённое изображение PNG")


def _jpeg_size(content: bytes) -> tuple[int, int]:
    offset = 2
    size = None
    if content.endswith(b"\xff\xd9"):
        while offset + 4 <= len(content) and content[offset] == 0xFF:
            while offset < len(content) and content[offset] == 0xFF:
                offset += 1
            if offset + 3 > len(content):
                break
            marker = content[offset]
            length = unpack_from(">H", content, offset + 1)[0]
            if length < 2 or offset + 1 + length > len(content):
                break
            if marker == 0xDA:
                if size is not None:
                    return size
                break
            if marker in _JPEG_FRAMES and length >= 8 and size is None:
                height, width = unpack_from(">HH", content, offset + 4)
                check_image_dimensions(width, height)
                size = width, height
            offset += 1 + length
    raise ValueError("Повреждённое или неподдерживаемое изображение JPEG")


@dataclass(frozen=True)
class ImageData:
    content: bytes = field(repr=False)
    format: Literal["png", "jpeg"] = field(init=False)
    width: int = field(init=False)
    height: int = field(init=False)

    def __post_init__(self):
        if type(self.content) is not bytes or not 1 <= len(self.content) <= MAX_IMAGE_BYTES:
            raise ValueError("Файл изображения должен занимать не более 2 МиБ")
        if self.content.startswith(_PNG):
            format_, dimensions = "png", _png_size(self.content)
        elif self.content.startswith(_JPEG):
            format_, dimensions = "jpeg", _jpeg_size(self.content)
        else:
            raise ValueError("Поддерживаются изображения PNG и JPEG")
        object.__setattr__(self, "format", format_)
        object.__setattr__(self, "width", dimensions[0])
        object.__setattr__(self, "height", dimensions[1])

    def encode(self) -> str:
        return b64encode(self.content).decode("ascii")

    @classmethod
    def decode(cls, encoded: str):
        if not isinstance(encoded, str) or not 1 <= len(encoded) <= MAX_ENCODED_IMAGE:
            raise ValueError("Недопустимый размер данных изображения")
        try:
            content = b64decode(encoded, validate=True)
        except (Error, ValueError) as error:
            raise ValueError("Недопустимое кодирование данных изображения") from error
        return cls(content)


@dataclass(frozen=True)
class ImageRegion:
    image: ImageData
    width_mm: float
    position: Position = field(default_factory=Position)
    id: str = field(default_factory=lambda: str(uuid4()))
    kind: Literal["image"] = field(default="image", init=False)

    def __post_init__(self):
        validate_region_id(self.id)
        if not isinstance(self.image, ImageData) or not isinstance(self.position, Position):
            raise ValueError("Недопустимая область изображения")
        finite_number(self.width_mm, "Ширина изображения")
        if not self.minimum_width <= self.width_mm <= self.maximum_width:
            raise ValueError("Размер изображения выходит за допустимые границы")

    @property
    def aspect(self) -> float:
        return self.image.height / self.image.width

    @property
    def height_mm(self) -> float:
        return self.width_mm * self.aspect

    @property
    def maximum_width(self) -> float:
        return min(MAX_IMAGE_SIZE_MM, MAX_IMAGE_SIZE_MM / self.aspect)

    @property
    def minimum_width(self) -> float:
        return min(1.0, self.maximum_width)

    @property
    def clipboard_text(self) -> str:
        return ""

    @classmethod
    def at_position(cls, image: ImageData, position: Position):
        width = max(min(120, image.width * 25.4 / 96, 120 * image.width / image.height),
                    min(1, MAX_IMAGE_SIZE_MM * image.width / image.height))
        return cls(image, width, position)
