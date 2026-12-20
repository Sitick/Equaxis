"""Contextual native formatting controls; selection stays in the shared QTextEdit."""

from __future__ import annotations

from weakref import WeakMethod, ref

from PySide6.QtCore import Qt, QSignalBlocker, QSize, QTimer
from PySide6.QtGui import QAction, QFont, QTextCharFormat, QTextCursor, QTextListFormat, QTextBlockFormat, QColor, QTextFormat, QPalette
from PySide6.QtWidgets import QApplication, QFontComboBox, QDoubleSpinBox, QDialog, QFormLayout, QCheckBox, QLabel, QMenu, QToolButton, QWidgetAction

from equaxis.qt_dialogs import parameter_buttons, select_color
from equaxis.worksheet.text import TextRegion, TextStyle
from equaxis.worksheet.text_qt import char_format, read_format, ALIGNMENTS, POINT_SIZE, AUTO_COLOR
from .toolbars import toolbar
from .text_icons import text_icon


def format_delta(field,value):
    fmt = QTextCharFormat()
    if field=='family':
        fmt.setFontFamilies([value])
    elif field=='size_pt':
        fmt.setProperty(QTextFormat.Property.FontPixelSize,value*96/72)
        fmt.setProperty(POINT_SIZE,value)
    elif field=='bold':
        fmt.setFontWeight(QFont.Weight.Bold if value else QFont.Weight.Normal)
    elif field in ('italic','underline','strike'):
        {'italic':fmt.setFontItalic,'underline':fmt.setFontUnderline,'strike':fmt.setFontStrikeOut}[field](value)
    elif field=='color':
        from PySide6.QtGui import QBrush
        fmt.setProperty(AUTO_COLOR,value=='auto')
        fmt.setForeground(QBrush(Qt.BrushStyle.NoBrush) if value=='auto' else QColor(value))
    return fmt


class _ControlAction(QWidgetAction):
    """Create a real editable control in both the toolbar and its overflow menu."""
    def __init__(self,parent,factory):
        super().__init__(parent)
        self._factory = WeakMethod(factory)

    def createWidget(self,parent):
        factory = self._factory()
        return factory(parent) if factory is not None else None


class TextControls:
    def __init__(self,window):
        self._window = ref(window)
        self.editor = window.text_editor
        self.bar = toolbar(window,'text_formatting','Форматирование текста',[])
        self.bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.bar.setIconSize(QSize(20,20))
        self.bar.addAction(window.new_text_action)
        self.family_action = _ControlAction(self.bar,self._family_control)
        self.size_action = _ControlAction(self.bar,self._size_control)
        self.family_action.setText('Семейство шрифта')
        self.size_action.setText('Размер шрифта, pt')
        self.bar.addAction(self.family_action)
        self.bar.addAction(self.size_action)
        self.family = self.bar.widgetForAction(self.family_action)
        self.size = self.bar.widgetForAction(self.size_action)
        self.actions = {}
        for field,label in [('bold','Жирный'),('italic','Курсив'),('underline','Подчёркивание'),('strike','Зачёркивание')]:
            action = QAction(label,window)
            action.setObjectName('action.text.'+field)
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False,field=field:self.apply(field,checked))
            self.actions[field] = action
            self.bar.addAction(action)
        for key,label,callback in [('color','Выбрать цвет текста…',self.color),('auto_color','Автоматический цвет по теме',lambda:self.apply('color','auto')),
            ('clear','Очистить форматирование',self.clear),('bullet','Маркированный список',lambda:self.list('bullet')),
            ('number','Нумерованный список',lambda:self.list('number')),('no_list','Без списка',lambda:self.list(None)),
            ('indent','Увеличить отступ',lambda:self.indent(1)),('outdent','Уменьшить отступ',lambda:self.indent(-1))]:
            action = QAction(label,window)
            action.setObjectName('action.text.'+key)
            action.triggered.connect(callback)
            self.actions[key] = action
        for key,label in [('left','Слева'),('center','По центру'),('right','Справа'),('justify','По ширине')]:
            action = QAction(label,window)
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False,key=key:self.align(key))
            self.actions[key] = action
        for key in ('auto_color','color','bullet','number','no_list'):
            self.actions[key].setCheckable(True)
        self.color_action,self.color_menu = self._menu('color','Цвет текста',
            [self.actions['auto_color'],self.actions['color']])
        self.background_action,self.background_menu = self._menu('background','Фон текстовой области',
            [window.text_transparent_action,window.text_background_action])
        window.text_transparent_action.setCheckable(True)
        self.bar.addAction(self.actions['clear'])
        self.alignment_action,self.alignment_menu = self._menu('alignment','Выравнивание',
            [self.actions[key] for key in ALIGNMENTS])
        self.list_action,self.list_menu = self._menu('lists','Списки и отступы',
            [self.actions[key] for key in ('bullet','number','no_list','indent','outdent')])
        self.shortcuts = {'bold':'Ctrl+B','italic':'Ctrl+I','underline':'Ctrl+U'}
        for key,action in self.actions.items():
            action.setToolTip(action.text()+(f' ({self.shortcuts[key]})' if key in self.shortcuts else ''))
        window.new_text_action.setToolTip('Создать текстовую область (Ctrl+T)')
        self.editor.selectionChanged.connect(self.sync)
        self.editor.currentCharFormatChanged.connect(self.sync)
        self.editor.cursorPositionChanged.connect(self.sync)
        for action in self.bar.actions():
            widget = self.bar.widgetForAction(action)
            if widget is not None and widget not in (self.family,self.size):
                widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.update_icons()

    @property
    def window(self):
        return self._window()

    def _family_control(self,parent):
        control = QFontComboBox(parent)
        control.setMaximumWidth(155)
        control.setToolTip('Семейство шрифта')
        control.setAccessibleName('Семейство шрифта текста')
        if hasattr(self,'family'):
            control.setCurrentFont(self.family.currentFont())
            if self.family.currentIndex()<0:
                control.setCurrentIndex(-1)
        control.activated.connect(lambda index:self.apply('family',control.currentFont().family()))
        return control

    def _size_control(self,parent):
        control = QDoubleSpinBox(parent)
        control.setRange(1,288)
        control.setDecimals(1)
        control.setKeyboardTracking(False)
        control.setSuffix(' pt')
        control.setMaximumWidth(88)
        control.setAccessibleName('Размер шрифта текста, pt')
        if hasattr(self,'size'):
            control.setValue(self.size.value())
            if self.size.property('mixed'):
                control.lineEdit().clear()
        control.valueChanged.connect(lambda value:self.apply('size_pt',value))
        return control

    def _menu(self,key,title,actions):
        menu = QMenu(title,self.bar)
        menu.setObjectName('menu.text.'+key)
        menu.addActions(actions)
        action = QAction(title,self.window)
        action.setObjectName('action.text.menu.'+key)
        action.setMenu(menu)
        self.bar.addAction(action)
        button = self.bar.widgetForAction(action)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        button.setAccessibleName(title)
        menu.aboutToHide.connect(lambda:QTimer.singleShot(0,menu,self._restore_focus))
        return action,menu

    def _restore_focus(self):
        if QApplication.activeModalWidget() is None and QApplication.activePopupWidget() is None:
            if self.window.editing_text:
                self.editor.setFocus()
            elif self.window.active_region_id is None:
                self.window.view.setFocus()

    def update_icons(self):
        foreground = self.window.palette().color(QPalette.ColorRole.WindowText)
        self.bar.setPalette(self.window.palette())
        for menu in (self.color_menu,self.background_menu,self.alignment_menu,self.list_menu):
            menu.setPalette(self.window.palette())
        self.window.new_text_action.setIcon(text_icon('new_text',foreground))
        for key,action in self.actions.items():
            name = 'color' if key=='auto_color' else key
            action.setIcon(text_icon(name,foreground))
        self.window.text_background_action.setIcon(text_icon('background',foreground))
        self.window.text_transparent_action.setIcon(text_icon('background',foreground))
        self.sync()

    def apply(self,field,value):
        if not self.window.editing_text:
            return
        cursor = self.editor.textCursor()
        cursor.beginEditBlock()
        self.editor.mergeCurrentCharFormat(format_delta(field,value))
        cursor.endEditBlock()
        self.editor.setFocus()
        self.sync()

    def clear(self):
        if self.window.editing_text:
            self.editor.mergeCurrentCharFormat(char_format(self.editor.region.style))
            self.editor.setFocus()

    def color(self):
        current = self.editor.currentCharFormat().foreground().color()
        color = select_color(current, self.window, "Цвет текста")
        if color.isValid():
            self.apply('color',color.name())
        self.sync()
        self._restore_focus()

    def align(self,key):
        if not self.window.editing_text:
            return
        fmt = QTextBlockFormat()
        fmt.setAlignment(ALIGNMENTS[key])
        self.editor.textCursor().mergeBlockFormat(fmt)
        self.editor.setFocus()
        self.sync()

    def blocks(self):
        cursor = self.editor.textCursor()
        begin,end = cursor.selectionStart(),cursor.selectionEnd()
        block = self.editor.document().findBlock(begin)
        while block.isValid() and block.position()<=end:
            if block.position()==end and end>begin:
                break
            yield block
            block = block.next()

    def list(self,kind):
        if not self.window.editing_text:
            return
        cursor = self.editor.textCursor()
        cursor.beginEditBlock()
        if kind:
            fmt = QTextListFormat()
            fmt.setStyle(QTextListFormat.Style.ListDisc if kind=='bullet' else QTextListFormat.Style.ListDecimal)
            fmt.setIndent(1)
            cursor.createList(fmt)
        else:
            for block in tuple(self.blocks()):
                if block.textList():
                    block.textList().remove(block)
                local = QTextCursor(block)
                fmt = local.blockFormat()
                fmt.setIndent(0)
                local.setBlockFormat(fmt)
        cursor.endEditBlock()
        self.editor.setFocus()
        self.sync()

    def indent(self,delta):
        if not self.window.editing_text:
            return
        cursor = self.editor.textCursor()
        cursor.beginEditBlock()
        # Change only selected list items, never their unselected siblings.
        groups = {}
        for block in tuple(self.blocks()):
            local = QTextCursor(block)
            if block.textList():
                listing = block.textList()
                fmt = listing.format()
                fmt.setIndent(max(1,min(8,fmt.indent()+delta)))
                key = listing.objectIndex()
                if key in groups:
                    groups[key].add(block)
                else:
                    groups[key] = local.createList(fmt)
            else:
                fmt = block.blockFormat()
                fmt.setIndent(max(0,min(8,fmt.indent()+delta)))
                local.setBlockFormat(fmt)
        cursor.endEditBlock()
        self.editor.setFocus()
        self.sync()

    def _character_styles(self) -> list[TextStyle]:
        if not self.window.editing_text:
            return [self.window.document.text_defaults]
        style = self.editor.region.style
        cursor = self.editor.textCursor()
        formats = []
        if cursor.hasSelection():
            start, end = cursor.selectionStart(), cursor.selectionEnd()
            block = self.editor.document().findBlock(start)
            while block.isValid() and block.position() < end:
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if (fragment.isValid() and fragment.position() < end
                            and fragment.position() + fragment.length() > start):
                        formats.append(style.with_format(read_format(fragment.charFormat(), style)))
                    iterator += 1
                block = block.next()
        return formats or [style.with_format(read_format(self.editor.currentCharFormat(), style))]

    def sync(self,*args):
        active = self.window.editing_text
        self.family.setEnabled(active)
        self.size.setEnabled(active)
        self.family_action.setEnabled(active)
        self.size_action.setEnabled(active)
        for action in self.actions.values():
            action.setEnabled(active)
        self.color_action.setEnabled(active)
        self.alignment_action.setEnabled(active)
        self.list_action.setEnabled(active)
        selected = [self.window.document.region(key) for key in self.window.session.selected_ids]
        backgrounds = {region.background for region in selected if isinstance(region,TextRegion)}
        self.background_action.setEnabled(bool(backgrounds))
        self.window.text_transparent_action.setChecked(backgrounds=={None})
        background = next(iter(backgrounds)) if len(backgrounds)==1 else None
        self.background_action.setToolTip('Фон текстовой области: '+
            ('смешанный' if len(backgrounds)>1 else background or 'прозрачный'))
        foreground = self.window.palette().color(QPalette.ColorRole.WindowText)
        self.background_action.setIcon(text_icon('background',foreground,background))
        formats = self._character_styles()
        for field in ('bold','italic','underline','strike'):
            values = {getattr(fmt,field) for fmt in formats}
            action = self.actions[field]
            blocker = QSignalBlocker(action)
            action.setChecked(values=={True})
            action.setProperty('mixed',len(values)>1)
            action.setToolTip(action.text()+(f' ({self.shortcuts[field]})' if field in self.shortcuts else '')+
                              (' — смешанное форматирование' if len(values)>1 else ''))
        family = {fmt.family for fmt in formats}
        size = {fmt.size_pt for fmt in formats}
        blockers = [QSignalBlocker(self.family),QSignalBlocker(self.size)]
        if len(family)==1:
            family_name = next(iter(family))
            if self.family.currentIndex() < 0 or self.family.currentFont().family() != family_name:
                self.family.setCurrentFont(QFont(family_name))
        else:
            self.family.setCurrentIndex(-1)
        if len(size)==1:
            self.size.setProperty('mixed',False)
            self.size.setToolTip('Размер текста, pt')
            self.size.setValue(next(iter(size)))
        else:
            self.size.setProperty('mixed',True)
            self.size.setToolTip('Смешанный размер текста')
            self.size.lineEdit().clear()
        blocks = tuple(self.blocks()) if active else ()
        alignments = {block.blockFormat().alignment() for block in blocks} or {ALIGNMENTS['left']}
        for key in ALIGNMENTS:
            self.actions[key].setChecked(len(alignments)==1 and bool(next(iter(alignments)) & ALIGNMENTS[key]))
            self.actions[key].setProperty('mixed',len(alignments)>1)
        alignment = next((key for key in ALIGNMENTS if self.actions[key].isChecked()),'left')
        self.alignment_action.setIcon(text_icon(alignment,foreground))
        self.alignment_action.setProperty('mixed',len(alignments)>1)
        self.alignment_action.setToolTip('Выравнивание: '+('смешанное' if len(alignments)>1 else self.actions[alignment].text().lower()))
        kinds = {('number' if block.textList().format().style()==QTextListFormat.Style.ListDecimal else 'bullet')
                 if block.textList() else 'no_list' for block in blocks} or {'no_list'}
        for key in ('bullet','number','no_list'):
            self.actions[key].setChecked(kinds=={key})
        kind = next(iter(kinds)) if len(kinds)==1 else 'bullet'
        self.list_action.setIcon(text_icon(kind,foreground))
        self.list_action.setProperty('mixed',len(kinds)>1)
        self.list_action.setToolTip('Списки и отступы'+(' — смешанное оформление' if len(kinds)>1 else ''))
        colors = {fmt.color for fmt in formats}
        self.actions['color'].setProperty('mixed',len(colors)>1)
        color = next(iter(colors)) if len(colors)==1 else None
        self.actions['auto_color'].setChecked(colors=={'auto'})
        self.actions['color'].setChecked(len(colors)==1 and color!='auto')
        self.color_action.setProperty('mixed',len(colors)>1)
        self.color_action.setIcon(text_icon('color',foreground,color if color!='auto' else None))
        self.color_action.setToolTip('Цвет текста: '+('смешанный' if len(colors)>1 else
            'автоматический по теме' if color=='auto' else color))
        self.actions['color'].setText('Выбрать цвет текста…'+(' ('+color+')' if color and color!='auto' else ''))
        for control in self.family_action.createdWidgets():
            if control is not self.family:
                blocker = QSignalBlocker(control)
                control.setCurrentFont(self.family.currentFont())
                if self.family.currentIndex()<0:
                    control.setCurrentIndex(-1)
        for control in self.size_action.createdWidgets():
            if control is not self.size:
                blocker = QSignalBlocker(control)
                control.setValue(self.size.value())
                if self.size.property('mixed'):
                    control.lineEdit().clear()


class TextDefaultsDialog(QDialog):
    def __init__(self, parent, style: TextStyle, *, for_new_documents: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Настройки программы" if for_new_documents else "Общий стиль текста документа")
        self.original = style
        self.family = QFontComboBox()
        self.family.setCurrentFont(QFont(style.family))
        self.size = QDoubleSpinBox()
        self.size.setRange(1,288)
        self.size.setValue(style.size_pt)
        self.flags = {}
        form = QFormLayout(self)
        if for_new_documents:
            form.addRow(QLabel("Стиль текста новых документов"))
        form.addRow('Шрифт',self.family)
        form.addRow('Размер, pt',self.size)
        for key,label in [('bold','Жирный'),('italic','Курсив'),('underline','Подчёркивание'),('strike','Зачёркивание')]:
            box = QCheckBox(label)
            box.setChecked(getattr(style,key))
            self.flags[key] = box
            form.addRow(box)
        self.color = style.color
        self.color_button = QToolButton(self)
        self.color_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.color_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.color_button.setToolTip('Цвет текста: автоматический по теме или выбранный цвет')
        self.color_menu = QMenu(self.color_button)
        self.color_button.setMenu(self.color_menu)
        self.auto_color_action = self.color_menu.addAction('Автоматический цвет по теме',lambda:self.set_color('auto'))
        self.choose_color_action = self.color_menu.addAction('Выбрать цвет текста…',self.choose_color)
        self.auto_color_action.setCheckable(True)
        self.choose_color_action.setCheckable(True)
        self.set_color(style.color)
        form.addRow('Цвет текста',self.color_button)
        buttons = parameter_buttons()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def choose_color(self):
        initial = self.palette().color(QPalette.ColorRole.Text) if self.color=='auto' else QColor(self.color)
        color = select_color(initial, self, "Цвет текста")
        if color.isValid():
            self.set_color(color.name())
        else:
            self.set_color(self.color)

    def set_color(self,color):
        # Changing a colour must never rebuild the other controls from the original style.
        self.color = color
        self.color_button.setText('Автоматический по теме' if color=='auto' else color)
        self.color_button.setIcon(text_icon('color',self.palette().color(QPalette.ColorRole.WindowText),
                                            None if color=='auto' else color))
        self.auto_color_action.setChecked(color=='auto')
        self.choose_color_action.setChecked(color!='auto')

    def value(self):
        return TextStyle(family=self.family.currentFont().family(),size_pt=self.size.value(),color=self.color,
                         **{key:box.isChecked() for key,box in self.flags.items()})
