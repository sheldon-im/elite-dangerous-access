"""Shared 4-way ``Left Alt + Arrow`` review cursor for non-focusable UI surfaces.

Keeps PR #65's ``LineReader`` intact for 1D text reading while allowing any
screen (Details pop-ups, Outfitting/Market spec comparison grids, or custom 3D
views) to plug into ``DashboardKeyGate`` and ``HotkeysMixin`` without modifying
them. Unused axes return ``False`` so those arrows continue passing untouched
to Elite Dangerous.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from .line_reader import LineReader

ReviewAxis = Literal['vertical', 'horizontal']


@dataclass(frozen=True)
class ReviewAxes:
    """Axes claimed by a review surface and whether holding a key repeats."""

    vertical: bool = False
    horizontal: bool = False
    vertical_repeat: bool = False
    horizontal_repeat: bool = False

    @property
    def any_active(self) -> bool:
        return self.vertical or self.horizontal


@dataclass(frozen=True)
class ReviewMoveResult:
    """Spoken text produced by one review-cursor step."""

    text: str
    surface: str
    axis: ReviewAxis
    step: int


class ReviewSurface(Protocol):
    """Contract implemented by non-focusable review adapters."""

    name: str

    def sync(self, context: Any) -> ReviewAxes:
        """Inspect *context* and return the axes this surface currently claims."""

    def move(self, axis: ReviewAxis, step: int) -> str | None:
        """Move along *axis* by *step* (``-1`` or ``+1``) and return spoken text."""

    def reset(self) -> None:
        """Clear cursor state when leaving the screen or losing focus."""


class TextLineReviewSurface:
    """1D vertical adapter wrapping ``LineReader`` without modifying it."""

    def __init__(
        self,
        name: str,
        text_getter: Callable[[Any], str | None],
        *,
        repeat: bool = False,
    ) -> None:
        self.name = name
        self._text_getter = text_getter
        self._repeat = bool(repeat)
        self._reader = LineReader()

    def sync(self, context: Any) -> ReviewAxes:
        active = self._reader.set_text(self._text_getter(context))
        return ReviewAxes(
            vertical=active,
            horizontal=False,
            vertical_repeat=(self._repeat if active else False),
            horizontal_repeat=False,
        )

    def move(self, axis: ReviewAxis, step: int) -> str | None:
        if axis != 'vertical':
            return None
        return self._reader.move(step)

    def reset(self) -> None:
        self._reader.set_text(None)


@dataclass(frozen=True)
class GridTable:
    """Structured table snapshot for 1D spec lists or 2D comparison grids."""

    key: Any
    rows: tuple[tuple[str, ...], ...]
    row_headers: tuple[str, ...] = ()
    col_headers: tuple[str, ...] = ()


class GridReviewSurface:
    """2D cell-by-cell comparison adapter with concise clamping at all edges.

    1-column tables automatically leave ``horizontal`` inactive so
    ``Left Alt + Left/Right`` remain available to the game. When
    ``preserve_position`` is ``True`` (the default), moving focus to a new item
    retains the matching row header (or clamps safely) so players can compare
    the same stat across items without navigating from the top every time.
    """

    def __init__(
        self,
        name: str,
        table_getter: Callable[[Any], GridTable | None],
        *,
        preserve_position: bool = True,
        repeat_vertical: bool = False,
        repeat_horizontal: bool = False,
    ) -> None:
        self.name = name
        self._table_getter = table_getter
        self._preserve_position = bool(preserve_position)
        self._repeat_vertical = bool(repeat_vertical)
        self._repeat_horizontal = bool(repeat_horizontal)
        self._table: GridTable | None = None
        self._row = -1
        self._col = 0
        self._last_row_header: str | None = None
        self._pending_read_current = False
        self._announced_col: int | None = None

    @staticmethod
    def _max_cols(table: GridTable) -> int:
        return max((len(r) for r in table.rows), default=0)

    @staticmethod
    def _header_at(headers: tuple[str, ...], index: int) -> str:
        if 0 <= index < len(headers):
            return headers[index].strip()
        return ''

    def _update_row_header(self, table: GridTable) -> None:
        hdr = self._header_at(table.row_headers, self._row)
        self._last_row_header = hdr or None

    def set_table(self, table: GridTable | None) -> ReviewAxes:
        if table is None or not table.rows:
            self.reset()
            return ReviewAxes()
        max_cols = self._max_cols(table)
        if max_cols <= 0:
            self.reset()
            return ReviewAxes()

        if self._table is not None and table.key == self._table.key:
            self._table = table
            if self._row >= 0:
                self._row = min(self._row, len(table.rows) - 1)
                self._col = min(self._col, max(0, len(table.rows[self._row]) - 1))
                self._update_row_header(table)
        else:
            if self._preserve_position and self._row >= 0:
                matched_row: int | None = None
                if self._last_row_header:
                    target = self._last_row_header.casefold()
                    for idx, raw_hdr in enumerate(table.row_headers):
                        if idx < len(table.rows) and raw_hdr.strip().casefold() == target:
                            matched_row = idx
                            break
                if matched_row is not None:
                    self._row = matched_row
                else:
                    self._row = min(self._row, len(table.rows) - 1)
                self._col = min(self._col, max(0, len(table.rows[self._row]) - 1))
                self._update_row_header(table)
                self._pending_read_current = True
            else:
                self._row = -1
                self._col = 0
                self._last_row_header = None
                self._pending_read_current = False
                self._announced_col = None
            self._table = table

        has_h = max_cols > 1
        return ReviewAxes(
            vertical=True,
            horizontal=has_h,
            vertical_repeat=self._repeat_vertical,
            horizontal_repeat=(self._repeat_horizontal and has_h),
        )

    def sync(self, context: Any) -> ReviewAxes:
        return self.set_table(self._table_getter(context))

    def _format_cell(
        self,
        table: GridTable,
        row: int,
        col: int,
        *,
        include_row: bool,
        include_col: bool,
    ) -> str:
        row_vals = table.rows[row]
        val = row_vals[col] if col < len(row_vals) else ''
        row_hdr = self._header_at(table.row_headers, row) if include_row else ''
        col_hdr = self._header_at(table.col_headers, col) if (include_col and self._max_cols(table) > 1) else ''
        if row_hdr and col_hdr:
            return f'{row_hdr}, {col_hdr}: {val}'
        if row_hdr:
            return f'{row_hdr}: {val}'
        if col_hdr:
            return f'{col_hdr}: {val}'
        return val

    def move(self, axis: ReviewAxis, step: int) -> str | None:
        table = self._table
        if table is None or not table.rows:
            return None
        max_cols = self._max_cols(table)
        if axis == 'vertical':
            if self._row < 0:
                self._row = 0
                self._col = min(self._col, max(0, len(table.rows[0]) - 1))
                first_entry = True
                self._pending_read_current = False
            elif self._pending_read_current:
                self._col = min(self._col, max(0, len(table.rows[self._row]) - 1))
                first_entry = False
                self._pending_read_current = False
            else:
                self._row = max(0, min(self._row + step, len(table.rows) - 1))
                self._col = min(self._col, max(0, len(table.rows[self._row]) - 1))
                first_entry = False
            self._update_row_header(table)
            include_col = bool(max_cols > 1 and (first_entry or self._announced_col != self._col))
            text = self._format_cell(table, self._row, self._col, include_row=True, include_col=include_col)
            self._announced_col = self._col
            return text
        if axis == 'horizontal':
            if max_cols <= 1:
                return None
            if self._row < 0:
                self._row = 0
                self._col = 0
                include_row = True
                self._pending_read_current = False
            else:
                include_row = self._pending_read_current
                self._pending_read_current = False
                self._col = max(0, min(self._col + step, max(0, len(table.rows[self._row]) - 1)))
            self._update_row_header(table)
            text = self._format_cell(
                table,
                self._row,
                self._col,
                include_row=include_row,
                include_col=True,
            )
            self._announced_col = self._col
            return text
        return None

    def reset(self) -> None:
        self._table = None
        self._row = -1
        self._col = 0
        self._last_row_header = None
        self._pending_read_current = False
        self._announced_col = None


class ReviewCursorRouter:
    """Routes ``Left Alt + Arrow`` steps to the highest-priority active surface."""

    def __init__(self, surfaces: Iterable[ReviewSurface] = ()) -> None:
        self._surfaces: list[ReviewSurface] = []
        self._active_surface: ReviewSurface | None = None
        self._axes = ReviewAxes()
        for surface in surfaces:
            self.register(surface)

    @property
    def surfaces(self) -> tuple[ReviewSurface, ...]:
        return tuple(self._surfaces)

    @property
    def active_surface_name(self) -> str | None:
        return self._active_surface.name if self._active_surface is not None else None

    @property
    def axes(self) -> ReviewAxes:
        return self._axes

    def register(self, surface: ReviewSurface, *, priority: int | None = None) -> None:
        """Register *surface*, replacing any existing surface with the same name."""
        if self._active_surface is not None and self._active_surface.name == surface.name:
            self._active_surface.reset()
            self._active_surface = None
            self._axes = ReviewAxes()
        self._surfaces = [s for s in self._surfaces if s.name != surface.name]
        if priority is None:
            self._surfaces.append(surface)
        else:
            idx = max(0, min(priority, len(self._surfaces)))
            self._surfaces.insert(idx, surface)

    def sync(self, context: Any) -> ReviewAxes:
        chosen: ReviewSurface | None = None
        chosen_axes = ReviewAxes()
        for surface in self._surfaces:
            axes = surface.sync(context)
            if axes.any_active:
                chosen = surface
                chosen_axes = axes
                break
        if self._active_surface is not None and self._active_surface is not chosen:
            self._active_surface.reset()
        self._active_surface = chosen
        self._axes = chosen_axes
        return chosen_axes

    def move(self, axis: ReviewAxis, step: int, context: Any = None) -> ReviewMoveResult | None:
        if context is not None:
            self.sync(context)
        active = self._active_surface
        if active is None:
            return None
        if axis == 'vertical' and not self._axes.vertical:
            return None
        if axis == 'horizontal' and not self._axes.horizontal:
            return None
        text = active.move(axis, step)
        if not text:
            return None
        return ReviewMoveResult(text=text, surface=active.name, axis=axis, step=step)

    def reset(self) -> None:
        for surface in self._surfaces:
            surface.reset()
        self._active_surface = None
        self._axes = ReviewAxes()


def build_default_review_router(provider_getter: Callable[[], Any]) -> ReviewCursorRouter:
    """Create the default router with the PR #65 Details pop-up line reader."""

    def _details_text(_ctx: Any) -> str | tuple[str, ...] | None:
        provider = provider_getter()
        if provider is None:
            return None
        getter = getattr(provider, 'current_reader_lines', None) or getattr(provider, 'current_details_text', None)
        return getter() if callable(getter) else None

    return ReviewCursorRouter((TextLineReviewSurface('details_popup', _details_text),))


REVIEW_HOTKEY_MAP: dict[str, tuple[ReviewAxis, int]] = {
    'review_up': ('vertical', -1),
    'review_down': ('vertical', 1),
    'review_left': ('horizontal', -1),
    'review_right': ('horizontal', 1),
    'line_previous': ('vertical', -1),
    'line_next': ('vertical', 1),
}


def apply_review_axes_to_gate(gate: Any, axes: ReviewAxes) -> None:
    """Push active review axes and repeat flags to ``DashboardKeyGate``."""
    if gate is not None:
        gate.configure(
            review_v_active=axes.vertical,
            review_h_active=axes.horizontal,
            review_v_repeat=axes.vertical_repeat,
            review_h_repeat=axes.horizontal_repeat,
        )


def dispatch_review_hotkey(worker: Any, router: ReviewCursorRouter, axis: ReviewAxis, step: int) -> ReviewMoveResult | None:
    """Move *router*, sync the key gate, and deliver/record any spoken output."""
    import time

    res = router.move(axis, step, context=worker)
    apply_review_axes_to_gate(getattr(worker, 'dashboard_gate', None), router.axes)
    if res is None:
        return None
    worker.deliver([worker.engine.make_message(res.text, 55, f'hud:review:{res.surface}:{time.monotonic_ns()}', scope='hud_query')])
    worker.record('system', 'review_cursor_read', {'surface': res.surface, 'axis': res.axis, 'step': res.step, 'text': res.text})
    return res
