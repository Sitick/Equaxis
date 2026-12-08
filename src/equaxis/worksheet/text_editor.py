"""One native rich-text editor, reused by all text regions."""

from dataclasses import replace
import json
from math import ceil

from PySide6.QtCore import Qt, Signal, QMimeData
from PySide6.QtGui import QKeySequence, QTextCursor, QTextDocumentFragment
from PySide6.QtWidgets import QApplication, QTextEdit, QFrame

from equaxis.math_editor.clipboard import _check_json_depth, _unique_members
from .text import TextRegion, text_data, read_text_data, MAX_TEXT_CHARACTERS
from .text_qt import SafeTextDocument, make_document, read_document
from .geometry import DISPLAY_UNITS_PER_MM

TEXT_MIME = 'application/x-equaxis-text+json'
MAX_TEXT_MIME = 1024*1024


class TextEditor(QTextEdit):
    changed = Signal(object)
    finished = Signal()
    issue = Signal(str)

    def __init__(self):
        super().__init__()
        self.region = TextRegion()
        self.loading = False
        self._commands = 0
        self.region_actions = []
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setContentsMargins(0,0,0,0)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMinimumSize(1,1)
        self.setStyleSheet('QTextEdit { border:0; padding:0; background:transparent; }')
        self.setAccessibleName('Редактор текстовой области')
        self.textChanged.connect(self._changed)

    def load_region(self,region,document=None):
        self.loading = True
        if getattr(self,'_document_ref',None) is not None:
            try:
                self._document_ref.undoCommandAdded.disconnect(self._command_added)
            except (RuntimeError,TypeError):
                pass
        self.region = region
        doc = make_document(region) if document is None else document
        self._document_ref = doc
        self.resize(round(region.width_mm*DISPLAY_UNITS_PER_MM),max(ceil(doc.size().height()),20))
        self.setDocument(doc)
        doc.setUndoRedoEnabled(True)
        doc.undoCommandAdded.connect(self._command_added)
        self._commands = 0
        doc.setTextWidth(self.width())
        self.loading = False
        self.set_background(region.background)

    def park(self):
        if getattr(self,'_document_ref',None) is None:
            return
        self.loading = True
        if getattr(self,'_document_ref',None) is not None:
            try:
                self._document_ref.undoCommandAdded.disconnect(self._command_added)
            except (RuntimeError,TypeError):
                pass
        # Resizing a QTextEdit also resizes its document. Detach the cached region
        # before a later activation changes the shared widget's width.
        parked = SafeTextDocument(self)
        parked.setUndoRedoEnabled(False)
        self.setDocument(parked)
        self._document_ref = None
        self.region = TextRegion()
        self.loading = False

    def set_background(self,color):
        self.viewport().setStyleSheet('background:'+ (color if color else 'transparent')+';')

    def _command_added(self):
        self._commands += 1

    def _changed(self):
        if self.loading:
            return
        try:
            region = read_document(self.document(),self.region)
        except ValueError as error:
            self.load_region(self.region)
            self.changed.emit(self.region)
            self.issue.emit(str(error))
            return
        self.region = region
        self.resize(self.width(),max(ceil(self.document().size().height()),20))
        # Native Qt coalesces typing. Bound each session; crossing this checkpoint
        # discards local undo only, while the document transaction remains cancellable.
        estimate = (max(1,len(region.plain_text.encode('utf-8')))+
                    256*sum(len(p.runs) for p in region.paragraphs)+128*len(region.paragraphs))*max(1,self._commands)
        if self._commands>200 or estimate>32*1024*1024:
            self.document().clearUndoRedoStacks()
            self._commands = 0
            self.issue.emit('Достигнут лимит локальной истории текста. Отмена всего сеанса доступна в меню «Правка».')
        self.changed.emit(region)

    def createMimeDataFromSelection(self):
        mime = super().createMimeDataFromSelection()
        doc = SafeTextDocument()
        doc.setDefaultFont(self.document().defaultFont())
        QTextCursor(doc).insertFragment(QTextDocumentFragment(self.textCursor()))
        fragment = read_document(doc,self.region)
        payload = json.dumps({'version':1,'text':text_data(fragment)},ensure_ascii=False,allow_nan=False).encode('utf-8')
        if len(payload)>MAX_TEXT_MIME:
            raise ValueError('Превышен размер текстового буфера')
        mime.setData(TEXT_MIME,payload)
        return mime

    def insertFromMimeData(self,mime):
        try:
            if mime.hasFormat(TEXT_MIME):
                raw = bytes(mime.data(TEXT_MIME))
                if len(raw)>MAX_TEXT_MIME:
                    raise ValueError('Превышен размер текстового буфера')
                source = raw.decode('utf-8')
                _check_json_depth(source,64)
                data = json.loads(source,object_pairs_hook=_unique_members)
                if set(data)!={'version','text'} or type(data['version']) is not int or data['version']!=1:
                    raise ValueError('Неверный формат текстового буфера')
                content = read_text_data(data['text'])
            elif mime.hasFormat('application/x-equaxis-regions+json'):
                raise ValueError('Завершите редактирование для вставки областей на лист')
            elif mime.hasHtml():
                from .text_qt import import_html
                content = import_html(mime.html(),replace(self.region,paragraphs=(self.region.paragraphs[0],)))
            elif mime.hasText():
                text = mime.text().replace('\r\n','\n').replace('\r','\n').replace('\u2029','\n')
                self._insert_validated(text=text)
                return
            else:
                raise ValueError('Поддерживаются текст и безопасное текстовое форматирование')
            self._insert_validated(content=content)
        except (ValueError,TypeError,UnicodeError,RuntimeError) as error:
            self.issue.emit(str(error))

    def _insert_validated(self,*,text=None,content=None):
        cursor = self.textCursor()
        insert_length = len(content.plain_text if content is not None else text)
        if len(self.region.plain_text) - len(cursor.selectedText()) + insert_length > MAX_TEXT_CHARACTERS:
            raise ValueError('Превышен размер текста')
        candidate = self.document().clone()
        trial = QTextCursor(candidate)
        trial.setPosition(cursor.anchor())
        trial.setPosition(cursor.position(),QTextCursor.MoveMode.KeepAnchor)
        fragment = QTextDocumentFragment(make_document(content)) if content is not None else None
        if fragment is not None:
            trial.insertFragment(fragment)
        else:
            trial.insertText(text,self.currentCharFormat())
        read_document(candidate,self.region)  # Validate paragraphs/runs as well as character count, atomically.
        cursor.beginEditBlock()
        if fragment is not None:
            cursor.insertFragment(fragment)
        else:
            cursor.insertText(text,self.currentCharFormat())
        cursor.endEditBlock()

    def mergeCurrentCharFormat(self, fmt):
        cursor = self.textCursor()
        if not cursor.hasSelection() and not cursor.block().text():
            cursor.mergeBlockCharFormat(fmt)
        super().mergeCurrentCharFormat(fmt)

    def copy(self):
        if not self.textCursor().hasSelection():
            return False
        try:
            mime = self.createMimeDataFromSelection()
            payload = bytes(mime.data(TEXT_MIME))
            QApplication.clipboard().setMimeData(mime)
            actual = QApplication.clipboard().mimeData()
            if actual is None or bytes(actual.data(TEXT_MIME))!=payload:
                raise ValueError('Не удалось подтвердить запись текста в буфер')
            return True
        except (ValueError,RuntimeError) as error:
            self.issue.emit(str(error))
            return False

    def cut(self):
        if self.copy():
            self.textCursor().removeSelectedText()

    def paste(self):
        try:
            mime = QApplication.clipboard().mimeData()
            if mime is not None:
                self.insertFromMimeData(mime)
        except RuntimeError as error:
            self.issue.emit(str(error))

    def event(self,event):
        from PySide6.QtCore import QEvent
        if event.type()==QEvent.Type.ShortcutOverride:
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.key() in (
                    Qt.Key.Key_A,Qt.Key.Key_C,Qt.Key.Key_X,Qt.Key.Key_V,Qt.Key.Key_Z,Qt.Key.Key_Y,
                    Qt.Key.Key_B,Qt.Key.Key_I,Qt.Key.Key_U):
                event.accept()
                return True
        return super().event(event)

    def show_menu(self,point):
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        for label,handler,enabled in [('Отменить',self.undo,self.document().isUndoAvailable()),
            ('Повторить',self.redo,self.document().isRedoAvailable()),
            ('Копировать',self.copy,self.textCursor().hasSelection()),
            ('Вырезать',self.cut,self.textCursor().hasSelection()),('Вставить',self.paste,True),
            ('Выделить всё',self.selectAll,True),('Завершить редактирование',self.finished.emit,True)]:
            action = menu.addAction(label,handler)
            action.setEnabled(enabled)
        if self.region_actions:
            menu.addSeparator()
            menu.addActions(self.region_actions)
        menu.exec(point)
        menu.deleteLater()

    def contextMenuEvent(self,event):
        self.show_menu(event.globalPos())
        event.accept()

    def keyPressEvent(self,event):
        if event.key()==Qt.Key.Key_Escape:
            self.finished.emit()
            event.accept()
            return
        for key,handler in ((QKeySequence.StandardKey.Copy,self.copy),(QKeySequence.StandardKey.Cut,self.cut),
                            (QKeySequence.StandardKey.Paste,self.paste)):
            if event.matches(key):
                handler()
                event.accept()
                return
        if event.modifiers()==Qt.KeyboardModifier.ControlModifier:
            field = {Qt.Key.Key_B:'bold',Qt.Key.Key_I:'italic',Qt.Key.Key_U:'underline'}.get(event.key())
            if field:
                from .text_qt import read_format
                from PySide6.QtGui import QTextCharFormat, QFont
                style = self.region.style.with_format(read_format(self.currentCharFormat(),self.region.style))
                fmt = QTextCharFormat()
                value = not getattr(style,field)
                if field=='bold':
                    fmt.setFontWeight(QFont.Weight.Bold if value else QFont.Weight.Normal)
                elif field=='italic':
                    fmt.setFontItalic(value)
                else:
                    fmt.setFontUnderline(value)
                self.mergeCurrentCharFormat(fmt)
                event.accept()
                return
        super().keyPressEvent(event)
