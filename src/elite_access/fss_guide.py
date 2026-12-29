"""Guidance for the Full Spectrum Scanner: leads to the signals of the type the tuner is on.

A sighted pilot tunes to a type, follows the arrows around the reticle to a signal of it, zooms in and does the same
again, finer. Here the game's list of the system gives the direction of every signal that is not found yet, and the
camera gives the zoom. The angles that are spoken and heard are those on the screen, so they grow with the zoom.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any, Callable

from .fss_types import FIRST_BODY_TUNING, describe_left, describe_types, none_of_type, same_type
from .i18n import pick, plural_en, t
from .spatial_beacon import ALIGN_ENTER_DEG, ALIGN_EXIT_DEG

# How close to the middle a zoom needs the signal. Measured: it worked at 0.3 and 0.4 and failed from 0.9 on.
CENTRED_DEG, OFF_CENTRE_DEG = 0.45, 0.7
SOUND_SCALE = 4.0           # outside of that, the scanner still needs finer aim than the beacon's normal zones
TENTHS_DEG = 3.0            # closer than this, directions are said in tenths of a degree
WIDE_ZOOM = 1.5             # below this it is the wide view
ZOOM_STEP = 1.02            # change between two readings that counts as zooming
SAID_ZOOM = 1.5
ZOOM_SECONDS = 0.35         # without such a change, the zoom has ended
STILL_TURN = 0.004          # movement on the screen between two readings that counts as standing still
CENTRED_SECONDS = 0.2       # the view has to rest this long to be centred, so that passing over it does not count
REST_SECONDS = 0.6          # and this long before the direction is said again
SAID_AGAIN_DEG = 1.0        # far zoomed in, the ship's own flight lets a signal drift by less than this all the time
TUNER_STEP = 0.003
TUNED_SECONDS = 0.3         # the tuner has to rest this long before it changes the target
MATCH_RANGE = 0.015         # a signal matches while the tuner is this close to its place on the bar (measured)
FAR_TUNING = 0.06
TURNED_AWAY_DEG = 10.0      # in the wide view, turning this far from a target that had its turn leaves it
TURNED_FROM_DEG = 4.0       # and this far from one that did not, if another one is at this share of its distance
CLEARLY_NEARER = 0.5
CROWD_DEG = 3.0             # signals this close together overlap in the wide view
NO_LIST_SECONDS = 3.0
INCOMPLETE_SECONDS = 3.0    # bodies missing from the list, or signals that cannot be read, for this long are reported
OUT_OF_VIEW_DEG = 80.0      # on the screen while zoomed in: far outside of it, and turning there is very slow

Vec3 = tuple[float, float, float]


def _dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def angle_deg(a: Vec3, b: Vec3) -> float:
    return math.degrees(2.0 * math.asin(min(1.0, math.dist(a, b) / 2.0)))


@dataclass(frozen=True)
class View:
    right: Vec3
    up: Vec3
    forward: Vec3
    zoom: float = 1.0

    @property
    def wide(self) -> bool:
        return self.zoom < WIDE_ZOOM

    def local(self, direction: Vec3) -> Vec3:
        """Right, up and forward parts as the screen shows them."""
        x, y, z = (_dot(direction, axis) for axis in (self.right, self.up, self.forward))
        x, y = x * self.zoom, y * self.zoom
        size = math.sqrt(x * x + y * y + z * z) or 1.0
        return x / size, y / size, z / size

    def off_axis_deg(self, direction: Vec3) -> float:
        x, y, z = self.local(direction)
        return math.degrees(math.atan2(math.hypot(x, y), z))


@dataclass(frozen=True)
class SignalDirection:
    """What the beacon needs, in the shape of a compass reading."""

    vector: Vec3            # right, forward, up
    elevation_deg: float
    off_axis_deg: float
    in_front: bool = True
    active: bool = True


def _for_beacon(deg: float) -> float:
    """Stretch an angle so that the beacon chimes where the signal counts as centred here."""
    if deg <= CENTRED_DEG:
        return deg * ALIGN_ENTER_DEG / CENTRED_DEG
    if deg <= OFF_CENTRE_DEG:
        share = (deg - CENTRED_DEG) / (OFF_CENTRE_DEG - CENTRED_DEG)
        return ALIGN_ENTER_DEG + share * (ALIGN_EXIT_DEG - ALIGN_ENTER_DEG)
    return ALIGN_EXIT_DEG + (deg - OFF_CENTRE_DEG) * SOUND_SCALE


def sound_direction(view: View, direction: Vec3) -> SignalDirection:
    x, y, z = view.local(direction)
    height = math.degrees(math.atan2(y, math.hypot(x, z)))
    return SignalDirection((x, max(0.0, z), y), math.copysign(min(85.0, _for_beacon(abs(height))), height),
                           min(_for_beacon(view.off_axis_deg(direction)), 180.0))


def describe_direction(view: View, direction: Vec3) -> str:
    x, y, z = view.local(direction)
    digits = 1 if view.off_axis_deg(direction) < TENTHS_DEG else None
    side = round(math.degrees(math.atan2(x, z)), digits)
    height = round(math.degrees(math.atan2(y, math.hypot(x, z))), digits)
    parts = []
    if side:
        parts.append(t('오른쪽 {n}도', '{n} right', n=side) if side > 0 else t('왼쪽 {n}도', '{n} left', n=-side))
    if height:
        parts.append(t('위 {n}도', '{n} up', n=height) if height > 0 else t('아래 {n}도', '{n} down', n=-height))
    return ', '.join(parts) or pick('거의 중앙', 'almost centred')


def describe_found(found: tuple[str, str, str, str]) -> str:
    """'Power Convoy Distress Signal, Threat level 5 (Medium), 1236 light seconds'"""
    name, title, detail, distance = found
    parts = [name, ' '.join(part for part in (title, detail) if part) if detail else '']
    if any(ch in '123456789' for ch in distance):  # it shows 0 until the distance is known
        parts.append(t('{n}광초', '{n} light seconds', n=distance))
    return ', '.join(part for part in parts if part)


class FssGuide:
    """Fed with every scanner reading. Drives the beacon and the tuning sound, and returns what to say."""

    def __init__(self, *, beacon: Any = None, tone: Any = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.beacon, self.tone, self._clock = beacon, tone, clock
        self.body_count: int | None = None  # how many bodies the game says this system has
        self.reset()

    def reset(self) -> None:
        self._prompt = ''
        self._signals: dict[int, Vec3] = {}         # every signal that is not found yet
        self._tunings: dict[int, float] = {}
        self._no_list_since: float | None = None
        self._no_list_said = self._summary_said = False
        self._incomplete: tuple[int, int] = (0, 0)  # bodies not in the list, signals that cannot be read
        self._incomplete_since = 0.0
        self._incomplete_said: tuple[int, int, bool] = (0, 0, False)
        self._unreadable: tuple[str, ...] = ()
        self._numbers: dict[int, int] = {}          # by order of the first turn, so a number heard again was tried before
        self._done: set[int] = set()                # signals that had their turn
        self._target: int | None = None
        self._target_off = 0.0                      # smallest distance from it so far
        self._announced: int | None = None
        self._centred = False
        self._where = ''                            # the direction that was said last
        self._said_at: tuple[Vec3, float] | None = None  # where the signal was on the screen then, and when
        self._words = ''
        self._tuner: float | None = None
        self._tuned_at = self._moved_at = 0.0
        self._forward: Vec3 | None = None
        self._zoom: float | None = None
        self._zoom_said = 1.0
        self._zooming = False
        self._zoomed_at = 0.0
        self._type = ''
        self._found: tuple[str, ...] = ()
        self._found_spoken: tuple[str, ...] = ()
        if self.beacon is not None:
            self.beacon.update_compass(None)

    @property
    def target(self) -> int | None:
        return self._target

    @property
    def found_name(self) -> str:
        """What the screen shows as found, or ''."""
        return self._found_spoken[0] if self._found_spoken else ''

    def state(self) -> dict[str, Any]:
        """For the session log, to see later why a zoom failed. The log takes no tuples."""
        return {'tuner': self._tuner, 'zoom': self._zoom, 'target': self._target, 'centred': self._centred,
                'tuning': self._tunings.get(self._target), 'where': self._where, 'left': len(self._signals),
                'not_listed': self._incomplete[0], 'unreadable': list(self._unreadable)}

    def update(self, snapshot: Any, tuned_type: str | None = None, found: tuple[str, ...] | None = None,
               prompt: str | None = None) -> list[tuple[str, str]]:
        """Return (key, text) pairs. Texts of the screen are None when they were not read this time."""
        if snapshot is None:
            return []
        if not snapshot.calibrated:
            # The game shows no signals before the discovery scan, only what to press for it.
            if not prompt or prompt == self._prompt:
                return []
            self._prompt = prompt
            return [('fss:calibrate', prompt)]
        now, said = self._clock(), []
        view = View(snapshot.right, snapshot.up, snapshot.forward, snapshot.zoom)
        self._note_movement(now, view, snapshot.tuner)
        said += self._list(now, snapshot)
        said += self._not_listed(now, view, snapshot)
        if tuned_type is not None and tuned_type != self._type:
            self._type = tuned_type
            if tuned_type:
                said.append(('fss:tuned', self._tuned_words(tuned_type, view, snapshot)))
        if found is not None:
            # Spoken once two readings agree, so a panel that is still filling in is not read out half done.
            if found == self._found and found != self._found_spoken:
                self._found_spoken = found
                if found:
                    said.append(('fss:found', describe_found(found)))
            self._found = found
        said += self._zoom_change(now, view)
        self._choose(now, view)
        text = self._aim(now, view)
        if text:
            said.append(('fss:aim', text))
        return said

    def _tuned_words(self, tuned_type: str, view: View, snapshot: Any) -> str:
        """The type with how many are left. Without a number when that is not certain."""
        # Zoomed in, the game's list was about twice as long and shrank again with the zoom, so it is not counted then.
        if snapshot.unfound is None or not view.wide:
            return tuned_type
        left = sum(same_type(self._tuner, tuning) for tuning in self._tunings.values())
        if left:
            return t('{type}, {n}개 남음', '{type}, {n} left', type=tuned_type, n=left)
        body_missing = self._incomplete[0] and self._tuner >= FIRST_BODY_TUNING
        if snapshot.unreadable or body_missing or not none_of_type(self._tuner, self._tunings.values()):
            return tuned_type
        return t('{type}, 남은 신호 없음', '{type}, none left', type=tuned_type)

    def _note_movement(self, now: float, view: View, tuner: float) -> None:
        if self._tuner is None or abs(tuner - self._tuner) >= TUNER_STEP:
            if self._tuner is not None and self.tone is not None:
                self.tone.play(tuner)
            self._tuner, self._tuned_at = tuner, now
        if self._forward is None or math.dist(view.forward, self._forward) * view.zoom > STILL_TURN:
            self._moved_at = now
        self._forward = view.forward
        if self._zoom is not None and not 1.0 / ZOOM_STEP < view.zoom / self._zoom < ZOOM_STEP:
            self._zooming, self._zoomed_at = True, now
        self._zoom = view.zoom

    def _list(self, now: float, snapshot: Any) -> list[tuple[str, str]]:
        if snapshot.unfound is None:
            self._no_list_since = now if self._no_list_since is None else self._no_list_since
            if self._no_list_said or now - self._no_list_since < NO_LIST_SECONDS:
                return []
            self._no_list_said = True
            return [('fss:list', pick('신호 목록을 읽을 수 없어 방향을 안내할 수 없습니다.',
                                      'The list of signals cannot be read, so there are no directions.'))]
        self._no_list_since, self._signals, self._tunings = None, dict(snapshot.unfound), dict(snapshot.tunings)
        if self._summary_said:
            return []
        self._summary_said = True
        if not self._signals:
            return [('fss:list', pick('남은 신호 없음', 'Nothing left to find'))]
        return [('fss:list', t('남은 신호: {what}', 'Left to find: {what}',
                               what=describe_left(self._tunings.values())))]

    def _not_listed(self, now: float, view: View, snapshot: Any) -> list[tuple[str, str]]:
        """Say when the list is known to be incomplete, so that 'nothing left' is not taken for the whole system."""
        if snapshot.unfound is None:
            return []
        self._unreadable = snapshot.unreadable
        missing = (max(0, (self.body_count or 0) - snapshot.bodies), len(snapshot.unreadable))
        if missing != self._incomplete:
            self._incomplete, self._incomplete_since = missing, now
        # Once for each number, and again when the last body that is in the list has been found.
        no_body_left = all(tuning < FIRST_BODY_TUNING for tuning in self._tunings.values())
        state = (*missing, no_body_left)
        if (state == self._incomplete_said or not any(missing) or not view.wide
                or now - self._incomplete_since < INCOMPLETE_SECONDS):
            return []
        self._incomplete_said = state
        parts = []
        if missing[0]:
            parts.append(t('스캐너 목록에 아직 없는 천체 {n}개', '{bodies} not in the scanner\'s list yet', n=missing[0],
                           bodies=plural_en(missing[0], 'more body', 'more bodies')))
        if missing[1]:
            parts.append(t('읽을 수 없는 신호 {n}개', '{signals} could not be read', n=missing[1],
                           signals=plural_en(missing[1], 'signal')))
        return [('fss:incomplete', ', '.join(parts))]

    def _zoom_change(self, now: float, view: View) -> list[tuple[str, str]]:
        if self._zoom_said == 1.0 and not self._zooming and not view.wide:
            self._zoom_said = view.zoom  # the scanner was zoomed in before this was turned on
        if not self._zooming or now - self._zoomed_at < ZOOM_SECONDS:
            return []
        self._zooming = False
        change, self._where = view.zoom / self._zoom_said, ''
        if 1.0 / SAID_ZOOM < change < SAID_ZOOM:
            return []
        self._zoom_said = view.zoom
        return [('fss:zoom', pick('확대됨', 'Zoomed in') if change > 1.0
                 else pick('전체 시야', 'Wide view') if view.wide else pick('축소됨', 'Zoomed out'))]

    def _matches(self, ident: int) -> bool:
        return abs(self._tuner - self._tunings[ident]) <= MATCH_RANGE

    def _wanted(self) -> list[int]:
        """The signals of the type the tuner is on."""
        return [i for i in self._signals if self._matches(i) or same_type(self._tuner, self._tunings[i])]

    def _choose(self, now: float, view: View) -> None:
        if self._target is not None and self._target not in self._signals:
            self._target, self._centred = None, False
        if self._found or now - self._tuned_at < TUNED_SECONDS:
            return  # while the screen shows what was found, the next one can wait
        wanted = self._wanted()
        if not wanted:
            # Keep the target when the tuner is only a little off its place, or when it is centred and the
            # pilot is told which way to tune. Moved far away to another type, the old target would mislead.
            if (self._target is not None and not self._centred
                    and abs(self._tuner - self._tunings[self._target]) > FAR_TUNING):
                self._target = None
            return
        off = {i: angle_deg(view.forward, self._signals[i]) for i in wanted}
        exact = [i for i in wanted if self._matches(i)] or wanted
        keep = self._target in off
        if keep and view.wide and not self._zooming:
            here = off[self._target]
            self._target_off = min(self._target_off, here)
            if self._target in self._done:
                keep = here <= self._target_off + TURNED_AWAY_DEG
            elif self._target not in exact and not self._centred:
                keep = False
            elif here > self._target_off + TURNED_FROM_DEG:
                keep = min(off[i] for i in exact) >= CLEARLY_NEARER * here
        if keep:
            return
        if all(i in self._done for i in exact):
            # Each had its turn. The game does not say which ones worked, so start over.
            self._done.difference_update(exact)
            fresh = [i for i in exact if i != self._target] or exact
        else:
            fresh = [i for i in exact if i not in self._done]
        self._target = min(fresh, key=off.__getitem__)
        self._target_off, self._centred = off[self._target], False

    def _tuning_words(self) -> str:
        """Whether the target matches the tuner, or which way to tune."""
        if self._matches(self._target):
            return pick('주파수 일치', 'matches')
        step = self._tunings[self._target] - self._tuner
        if abs(step) > FAR_TUNING:
            return (pick('주파수를 많이 높이세요', 'tune much higher') if step > 0
                    else pick('주파수를 많이 낮추세요', 'tune much lower'))
        return pick('주파수를 높이세요', 'tune higher') if step > 0 else pick('주파수를 낮추세요', 'tune lower')

    def _aim(self, now: float, view: View) -> str | None:
        if self._target is None:
            self._announced = None
            if self.beacon is not None:
                self.beacon.update_compass(None)
            return None
        goal = self._signals[self._target]
        if self.beacon is not None:
            self.beacon.update_compass(sound_direction(view, goal))
        if self._zooming:
            return None
        off, resting = view.off_axis_deg(goal), now - self._moved_at
        name = ''
        if self._target != self._announced:
            number = self._numbers.setdefault(self._target, len(self._numbers) + 1)
            name = ', '.join(part for part in (t('신호 {n}', 'Signal {n}', n=number),
                                               describe_types([self._tunings[self._target]])) if part)
        if self._centred and off > OFF_CENTRE_DEG:
            self._centred, self._where = False, ''
        if self._centred:
            words = self._tuning_words() if now - self._tuned_at >= TUNED_SECONDS else self._words
            if words == self._words:
                return None
            self._words = words
            return words[0].upper() + words[1:]
        if off <= CENTRED_DEG:
            if resting < CENTRED_SECONDS:
                return None
            self._centred, self._announced, self._words = True, self._target, self._tuning_words()
            self._done.add(self._target)
            parts = [name, pick('중앙', 'centred'), self._words]
            crowd = [i for i in self._wanted() if i != self._target
                     and angle_deg(goal, self._signals[i]) <= CROWD_DEG] if view.wide else []
            if crowd:
                self._done.update(crowd)  # centring one of them has centred them all
                parts.append(t('겹친 신호 {n}개 더', '{n} more here', n=len(crowd)))
            text = ', '.join(part for part in parts if part)
            return text[0].upper() + text[1:]
        where = (pick('시야 밖, 축소하세요', 'outside the view, zoom out') if not view.wide and off > OUT_OF_VIEW_DEG
                 else describe_direction(view, goal))
        place = view.local(goal)
        if not name and self._where and self._said_at is not None:
            before, at = self._said_at
            if self._moved_at <= at and angle_deg(place, before) < SAID_AGAIN_DEG:
                return None  # the pilot has not moved since, and it is about where it was
        if not name and (resting < REST_SECONDS or where == self._where):
            return None
        self._announced, self._where, self._said_at = self._target, where, (place, now)
        text = f'{name}, {where}' if name else where
        return text[0].upper() + text[1:]
