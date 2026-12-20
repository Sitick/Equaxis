"""Qt-free worksheet selection, transient gestures and document transactions."""

from dataclasses import dataclass, replace
from enum import StrEnum

from equaxis.math_editor.editing import EditorState
from equaxis.math_editor.model import EMPTY, Address, toggle_solver_layout

from .geometry import snap_position
from .model import Region, Worksheet
from .regions import MathRegion, Position
from .text import MAX_TEXT_WIDTH_MM, MIN_TEXT_WIDTH_MM, TextRegion
from .plot import MAX_PLOT_SIZE_MM, MIN_PLOT_HEIGHT_MM, MIN_PLOT_WIDTH_MM, PlotRegion
from .image import ImageRegion
from .history import DocumentChange, DocumentCommand, DocumentHistory
from .movement import group_translation, snap_extent
from .pages import PageSettings
from .settings import DEFAULT_DEBOUNCE_MS, validate_debounce_ms


class Interaction(StrEnum):
    NAVIGATION = "navigation"
    INSERTION = "insertion"
    SELECTED = "selected"
    EDITING = "editing"
    MULTI_SELECTED = "multi_selected"
    MARQUEE = "marquee"
    MOVING = "moving"
    RESIZING = "resizing"


class CommandContext(StrEnum):
    CONTENT = "content"
    REGIONS = "regions"
    INSERTION = "insertion"
    NAVIGATION = "navigation"
    GESTURE = "gesture"


@dataclass(frozen=True)
class RegionEdit:
    before: Region | None
    after: Region | None


@dataclass(frozen=True)
class SavePoint:
    state: int
    settings: tuple


class WorksheetSession:
    def __init__(self, document: Worksheet, *, debounce_ms: int = DEFAULT_DEBOUNCE_MS) -> None:
        validate_debounce_ms(debounce_ms)
        self.document = document
        self.debounce_ms = debounce_ms
        self.mode = Interaction.NAVIGATION
        self.insertion: Position | None = None
        self.bypass_snap = False
        self.selected_id: str | None = None
        self.active_id: str | None = None
        self.states: dict[str, EditorState] = {}
        self._before: MathRegion | None = None
        self.history = DocumentHistory()
        self.revision = 0
        self._change: DocumentChange | None = None
        self._regions_before: tuple[Region, ...] = document.regions
        self._move_regions: tuple[Region, ...] = ()
        self.move_positions: dict[str, Position] = {}
        self._gesture_selection: tuple[str, ...] = ()
        self._gesture_insertion: Position | None = None
        self._marquee_additive = False
        self._committed_regions = document.regions
        self._saved_point: SavePoint | None = self.save_point()

    def _persistent_settings(self):
        document = self.document
        return (document.title, document.grid.step_mm, document.pages, document.calculation,
                document.row_height_mm, document.display, document.text_defaults)

    @property
    def is_modified(self) -> bool:
        return (self._saved_point != self.save_point() or self.document.regions != self._committed_regions)

    def recovery_document(self) -> Worksheet | None:
        if not self.is_modified:
            return None
        if self.active_id is not None and self._before is None:
            region = self.document.region(self.active_id)
            if self._empty_new_region(region):
                regions = tuple(item for item in self.document.regions if item.id != region.id)
                if self._saved_point == self.save_point() and regions == self._committed_regions:
                    return None
                return replace(self.document, regions=regions)
        return self.document

    @staticmethod
    def _empty_new_region(region: MathRegion | TextRegion) -> bool:
        return not region.plain_text.strip() if isinstance(region, TextRegion) else region.tree == EMPTY

    def save_point(self) -> SavePoint:
        return SavePoint(self.history.state, self._persistent_settings())

    def mark_saved(self, point: SavePoint | None = None, *, regions=None) -> None:
        if point is None:
            if self.active_id is not None or self.context == CommandContext.GESTURE:
                raise ValueError("Finish the active operation before setting a save checkpoint")
            point = self.save_point()
            self._committed_regions = self.document.regions
        elif point == self.save_point() and regions is self.document.regions:
            self._committed_regions = regions
        self._saved_point = point

    def mark_recovered(self) -> None:
        self._saved_point = None

    @property
    def selected_id(self) -> str | None:
        return self.selected_ids[-1] if self.selected_ids else None

    @selected_id.setter
    def selected_id(self, identifier: str | None) -> None:
        self.selected_ids = (identifier,) if identifier is not None else ()

    @property
    def context(self) -> CommandContext:
        if self.mode in (Interaction.MOVING, Interaction.MARQUEE, Interaction.RESIZING):
            return CommandContext.GESTURE
        if self.active_id is not None:
            return CommandContext.CONTENT
        if self.selected_ids:
            return CommandContext.REGIONS
        if self.insertion is not None:
            return CommandContext.INSERTION
        return CommandContext.NAVIGATION

    def _selection_mode(self) -> None:
        self.mode = (Interaction.MULTI_SELECTED if len(self.selected_ids) > 1 else
                     Interaction.SELECTED if self.selected_ids else
                     Interaction.INSERTION if self.insertion is not None else Interaction.NAVIGATION)

    def select_many(self, identifiers, *, additive: bool = False) -> None:
        wanted = set(identifiers)
        if additive:
            wanted.update(self.selected_ids)
        self.selected_ids = tuple(r.id for r in self.document.regions_in_storage_order(wanted))
        self.insertion = None
        self._selection_mode()

    def _record(self, before: tuple[Region, ...], label: str) -> None:
        command = self.history.record(before, self.document.regions, label)
        if command is not None:
            self._changed(command)

    def _changed(self, command: DocumentCommand, direction: str = "forward") -> None:
        if self.active_id is None:
            self._regions_before = self._committed_regions = self.document.regions
        self.revision += 1
        self._change = DocumentChange(command, self.revision, direction)

    def take_change(self) -> DocumentChange | None:
        result, self._change = self._change, None
        return result

    def set_pages(self, pages: PageSettings) -> None:
        self.set_settings("Изменить параметры страницы", pages=pages)

    def _apply_settings(self, fields) -> Worksheet:
        fields = dict(fields)
        debounce_ms = fields.pop("debounce_ms", self.debounce_ms)
        validate_debounce_ms(debounce_ms)
        if "grid_step_mm" in fields:
            fields["grid"] = replace(self.document.grid, step_mm=fields.pop("grid_step_mm"))
        document = replace(self.document, **fields) if fields else self.document
        self.debounce_ms = debounce_ms
        return document

    def set_settings(self, label: str, **fields) -> None:
        if self.context == CommandContext.GESTURE:
            raise ValueError("Сначала завершите перемещение или выделение.")
        if fields.keys() - {"calculation", "row_height_mm", "display", "text_defaults", "pages", "grid_step_mm", "debounce_ms"}:
            raise ValueError("Unknown worksheet setting")
        session_settings = {"grid_step_mm": self.document.grid.step_mm, "debounce_ms": self.debounce_ms}
        before = tuple((key, value) for key in fields
                       if (value := session_settings[key] if key in session_settings else getattr(self.document, key)) != fields[key])
        if not before:
            return
        after = tuple((key, fields[key]) for key, _ in before)
        self.document = self._apply_settings(after)
        # The active editor owns its pending region changes until it is committed.
        regions = self._regions_before if self.active_id is not None else self.document.regions
        command = self.history.record(regions, regions, label, before_settings=before, after_settings=after,
                                      affects_file=any(key != "debounce_ms" for key, _ in before))
        self._changed(command)

    def finish(self) -> RegionEdit | None:
        if self.active_id is None:
            return None
        identifier = self.active_id
        after = self.document.region(identifier)
        before = self._before
        if before is None and self._empty_new_region(after):
            self.document = self.document.remove_region(identifier)
            self.states.pop(identifier, None)
            after = None
        self.active_id = None
        self._before = None
        self.selected_id = identifier if after is not None else None
        self.mode = Interaction.SELECTED if after is not None else Interaction.NAVIGATION
        self._record(self._regions_before, "Создать область" if before is None else "Изменить текст" if isinstance(after,TextRegion) else "Изменить формулу")
        self._regions_before = self.document.regions
        return RegionEdit(before, after) if before != after else None

    def place(self, position: Position, *, bypass_snap: bool = False) -> None:
        self.finish()
        self.insertion = position
        self.bypass_snap = bypass_snap
        self.selected_id = None
        self.mode = Interaction.INSERTION

    def select(self, identifier: str, *, toggle: bool = False) -> None:
        self.finish()
        self.document.region(identifier)
        wanted = set(self.selected_ids) if toggle else set()
        if toggle and identifier in wanted:
            wanted.remove(identifier)
        else:
            wanted.add(identifier)
        self.select_many(wanted)

    def begin(self, identifier: str) -> EditorState:
        if self.active_id == identifier:
            return self.states[identifier]
        self.finish()
        region = self.document.region(identifier)
        state = self.states.get(identifier)
        if state is None or state.tree != region.tree:
            state = EditorState.start(region.tree)
        self.states[identifier] = state
        self._before = region
        self._regions_before = self.document.regions
        self.insertion = None
        self.active_id = self.selected_id = identifier
        self.mode = Interaction.EDITING
        return state

    def create(self) -> EditorState:
        if self.mode != Interaction.INSERTION or self.insertion is None:
            raise ValueError("Set an insertion point before creating a region")
        position = snap_position(self.insertion, self.document.grid, bypass=self.bypass_snap)
        before = self.document.regions
        region = MathRegion.from_tree(position=position)
        self.document = self.document.add_region(region)
        state = self.begin(region.id)
        self._before = None
        self._regions_before = before
        return state

    def begin_text(self, identifier: str) -> TextRegion:
        if self.active_id == identifier:
            return self.document.region(identifier)
        self.finish()
        region = self.document.region(identifier)
        if not isinstance(region,TextRegion):
            raise ValueError('Ожидается текстовая область')
        self._before = region
        self._regions_before = self.document.regions
        self.active_id = self.selected_id = identifier
        self.insertion = None
        self.mode = Interaction.EDITING
        return region

    def create_text(self) -> TextRegion:
        if self.insertion is None:
            raise ValueError('Установите точку вставки')
        self.finish()
        before = self.document.regions
        region = TextRegion(position=snap_position(self.insertion,self.document.grid,bypass=self.bypass_snap),
                            style=self.document.text_defaults)
        self.document = self.document.add_region(region)
        self.begin_text(region.id)
        self._before = None
        self._regions_before = before
        return region

    def update_text(self, region: TextRegion) -> bool:
        if region.id != self.active_id:
            raise ValueError('Нет активного текста')
        previous = self.document.region(region.id)
        if not isinstance(previous, TextRegion):
            raise ValueError('Нет активного текста')
        if region == previous:
            return False
        self.document = self.document.replace_region(region)
        return True

    def change_text_region(self, identifier, **fields):
        self.change_text_regions((identifier,),**fields)

    def change_text_regions(self, identifiers, **fields):
        self.finish()
        identifiers = frozenset(identifiers)
        selected = self.document.regions_in_storage_order(identifiers)
        for region in selected:
            if not isinstance(region, TextRegion):
                raise ValueError('Ожидается текстовая область')
        if not selected:
            return
        before = self.document.regions
        self.document = self.document.replace_regions(tuple(replace(region, **fields) for region in selected))
        self._record(before,'Оформить текстовую область')

    def change_plot(self, region: PlotRegion) -> None:
        self.finish()
        if not isinstance(self.document.region(region.id), PlotRegion):
            raise ValueError("Ожидается графическая область")
        before = self.document.regions
        self.document = self.document.replace_region(region)
        self._record(before, "Изменить параметры графика")

    def begin_resize(self,identifier):
        self.finish()
        region = self.document.region(identifier)
        if not isinstance(region, (TextRegion, PlotRegion, ImageRegion)):
            raise ValueError("Область не поддерживает изменение размера")
        self._resize_region = region
        self._resize_preview = region
        self.mode = Interaction.RESIZING

    def preview_size(self, width, height, bypass=False, *, pages=None, margin_tolerance=0):
        if self.mode != Interaction.RESIZING:
            raise ValueError("Нет изменения размера")
        region = self._resize_region
        grid = self.document.grid
        x, y = region.position.x_mm, region.position.y_mm
        if isinstance(region, PlotRegion):
            width = snap_extent(x, width, MIN_PLOT_WIDTH_MM, MAX_PLOT_SIZE_MM, grid, axis=0, bypass=bypass,
                                pages=pages, margin_tolerance=margin_tolerance)
            height = snap_extent(y, height, MIN_PLOT_HEIGHT_MM, MAX_PLOT_SIZE_MM, grid, axis=1, bypass=bypass,
                                 pages=pages, margin_tolerance=margin_tolerance)
            self._resize_preview = replace(region, width_mm=width, height_mm=height)
        elif isinstance(region, ImageRegion):
            # Project the two-dimensional drag onto the image's fixed aspect ratio.
            aspect = region.aspect
            extent = (width + height * aspect) / (1 + aspect**2)
            width = snap_extent(x, extent, region.minimum_width, region.maximum_width, grid, axis=0, bypass=bypass,
                                pages=pages, margin_tolerance=margin_tolerance)
            self._resize_preview = replace(region, width_mm=width)
        else:
            width = snap_extent(x, width, MIN_TEXT_WIDTH_MM, MAX_TEXT_WIDTH_MM, grid, axis=0, bypass=bypass)
            self._resize_preview = replace(region, width_mm=width)
        return self._resize_preview

    def commit_width(self) -> Region | None:
        if self.mode == Interaction.RESIZING:
            before = self.document.regions
            region = self._resize_preview
            self.document = self.document.replace_region(region)
            label = {
                "plot": "Изменить размер графика", "image": "Изменить размер изображения",
                "text": "Изменить ширину текста",
            }[region.kind]
            self._record(before, label)
            self._resize_region = self._resize_preview = None
            self._selection_mode()
            return region
        return None

    def update(self, state: EditorState) -> bool:
        if self.active_id is None:
            raise ValueError("No active mathematical region")
        previous = self.states[self.active_id]
        self.states[self.active_id] = state
        if state.tree is previous.tree:
            return False
        region = self.document.region(self.active_id)
        if state.tree == region.tree:
            return False
        edited = region.with_tree(state.tree)
        if edited == region:
            return False
        self.document = self.document.replace_region(edited)
        return True

    def cancel(self) -> None:
        if self.active_id is None:
            return
        identifier = self.active_id
        before = self._before
        if before is None:
            self.document = self.document.remove_region(identifier)
            self.states.pop(identifier, None)
        else:
            self.document = self.document.replace_region(before)
            if isinstance(before,MathRegion):
                self.states[identifier] = EditorState.start(before.tree)
        self.active_id = self._before = None
        self.selected_id = identifier if before is not None else None
        self.mode = Interaction.SELECTED if before is not None else Interaction.NAVIGATION
        self._regions_before = self.document.regions

    def clear_selection(self) -> None:
        self.cancel_gesture()
        self.finish()
        self.insertion = None
        self.selected_id = None
        self.mode = Interaction.NAVIGATION

    def select_all(self) -> None:
        self.select_many(r.id for r in self.document.regions)

    def begin_move(self) -> None:
        if self.active_id is not None or not self.selected_ids:
            raise ValueError("Select document regions before moving")
        self._gesture_selection = self.selected_ids
        self._gesture_insertion = self.insertion
        self._move_regions = self.document.regions_in_storage_order(self.selected_ids)
        self.move_positions = {r.id: r.position for r in self._move_regions}
        self.mode = Interaction.MOVING

    def preview_move(self, dx: float, dy: float, *, bypass_snap: bool = False,
                     margin_tolerance: float = 0) -> dict[str, Position]:
        if self.mode != Interaction.MOVING:
            raise ValueError("No move gesture")
        self.move_positions = group_translation(self._move_regions, dx, dy, self.document.grid,
                                               bypass_snap=bypass_snap, pages=self.document.pages,
                                               margin_tolerance=margin_tolerance)
        return self.move_positions

    def commit_move(self) -> None:
        if self.mode != Interaction.MOVING:
            return
        before = self.document.regions
        moved = tuple(replace(r, position=self.move_positions[r.id]) for r in self._move_regions
                      if r.position != self.move_positions[r.id])
        if moved:
            self.document = self.document.replace_regions(moved)
        self._move_regions = ()
        self.move_positions = {}
        self._selection_mode()
        self._record(before, "Переместить области")

    def begin_marquee(self, *, additive: bool = False) -> None:
        if self.active_id is not None:
            raise ValueError("Finish formula editing before selecting regions")
        self._gesture_selection = self.selected_ids
        self._gesture_insertion = self.insertion
        self._marquee_additive = additive
        self.insertion = None
        self.mode = Interaction.MARQUEE

    def preview_marquee(self, identifiers) -> None:
        if self.mode != Interaction.MARQUEE:
            raise ValueError("No selection gesture")
        wanted = set(identifiers)
        if self._marquee_additive:
            wanted.update(self._gesture_selection)
        self.select_many(wanted)
        self.mode = Interaction.MARQUEE

    def finish_marquee(self) -> None:
        if self.mode == Interaction.MARQUEE:
            self._selection_mode()

    def cancel_gesture(self) -> None:
        if self.mode == Interaction.RESIZING:
            self._resize_region = self._resize_preview = None
            self._selection_mode()
            return
        if self.mode not in (Interaction.MOVING, Interaction.MARQUEE):
            return
        self.selected_ids = self._gesture_selection
        self.insertion = self._gesture_insertion
        self.move_positions = {}
        self._move_regions = ()
        self._selection_mode()

    def delete_selected(self, label: str = "Удалить области") -> None:
        if self.context != CommandContext.REGIONS:
            return
        before = self.document.regions
        removed = set(self.selected_ids)
        self.document = replace(self.document, regions=tuple(r for r in before if r.id not in removed))
        for identifier in removed:
            self.states.pop(identifier, None)
        self.selected_id = None
        self._selection_mode()
        self._record(before, label)

    def insert_regions(self, regions: tuple[Region, ...], label: str = "Вставить области") -> None:
        if self.active_id is not None or self.context == CommandContext.GESTURE:
            raise ValueError("Finish the active operation before pasting regions")
        before = self.document.regions
        self.document = replace(self.document, regions=(*before, *regions))
        self.select_many(r.id for r in regions)
        self._record(before, label)

    def set_region_display(self, identifier: str, display) -> None:
        if self.context == CommandContext.GESTURE or self.active_id is not None and self.active_id != identifier:
            raise ValueError("Finish the active operation before changing result settings")
        before = self.document.regions
        self.document = self.document.replace_region(replace(self.document.region(identifier), display=display))
        if self.active_id is None:
            self._record(before, "Изменить представление результата")

    def set_math_enabled(self, identifier: str, enabled: bool) -> None:
        if self.active_id is not None or self.context == CommandContext.GESTURE:
            raise ValueError("Finish the active operation before changing calculation state")
        region = self.document.region(identifier)
        if not isinstance(region, MathRegion):
            raise ValueError("Ожидается математическая область")
        before = self.document.regions
        self.document = self.document.replace_region(replace(region, enabled=enabled))
        self._record(before, "Включить вычисление" if enabled else "Отключить вычисление")

    def prune_result_cell_units(self, discarded) -> bool:
        if not discarded or self.context in (CommandContext.GESTURE, CommandContext.CONTENT):
            return False
        before = self.document.regions
        after = list(before)
        for index, region in enumerate(before):
            if isinstance(region, MathRegion) and (positions := discarded.get(region.id)):
                kept = tuple((row, col, unit) for row, col, unit in region.display.cell_units
                             if (row, col) not in positions)
                if kept != region.display.cell_units:
                    after[index] = replace(region, display=replace(region.display, cell_units=kept))
        return self._amend_regions(tuple(after))

    def prune_plot_pins(self, identifiers) -> bool:
        if not identifiers or self.context in (CommandContext.GESTURE, CommandContext.CONTENT):
            return False
        return self._amend_regions(tuple(
            replace(region, view_state=replace(region.view_state, pin=None))
            if isinstance(region, PlotRegion) and region.id in identifiers else region
            for region in self.document.regions
        ))

    def _amend_regions(self, after: tuple[Region, ...]) -> bool:
        before = self.document.regions
        if before == after:
            return False
        self.document = replace(self.document, regions=after)
        command = self.history.amend_current_regions(before, after)
        if self._change is not None:
            pending = self._change.command
            if self._change.direction == "undo":
                command = replace(pending, before=after, before_state=command.after_state)
            else:
                command = replace(pending, after=after, after_state=command.after_state)
        self._changed(command, self._change.direction if self._change is not None else "forward")
        return True

    def set_math_source(self, identifier: str, source: str) -> None:
        if self.active_id is not None or self.context == CommandContext.GESTURE:
            raise ValueError("Finish the active operation before editing source")
        region = self.document.region(identifier)
        if not isinstance(region, MathRegion) or region.draft is not None:
            raise ValueError("The region does not contain a source string")
        before = self.document.regions
        layout = region.structured_solvers if source == region.source else ()
        self.document = self.document.replace_region(replace(region, source=source, structured_solvers=layout))
        self.states.pop(identifier, None)
        self._record(before, "Изменить исходную строку формулы")

    def toggle_solver_layout(self, identifier: str, address: Address) -> None:
        if self.active_id is not None or self.context == CommandContext.GESTURE:
            raise ValueError("Finish the active operation before changing formula presentation")
        region = self.document.region(identifier)
        if not isinstance(region, MathRegion):
            raise ValueError("Ожидается математическая область")
        tree = toggle_solver_layout(region.tree, address)
        if tree is not region.tree:
            before = self.document.regions
            self.document = self.document.replace_region(region.with_tree(tree))
            self.states.pop(identifier, None)
            self._record(before, "Изменить отображение решателя")

    def undo_document(self) -> DocumentCommand | None:
        return self._history_step(False)

    def redo_document(self) -> DocumentCommand | None:
        return self._history_step(True)

    def _history_step(self, forward: bool) -> DocumentCommand | None:
        if self.active_id is not None or self.context == CommandContext.GESTURE:
            raise ValueError("Document history is unavailable during an active operation")
        command = self.history.redo(self.document.regions) if forward else self.history.undo(self.document.regions)
        if command is None:
            return None
        regions = command.after if forward else command.before
        if command.before_settings:
            self.document = self._apply_settings(command.after_settings if forward else command.before_settings)
            self.document = replace(self.document, regions=regions)
            self._changed(command, "redo" if forward else "undo")
            return command
        self.document = replace(self.document, regions=regions)
        valid = {r.id for r in self.document.regions}
        self.states = {key: value for key, value in self.states.items() if key in valid}
        self.select_many(command.affected_ids & valid)
        self._changed(command, "redo" if forward else "undo")
        return command
