"""Immutable, bounded rich text. No Qt objects or HTML are document data."""

from dataclasses import asdict, dataclass, field, replace
import re
from uuid import uuid4

from .regions import Position
from .settings import finite_number, validate_region_id

MAX_TEXT_CHARACTERS = 100000
MAX_PARAGRAPHS = 1000
MAX_RUNS = 10000
MIN_TEXT_WIDTH_MM = 10
MAX_TEXT_WIDTH_MM = 1000


def check_color(color: str, *, automatic=True):
    if not isinstance(color,str) or not (automatic and color == 'auto' or re.fullmatch(r'#[0-9a-fA-F]{6}',color)):
        raise ValueError('Цвет должен быть auto или #RRGGBB')


@dataclass(frozen=True)
class TextFormat:
    family: str | None = None
    size_pt: float | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    strike: bool | None = None
    color: str | None = None

    def __post_init__(self):
        if self.family is not None and (not isinstance(self.family,str) or not 1 <= len(self.family) <= 128
                or any(ord(c)<32 or 0xd800<=ord(c)<=0xdfff for c in self.family)):
            raise ValueError('Неверное семейство шрифта')
        if self.size_pt is not None:
            finite_number(self.size_pt,'size_pt')
            if not 1 <= self.size_pt <= 288:
                raise ValueError('Размер шрифта должен быть 1–288 pt')
        for name in ('bold','italic','underline','strike'):
            if getattr(self,name) is not None and type(getattr(self,name)) is not bool:
                raise ValueError('Неверное начертание')
        if self.color is not None:
            check_color(self.color)


@dataclass(frozen=True)
class TextStyle(TextFormat):
    family: str = 'Sans Serif'
    size_pt: float = 12
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    color: str = 'auto'

    def __post_init__(self):
        super().__post_init__()
        if any(value is None for value in asdict(self).values()):
            raise ValueError('Общий стиль должен быть полным')

    def with_format(self, override: TextFormat) -> 'TextStyle':
        return replace(self,**{key:value for key,value in asdict(override).items() if value is not None})


@dataclass(frozen=True)
class TextRun:
    text: str = ''
    style: TextFormat = field(default_factory=TextFormat)

    def __post_init__(self):
        if (not isinstance(self.text,str) or len(self.text)>MAX_TEXT_CHARACTERS
                or any(ord(c)<32 and c!='\t' or c in '\u2029\ufffc' or 0xd800<=ord(c)<=0xdfff for c in self.text)
                or not isinstance(self.style,TextFormat)):
            raise ValueError('Недопустимый текстовый фрагмент')


@dataclass(frozen=True)
class TextParagraph:
    runs: tuple[TextRun,...] = (TextRun(),)
    alignment: str = 'left'
    list_kind: str | None = None
    indent: int = 0
    list_id: int | None = None

    def __post_init__(self):
        if not isinstance(self.runs,tuple) or not self.runs or any(not isinstance(r,TextRun) for r in self.runs):
            raise ValueError('Абзац должен содержать неизменяемые фрагменты')
        if self.alignment not in ('left','center','right','justify') or self.list_kind not in (None,'bullet','number'):
            raise ValueError('Неверный формат абзаца')
        if type(self.indent) is not int or not 0 <= self.indent <= 8:
            raise ValueError('Отступ должен быть 0–8')
        if self.list_id is not None and (type(self.list_id) is not int or not 0<=self.list_id<MAX_PARAGRAPHS):
            raise ValueError('Неверная группа списка')


@dataclass(frozen=True)
class TextRegion:
    paragraphs: tuple[TextParagraph,...] = (TextParagraph(),)
    position: Position = field(default_factory=Position)
    width_mm: float = 120
    style: TextStyle = field(default_factory=TextStyle)
    background: str | None = None
    id: str = field(default_factory=lambda:str(uuid4()))
    kind: str = field(default='text',init=False)

    def __post_init__(self):
        if (not isinstance(self.paragraphs,tuple) or not 1<=len(self.paragraphs)<=MAX_PARAGRAPHS
                or any(not isinstance(p,TextParagraph) for p in self.paragraphs)):
            raise ValueError('Неверные абзацы')
        if sum(len(p.runs) for p in self.paragraphs)>MAX_RUNS or len(self.plain_text)>MAX_TEXT_CHARACTERS:
            raise ValueError('Превышен размер текстовой области')
        finite_number(self.width_mm,'width_mm')
        if not MIN_TEXT_WIDTH_MM<=self.width_mm<=MAX_TEXT_WIDTH_MM:
            raise ValueError('Ширина текста должна быть 10–1000 мм')
        if not isinstance(self.position,Position) or not isinstance(self.style,TextStyle):
            raise ValueError('Неверные параметры текста')
        validate_region_id(self.id)
        if self.background is not None:
            check_color(self.background,automatic=False)

    @property
    def plain_text(self) -> str:
        return '\n'.join(''.join(r.text for r in p.runs) for p in self.paragraphs)

    @property
    def clipboard_text(self) -> str:
        counters = {}
        lines = []
        for paragraph in self.paragraphs:
            prefix = '  '*max(0,paragraph.indent-(1 if paragraph.list_kind else 0))
            if paragraph.list_kind=='bullet':
                prefix += '• '
            elif paragraph.list_kind=='number':
                key = paragraph.list_id,paragraph.indent
                counters[key] = counters.get(key,0)+1
                prefix += str(counters[key])+'. '
            lines.append(prefix+''.join(r.text for r in paragraph.runs).replace('\u2028','\n'))
        return '\n'.join(lines)


def text_data(region: TextRegion) -> dict:
    values = asdict(region)
    return {key:values[key] for key in ('paragraphs','width_mm','style','background')}


def read_text_data(data: object) -> TextRegion:
    if not isinstance(data,dict) or set(data) != {'paragraphs','width_mm','style','background'}:
        raise ValueError('Неверные поля текста')
    if not isinstance(data['paragraphs'],list) or not 1<=len(data['paragraphs'])<=MAX_PARAGRAPHS:
        raise ValueError('Неверное число абзацев')
    paragraphs=[]
    run_count=0
    for paragraph in data['paragraphs']:
        if not isinstance(paragraph,dict) or set(paragraph) != {'runs','alignment','list_kind','indent','list_id'}:
            raise ValueError('Неверные поля абзаца')
        if not isinstance(paragraph['runs'],list) or not 1<=len(paragraph['runs'])<=MAX_RUNS:
            raise ValueError('Неверные фрагменты')
        run_count += len(paragraph['runs'])
        if run_count>MAX_RUNS:
            raise ValueError('Превышено число фрагментов')
        runs=[]
        for run in paragraph['runs']:
            if not isinstance(run,dict) or set(run) != {'text','style'}:
                raise ValueError('Неверные поля фрагмента')
            runs.append(TextRun(run['text'],TextFormat(**run['style'])))
        paragraphs.append(TextParagraph(**{**paragraph,'runs':tuple(runs)}))
    return TextRegion(tuple(paragraphs),width_mm=data['width_mm'],style=TextStyle(**data['style']),background=data['background'])
