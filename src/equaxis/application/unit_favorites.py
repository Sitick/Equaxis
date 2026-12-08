"""Stable, explicit unit favorites; separate from document state and mathematics."""
import json
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractItemView, QDialog, QHBoxLayout, QListWidget, QPushButton, QVBoxLayout
from equaxis.engine import EngineError
from equaxis.qt_dialogs import parameter_buttons
from equaxis.units.parser import parse_unit_syntax

DEFAULT_FAVORITES=('m','s','kg','V','A','ohm')
KEY='application/units/favorites'


def checked_favorites(values):
    if not isinstance(values,(tuple,list)) or len(values)>32:
        raise ValueError('В избранном допускается до 32 единиц')
    result=[]
    for value in values:
        if not isinstance(value,str) or not 0<len(value)<=1024:
            raise ValueError('Недопустимая запись избранной единицы')
        parse_unit_syntax(value)
        if value not in result:
            result.append(value)
    return tuple(result)


def load_favorites(store):
    raw=store.value(KEY,'')
    try:
        if not isinstance(raw,str) or len(raw)>40000:
            return DEFAULT_FAVORITES
        return checked_favorites(json.loads(raw))
    except (ValueError,TypeError,EngineError):
        return DEFAULT_FAVORITES


def save_favorites(store,values):
    values=checked_favorites(values)
    store.setValue(KEY,json.dumps(values,ensure_ascii=False))
    return values


class FavoritesDialog(QDialog):
    def __init__(self,parent,values):
        super().__init__(parent)
        self.setWindowTitle('Избранные физические единицы')
        self.items=QListWidget()
        self.items.addItems(values)
        self.items.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        layout=QVBoxLayout(self)
        layout.addWidget(self.items)
        row=QHBoxLayout()
        for text,callback in [('Выше',lambda:self.move(-1)),('Ниже',lambda:self.move(1)),
                              ('Удалить',self.remove),('Стандартный набор',self.reset)]:
            button=QPushButton(text); button.clicked.connect(callback); row.addWidget(button)
        layout.addLayout(row)
        buttons=parameter_buttons()
        buttons.accepted.connect(self.accept); buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def move(self,delta):
        index=self.items.currentRow()
        if index>=0 and 0<=index+delta<self.items.count():
            item=self.items.takeItem(index); self.items.insertItem(index+delta,item); self.items.setCurrentRow(index+delta)

    def remove(self):
        if self.items.currentRow()>=0:
            self.items.takeItem(self.items.currentRow())

    def reset(self):
        self.items.clear(); self.items.addItems(DEFAULT_FAVORITES)

    def values(self):
        return checked_favorites([self.items.item(i).text() for i in range(self.items.count())])
