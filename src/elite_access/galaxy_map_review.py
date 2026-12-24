"""Galaxy Map and System Map adapters for the shared 4-way ``ReviewCursorRouter``.

Connects two non-focusable ``MapUIApp`` surfaces onto PR #67's ``Left Alt + Arrow``
review cursor without modifying ``LineReader`` or ``HotkeysMixin``:

1. ``map_panel_text``: ``TextLineReviewSurface`` for ``right_panel`` and ``popup``
   text/summaries (``Left Alt + Up/Down`` only; ``Left/Right`` stay free for the game).
2. ``galaxy_map_3d``: custom ``ReviewSurface`` on the 3D Galaxy Map canvas where
   ``Left Alt + Left/Right`` (160 ms hold-to-repeat) step stars identically to ``J``/``K``
   and arm ``Space`` reticle snap, while ``Left Alt + Up/Down`` read the focused star's
   detail lines without disarming ``Space``.
"""
from __future__ import annotations

from typing import Any

from native.ui_root import format_map_powerplay_lines, format_map_ui_detail_lines, map_ui_panel_match_mode

from .line_reader import LineReader
from .review_cursor import ReviewAxes, ReviewAxis, ReviewCursorRouter, TextLineReviewSurface

_MAP_TEXT_ZONES: frozenset[str] = frozenset({'right_panel', 'popup'})


def _snapshot_review_text(snap: Any, *, include_texts: bool = True) -> str | None:
    """Build clean deduplicated multi-line text from a Scaleform ``UIFocusSnapshot``."""
    if snap is None:
        return None
    parts: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        if not isinstance(raw, str):
            return
        cleaned = raw.strip()
        if not cleaned:
            return
        key = cleaned.casefold()
        if key in seen:
            return
        seen.add(key)
        parts.append(cleaned)

    if include_texts:
        texts = getattr(snap, 'texts', ())
        if isinstance(texts, (tuple, list)):
            for item in texts:
                _add(item)
    _add(getattr(snap, 'description', None))
    if not parts:
        return None
    return '\n'.join(parts)


def _current_provider_snapshot(worker: Any) -> Any | None:
    provider = getattr(worker, 'provider', None)
    if provider is None:
        return None
    getter = getattr(provider, 'current_review_snapshot', None)
    if callable(getter):
        try:
            return getter()
        except Exception:
            return None
    return None


def _current_provider_ui_root(worker: Any) -> Any | None:
    provider = getattr(worker, 'provider', None)
    if provider is None:
        return None
    cur_getter = getattr(provider, 'current_ui_root_snapshot', None)
    if callable(cur_getter):
        try:
            snap = cur_getter()
            if snap is not None:
                return snap
        except Exception:
            pass
    getter = getattr(provider, 'latest_ui_root_snapshot', None)
    if callable(getter):
        try:
            return getter(max_age_s=30.0)
        except Exception:
            return None
    return None


def extract_map_panel_review_text(worker: Any) -> str | None:
    """Return non-focusable text for ``MapUIApp`` right panels or pop-ups."""
    snap = _current_provider_snapshot(worker)
    if snap is None:
        return None
    if getattr(snap, 'root_class', None) != 'MapUIApp':
        return None
    if getattr(snap, 'is_editing', False):
        return None
    meta = getattr(snap, 'map_focus_meta', None)
    zone = meta.get('zone') if isinstance(meta, dict) else None
    subzone = meta.get('subzone') if isinstance(meta, dict) else None
    if zone not in _MAP_TEXT_ZONES:
        return None
    base_text = _snapshot_review_text(snap, include_texts=True)
    parts: list[str] = []
    seen: set[str] = set()

    def _add_line(raw: Any, *, from_ui_root: bool = False) -> None:
        if not isinstance(raw, str):
            return
        cleaned = raw.strip()
        if not cleaned:
            return
        key = cleaned.casefold()
        if key in seen:
            return
        if from_ui_root and (key.startswith('거리:') or key.startswith('distance:')):
            dist_val = key.split(':', 1)[1].strip()
            if dist_val and any(dist_val in existing for existing in seen):
                return
        seen.add(key)
        parts.append(cleaned)

    if base_text:
        for line in base_text.splitlines():
            _add_line(line)

    if zone == 'right_panel' and subzone == 'right_subpanel':
        ui_root = _current_provider_ui_root(worker)
        map_ui = getattr(ui_root, 'map_ui', None) if ui_root is not None else None
        if map_ui is not None:
            mode = map_ui_panel_match_mode(snap, map_ui)
            if mode == 'system':
                for line in format_map_ui_detail_lines(map_ui):
                    _add_line(line, from_ui_root=True)
            elif mode == 'powerplay':
                for line in format_map_powerplay_lines(map_ui, brief=False):
                    _add_line(line, from_ui_root=True)

    if not parts:
        return None
    return '\n'.join(parts)


class GalaxyMapCanvasReviewSurface:
    """2D review surface for the 3D Galaxy Map canvas (``GuiFocus == 6``)."""

    name = 'galaxy_map_3d'

    def __init__(self) -> None:
        self._detail_reader = LineReader()
        self._worker: Any = None
        self._active_canvas = False

    @staticmethod
    def _vertical_text_for(gal_nav: Any, snap: Any | None) -> str | None:
        lines_fn = getattr(gal_nav, 'detail_lines', None)
        if callable(lines_fn):
            lines = lines_fn()
            if lines:
                return '\n'.join(str(line) for line in lines if isinstance(line, str) and line.strip())
        if snap is not None and getattr(snap, 'root_class', None) == 'MapUIApp':
            return _snapshot_review_text(snap, include_texts=True)
        return None

    def sync(self, context: Any) -> ReviewAxes:
        read_state = getattr(context, '_read_valid_state', None)
        gui_focus = read_state('navigation.gui_focus') if callable(read_state) else None
        gal_nav = getattr(context, 'galaxy_map_navigator', None)
        provider = getattr(context, 'provider', None)
        if gui_focus != 6 or gal_nav is None or provider is None:
            self.reset()
            return ReviewAxes()
        status_fn = getattr(gal_nav, 'status', None)
        status = status_fn() if callable(status_fn) else {}
        if not isinstance(status, dict) or not status.get('active'):
            self.reset()
            return ReviewAxes()
        in_text_fn = getattr(provider, 'in_text_input', None)
        if callable(in_text_fn) and in_text_fn():
            self.reset()
            return ReviewAxes()

        snap = _current_provider_snapshot(context)
        if snap is not None:
            if getattr(snap, 'root_class', None) != 'MapUIApp' or getattr(snap, 'is_editing', False):
                self.reset()
                return ReviewAxes()
            meta = getattr(snap, 'map_focus_meta', None)
            zone = meta.get('zone') if isinstance(meta, dict) else None
            if zone is not None:
                if zone != 'map_canvas':
                    self.reset()
                    return ReviewAxes()
            else:
                on_canvas_fn = getattr(provider, 'on_map_canvas', None)
                if callable(on_canvas_fn) and not on_canvas_fn():
                    self.reset()
                    return ReviewAxes()
        else:
            on_canvas_fn = getattr(provider, 'on_map_canvas', None)
            if callable(on_canvas_fn) and not on_canvas_fn():
                self.reset()
                return ReviewAxes()

        self._worker = context
        self._active_canvas = True
        vert_text = self._vertical_text_for(gal_nav, snap)
        has_vertical = self._detail_reader.set_text(vert_text)
        return ReviewAxes(
            vertical=has_vertical,
            horizontal=True,
            vertical_repeat=False,
            horizontal_repeat=True,
        )

    def move(self, axis: ReviewAxis, step: int) -> str | None:
        if not self._active_canvas or self._worker is None:
            return None
        if axis == 'horizontal':
            step_fn = getattr(self._worker, '_step_galaxy_map_review', None)
            if not callable(step_fn):
                return None
            spoken = step_fn(step)
            gal_nav = getattr(self._worker, 'galaxy_map_navigator', None)
            snap = _current_provider_snapshot(self._worker)
            self._detail_reader.set_text(self._vertical_text_for(gal_nav, snap) if gal_nav is not None else None)
            return spoken or None
        if axis == 'vertical':
            return self._detail_reader.move(step)
        return None

    def reset(self) -> None:
        self._detail_reader.set_text(None)
        self._worker = None
        self._active_canvas = False


def register_galaxy_map_review_surfaces(router: ReviewCursorRouter) -> None:
    """Register ``map_panel_text`` and ``galaxy_map_3d`` after ``details_popup``."""
    router.register(TextLineReviewSurface('map_panel_text', extract_map_panel_review_text))
    router.register(GalaxyMapCanvasReviewSurface())
