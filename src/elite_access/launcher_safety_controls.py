"""Bilingual wxPython controls for the 4 orthogonal CelestialSafetyGuard settings."""
from __future__ import annotations

from typing import Any, Callable

from . import i18n
from .launcher_settings import (
    LauncherSettings,
    VALID_BEACON_DETOUR_POLICIES,
    VALID_CELESTIAL_AUDIO_MODES,
    VALID_CELESTIAL_GUARD_MODES,
    VALID_POST_JUMP_BEHAVIORS,
)
from .launcher_sync_helpers import (
    beacon_detour_policy_label,
    celestial_audio_mode_label,
    celestial_guard_mode_label,
    post_jump_behavior_label,
)


class LauncherSafetyControls:
    """Manages the 4 orthogonal CelestialSafetyGuard choice rows inside LauncherFrame."""

    def __init__(
        self,
        parent: Any,
        parent_sizer: Any,
        *,
        on_change: Callable[[dict[str, Any]], None],
        wx_mod: Any = None,
    ) -> None:
        if wx_mod is None:
            import wx as wx_mod
        self._wx = wx_mod
        self._on_change = on_change

        self._specs: tuple[tuple[str, tuple[str, ...], Callable[[str], str], str, str, str, str], ...] = (
            (
                'celestial_guard_mode',
                VALID_CELESTIAL_GUARD_MODES,
                celestial_guard_mode_label,
                '천체 안전 가드(&F):',
                'Celestial Sa&fety Guard:',
                '천체 안전 가드',
                'Celestial Safety Guard',
            ),
            (
                'post_jump_behavior',
                VALID_POST_JUMP_BEHAVIORS,
                post_jump_behavior_label,
                '도약 후 동작(&J):',
                'Post-&Jump Behavior:',
                '도약 후 동작',
                'Post-Jump Behavior',
            ),
            (
                'beacon_detour_policy',
                VALID_BEACON_DETOUR_POLICIES,
                beacon_detour_policy_label,
                '비콘 우회 정책(&Q):',
                'Beacon Detour Policy (&Q):',
                '비콘 우회 정책',
                'Beacon Detour Policy',
            ),
            (
                'celestial_audio_mode',
                VALID_CELESTIAL_AUDIO_MODES,
                celestial_audio_mode_label,
                '천체 오디오 모드(&Y):',
                'Celestial Audio Mode (&Y):',
                '천체 오디오 모드',
                'Celestial Audio Mode',
            ),
        )

        self._rows: dict[str, tuple[Any, Any, tuple[str, ...], Callable[[str], str], str, str, str, str]] = {}
        for key, valid_values, label_fn, lbl_ko, lbl_en, name_ko, name_en in self._specs:
            row = wx_mod.BoxSizer(wx_mod.HORIZONTAL)
            lbl = wx_mod.StaticText(parent, label='')
            choices = [label_fn(v) for v in valid_values]
            choice = wx_mod.Choice(parent, choices=choices)
            row.Add(lbl, 0, wx_mod.ALIGN_CENTER_VERTICAL | wx_mod.RIGHT, 8)
            row.Add(choice, 1, wx_mod.EXPAND)
            parent_sizer.Add(row, 0, wx_mod.EXPAND | wx_mod.LEFT | wx_mod.RIGHT | wx_mod.BOTTOM, 6)
            choice.Bind(wx_mod.EVT_CHOICE, lambda _evt, k=key: self._handle_choice(k))
            self._rows[key] = (lbl, choice, valid_values, label_fn, lbl_ko, lbl_en, name_ko, name_en)

        self.lbl_celestial_guard_mode = self._rows['celestial_guard_mode'][0]
        self.choice_celestial_guard_mode = self._rows['celestial_guard_mode'][1]
        self.lbl_post_jump_behavior = self._rows['post_jump_behavior'][0]
        self.choice_post_jump_behavior = self._rows['post_jump_behavior'][1]
        self.lbl_beacon_detour_policy = self._rows['beacon_detour_policy'][0]
        self.choice_beacon_detour_policy = self._rows['beacon_detour_policy'][1]
        self.lbl_celestial_audio_mode = self._rows['celestial_audio_mode'][0]
        self.choice_celestial_audio_mode = self._rows['celestial_audio_mode'][1]

    def label_controls(self) -> tuple[Any, ...]:
        return (
            self.lbl_celestial_guard_mode,
            self.lbl_post_jump_behavior,
            self.lbl_beacon_detour_policy,
            self.lbl_celestial_audio_mode,
        )

    def refresh_language(self) -> None:
        not_found = getattr(self._wx, 'NOT_FOUND', -1)
        for _key, (lbl, choice, valid_values, label_fn, lbl_ko, lbl_en, name_ko, name_en) in self._rows.items():
            lbl.SetLabel(i18n.pick(lbl_ko, lbl_en))
            prev = choice.GetSelection()
            choice.Set([label_fn(v) for v in valid_values])
            if prev != not_found and 0 <= prev < len(valid_values):
                choice.SetSelection(prev)
            choice.SetName(i18n.pick(name_ko, name_en))

    def apply_settings(self, settings: LauncherSettings) -> None:
        for key, (_lbl, choice, valid_values, _label_fn, *_rest) in self._rows.items():
            val = getattr(settings, key, None)
            if val in valid_values:
                idx = valid_values.index(val)
                if choice.GetSelection() != idx:
                    choice.SetSelection(idx)

    def _handle_choice(self, key: str) -> None:
        _lbl, choice, valid_values, *_rest = self._rows[key]
        sel = choice.GetSelection()
        if 0 <= sel < len(valid_values):
            self._on_change({key: valid_values[sel]})
