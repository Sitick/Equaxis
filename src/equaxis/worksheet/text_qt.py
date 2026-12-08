"""The bounded text-model / QTextDocument boundary; HTML is import-only."""

from dataclasses import asdict, replace
from html import escape
from html.parser import HTMLParser
import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QBrush, QFont, QTextDocument, QTextCursor, QTextCharFormat, QTextBlockFormat, QTextListFormat, QTextFormat

from .geometry import DISPLAY_UNITS_PER_MM
from .paper_colors import paper_foreground
from .text import TextStyle, TextFormat, TextRun, TextParagraph, TextRegion, MAX_TEXT_CHARACTERS, MAX_PARAGRAPHS, MAX_RUNS

POINT_SIZE = int(QTextFormat.Property.UserProperty)+17
AUTO_COLOR = POINT_SIZE+1
LIST_ID = AUTO_COLOR+1
ALIGNMENTS = {'left':Qt.AlignmentFlag.AlignLeft,'center':Qt.AlignmentFlag.AlignHCenter,
              'right':Qt.AlignmentFlag.AlignRight,'justify':Qt.AlignmentFlag.AlignJustify}


class SafeTextDocument(QTextDocument):
    def loadResource(self, resource_type, name):
        return None  # No network, local files, image decoding or imported style resources.


def char_format(style: TextStyle) -> QTextCharFormat:
    fmt = QTextCharFormat()
    fmt.setFontFamilies([style.family])
    fmt.setProperty(QTextFormat.Property.FontPixelSize,style.size_pt*96/72)
    fmt.setProperty(POINT_SIZE,float(style.size_pt))
    fmt.setFontWeight(QFont.Weight.Bold if style.bold else QFont.Weight.Normal)
    fmt.setFontItalic(style.italic)
    fmt.setFontUnderline(style.underline)
    fmt.setFontStrikeOut(style.strike)
    fmt.setProperty(AUTO_COLOR,style.color=='auto')
    fmt.setForeground(QBrush(Qt.BrushStyle.NoBrush) if style.color=='auto' else QBrush(QColor(style.color)))
    return fmt


def make_document(region: TextRegion, parent=None, *, paper: bool = False) -> SafeTextDocument:
    doc = SafeTextDocument(parent)
    font = QFont(region.style.family)
    font.setPixelSize(round(region.style.size_pt*96/72))
    doc.setDefaultFont(font)
    doc.setDocumentMargin(4)
    width = region.width_mm * DISPLAY_UNITS_PER_MM
    doc.setTextWidth(width if paper else round(width))
    cursor = QTextCursor(doc)
    lists = {}
    background = QColor(region.background or "white") if paper else None
    colors = {}

    def make_format(style: TextStyle) -> QTextCharFormat:
        fmt = char_format(style)
        if background is not None:
            if style.color not in colors:
                colors[style.color] = paper_foreground(style.color, background)
            fmt.setForeground(colors[style.color])
        return fmt

    for i,paragraph in enumerate(region.paragraphs):
        block = QTextBlockFormat()
        block.setAlignment(ALIGNMENTS[paragraph.alignment])
        block.setIndent(paragraph.indent if paragraph.list_kind is None else 0)
        block.setLineHeight(100,QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        if i:
            cursor.insertBlock(block,make_format(region.style))
        else:
            cursor.setBlockFormat(block)
            cursor.setBlockCharFormat(make_format(region.style))
        if paragraph.list_kind:
            key = paragraph.list_id,paragraph.list_kind,paragraph.indent
            if key not in lists:
                fmt = QTextListFormat()
                fmt.setStyle(QTextListFormat.Style.ListDisc if paragraph.list_kind=='bullet' else QTextListFormat.Style.ListDecimal)
                fmt.setIndent(paragraph.indent)
                fmt.setProperty(LIST_ID, -1 if paragraph.list_id is None else paragraph.list_id)
                lists[key] = cursor.createList(fmt)
            else:
                lists[key].add(cursor.block())
        for run in paragraph.runs:
            cursor.insertText(run.text,make_format(region.style.with_format(run.style)))
        if not any(run.text for run in paragraph.runs):
            cursor.setBlockCharFormat(make_format(region.style.with_format(paragraph.runs[0].style)))
    doc.setUndoRedoEnabled(False)
    return doc


def read_format(fmt: QTextCharFormat, base: TextStyle) -> TextFormat:
    family = fmt.fontFamilies()
    size = (float(fmt.property(POINT_SIZE)) if fmt.hasProperty(POINT_SIZE) else
            float(fmt.property(QTextFormat.Property.FontPixelSize))*72/96
            if fmt.hasProperty(QTextFormat.Property.FontPixelSize) else fmt.fontPointSize() or base.size_pt)
    auto = (fmt.boolProperty(AUTO_COLOR) if fmt.hasProperty(AUTO_COLOR) else
            fmt.foreground().style()==Qt.BrushStyle.NoBrush)
    values = dict(family=family[0] if family else base.family,size_pt=max(1,min(288,size)),
                  bold=fmt.fontWeight()>=QFont.Weight.Bold,italic=fmt.fontItalic(),
                  underline=fmt.fontUnderline(),strike=fmt.fontStrikeOut(),
                  color='auto' if auto else fmt.foreground().color().name())
    return TextFormat(**{key:value if value!=getattr(base,key) else None for key,value in values.items()})


def read_document(doc: QTextDocument, region: TextRegion) -> TextRegion:
    if doc.blockCount() > MAX_PARAGRAPHS:
        raise ValueError('Превышено число абзацев')
    paragraphs = []
    groups = {}
    used = set()
    reserved = set()
    block = doc.begin()
    while block.isValid():
        listing = block.textList()
        if listing is not None and listing.format().hasProperty(LIST_ID):
            reserved.add(listing.format().intProperty(LIST_ID))
        block = block.next()
    available = (index for index in range(MAX_PARAGRAPHS) if index not in reserved)
    block = doc.begin()
    while block.isValid():
        runs = []
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                run = TextRun(fragment.text(),read_format(fragment.charFormat(),region.style))
                if runs and runs[-1].style==run.style:
                    runs[-1] = replace(runs[-1],text=runs[-1].text+run.text)
                else:
                    runs.append(run)
            iterator += 1
        if not runs:
            runs = [TextRun('',read_format(block.charFormat(),region.style))]
        fmt = block.blockFormat()
        alignment = next((key for key,value in ALIGNMENTS.items() if fmt.alignment() & value),'left')
        listing = block.textList()
        kind = group = None
        indent = min(8,max(0,fmt.indent()))
        if listing is not None:
            key = listing.objectIndex()
            list_format = listing.format()
            kind = 'number' if list_format.style() in (QTextListFormat.Style.ListDecimal,
                QTextListFormat.Style.ListLowerAlpha,QTextListFormat.Style.ListUpperAlpha,
                QTextListFormat.Style.ListLowerRoman,QTextListFormat.Style.ListUpperRoman) else 'bullet'
            indent = min(8,max(0,list_format.indent()))
            if key not in groups:
                identifier = list_format.intProperty(LIST_ID) if list_format.hasProperty(LIST_ID) else None
                if identifier is None or (identifier, kind, indent) in used:
                    identifier = next(available)
                used.add((identifier, kind, indent))
                groups[key] = None if identifier == -1 else identifier
            group = groups[key]
        paragraphs.append(TextParagraph(tuple(runs),alignment,kind,indent,group))
        block = block.next()
    return replace(region,paragraphs=tuple(paragraphs))


def _html_color(value: str) -> str | None:
    if len(value)>64:
        return None
    if (match := re.fullmatch(r'rgba?\(\s*([^()]+)\s*\)',value,re.IGNORECASE)) is not None:
        parts=[part.strip() for part in match[1].split(',')]
        if len(parts) not in (3,4) or len(parts)==4 and parts[3] not in ('1','1.0','100%'):
            return None
        numbers=[]
        for part in parts[:3]:
            if not re.fullmatch(r'\d+(?:\.\d+)?%?',part):
                return None
            number=float(part.rstrip('%'))
            if not 0<=number<=(100 if part.endswith('%') else 255):
                return None
            numbers.append(round(number*255/100) if part.endswith('%') else round(number))
        return QColor(*numbers).name()
    color=QColor(value)
    return color.name() if color.isValid() else None


class _SafeHTML(HTMLParser):
    allowed = {'p','div','span','b','strong','i','em','u','s','strike','br','ul','ol','li','h1','h2','h3','font','body'}
    blocked = {'script','style','iframe','object','svg','math','head'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.output = []
        self.stack = []
        self.suppressed = 0
        self.blocks = 0
        self.nodes = 0
        self.characters = 0

    def handle_starttag(self,tag,attrs):
        if tag in self.blocked:
            self.suppressed += 1
        if self.suppressed:
            return
        self.nodes += 1
        if tag in ('p','div','li','h1','h2','h3'):
            self.blocks += 1
        if self.blocks>MAX_PARAGRAPHS or self.nodes>MAX_RUNS+MAX_PARAGRAPHS:
            raise ValueError('Превышена структура текстового буфера')
        if tag not in self.allowed:
            if tag=='img':
                self.handle_data(dict(attrs).get('alt') or '')
            if tag in ('td','th'):
                self.output.append(' ')
            return
        safe = {}
        for name,value in attrs:
            if value is None:
                continue
            if name=='style':
                declarations = []
                for declaration in value.split(';'):
                    key,_,val = declaration.partition(':')
                    key,val = key.strip().lower(),val.strip()
                    if key=='font-family' and re.fullmatch(r'[\w ,\-\x22\x27]{1,128}',val):
                        declarations.append(f'{key}:{val}')
                    elif key=='font-size' and re.fullmatch(r'\d+(?:\.\d+)?(?:pt|px)',val):
                        points=float(val[:-2])*(72/96 if val.endswith('px') else 1)
                        if 1<=points<=288:
                            declarations.append(f'{key}:{val}')
                    elif key=='color' and (color := _html_color(val)) is not None:
                        declarations.append(f'color:{color}')
                    elif (key=='font-weight' and val in ('normal','bold','400','600','700','800','900')
                          or key=='font-style' and val in ('normal','italic')
                          or key=='text-decoration' and all(v in ('none','underline','line-through') for v in val.split())
                          or key=='text-align' and val in ALIGNMENTS):
                        declarations.append(f'{key}:{val}')
                safe['style'] = ';'.join(declarations)
            elif name=='color' and (color := _html_color(value)) is not None:
                safe['color'] = color
            elif name=='face' and re.fullmatch(r'[\w ,\-]{1,128}',value):
                safe['face'] = value
            elif name=='align' and value in ALIGNMENTS:
                safe['align'] = value
        if tag!='br':
            if len(self.stack)>=64:
                raise ValueError('Слишком глубокий форматированный текст')
            self.stack.append(tag)
        self.output.append('<'+('div' if tag=='body' else tag)+''.join(f' {key}="{escape(value,quote=True)}"' for key,value in safe.items())+'>')

    def handle_endtag(self,tag):
        if tag in self.blocked and self.suppressed:
            self.suppressed -= 1
            return
        if not self.suppressed and tag in self.stack:
            while self.stack:
                opening = self.stack.pop()
                self.output.append('</'+('div' if opening=='body' else opening)+'>')
                if opening==tag:
                    break
        elif not self.suppressed and tag=='tr':
            self.output.append('<br>')

    def handle_data(self,data):
        if not self.suppressed:
            self.characters += len(data)
            if self.characters>MAX_TEXT_CHARACTERS:
                raise ValueError('Превышен размер импортируемого текста')
            self.output.append(escape(data))


def import_html(source: str, base: TextRegion) -> TextRegion:
    if not isinstance(source,str) or len(source.encode('utf-8'))>1024*1024:
        raise ValueError('Слишком большой форматированный текст')
    parser = _SafeHTML()
    try:
        parser.feed(source)
        parser.close()
    except (AssertionError,RecursionError) as error:
        raise ValueError('Неверный форматированный текст') from error
    if parser.suppressed or not ''.join(parser.output).strip():
        raise ValueError('Нет поддерживаемого форматированного текста')
    doc = SafeTextDocument()
    doc.setDefaultFont(make_document(base).defaultFont())
    doc.setHtml(''.join(parser.output))
    return read_document(doc,base)
