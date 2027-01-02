"""Offline unit tests for pure read-only Odyssey posture and forward pace tracking."""
from __future__ import annotations

import math
import unittest

from elite_access.onfoot_locomotion import OnFootLocomotionTracker, compute_eye_height_m
from elite_access.onfoot_monitor import OnFootMonitor
from elite_access.onfoot_nav_solution import build_onfoot_nav_solution, maybe_record_onfoot_trace
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose


def _make_snap(
    *,
    eye_h: float = 1.65,
    speed_fwd: float = 0.0,
    speed_lat: float = 0.0,
    speed_up: float = 0.0,
    zone: str = 'concourse',
    yaw_src: str = 'eye',
    tilt_deg: float = 0.0,
    eye_extra_x: float = 0.0,
) -> HumanoidStateSnapshot:
    rad = math.radians(tilt_deg)
    right = (math.cos(rad), math.sin(rad), 0.0)
    up = (-math.sin(rad), math.cos(rad), 0.0)
    fwd = (0.0, 0.0, 1.0)
    wp = (10.0, 20.0, 30.0)
    eye_pos = (
        wp[0] + up[0] * eye_h + right[0] * eye_extra_x,
        wp[1] + up[1] * eye_h + right[1] * eye_extra_x,
        wp[2] + up[2] * eye_h + right[2] * eye_extra_x,
    )
    vel = (
        right[0] * speed_lat + up[0] * speed_up + fwd[0] * speed_fwd,
        right[1] * speed_lat + up[1] * speed_up + fwd[1] * speed_fwd,
        right[2] * speed_lat + up[2] * speed_up + fwd[2] * speed_fwd,
    )
    spd = math.sqrt(vel[0] ** 2 + vel[1] ** 2 + vel[2] ** 2)
    pose = OnFootPlayerPose(
        world_pos=wp,
        right=right,
        up=up,
        forward=fwd,
        velocity=vel,
        speed_m_s=spd,
        eye_pos=eye_pos,
        pose_yaw_source=yaw_src,
    )
    return HumanoidStateSnapshot(on_foot=True, zone=zone, pose=pose)


class OnFootLocomotionTests(unittest.TestCase):
    def test_posture_crouch_stand_tilted_and_guards(self) -> None:
        tr = OnFootLocomotionTracker()
        # Calibrate standing ceiling in a tilted Coriolis concourse (30 deg)
        for t in (0.0, 0.05, 0.10):
            self.assertEqual(tr.update(_make_snap(eye_h=1.66, tilt_deg=30.0), now=t, lang='ko'), ())
        self.assertEqual(tr.posture, 'standing')
        self.assertAlmostEqual(tr.last_eye_height_m or 0.0, 1.66, places=3)

        # Detached camera (dist > 2.6 m) and body_fallback must be ignored
        self.assertIsNone(compute_eye_height_m(_make_snap(eye_h=1.66, eye_extra_x=3.0).pose))
        self.assertIsNone(compute_eye_height_m(_make_snap(eye_h=1.00, yaw_src='body_fallback').pose))

        # Jump vertical speed blocks false posture shift
        self.assertEqual(tr.update(_make_snap(eye_h=1.10, speed_up=1.2, tilt_deg=30.0), now=0.20, lang='ko'), ())
        self.assertEqual(tr.update(_make_snap(eye_h=1.10, speed_up=1.2, tilt_deg=30.0), now=0.40, lang='ko'), ())
        self.assertEqual(tr.posture, 'standing')

        # Real crouch (drop = 0.56 m >= 0.25 m) sustained for 0.14 s dwell
        self.assertEqual(tr.update(_make_snap(eye_h=1.10, tilt_deg=30.0), now=0.50, lang='ko'), ())
        self.assertEqual(tr.update(_make_snap(eye_h=1.10, tilt_deg=30.0), now=0.60, lang='ko'), ())
        self.assertEqual(tr.update(_make_snap(eye_h=1.10, tilt_deg=30.0), now=0.65, lang='ko'), ('앉기',))
        self.assertEqual(tr.posture, 'crouched')
        self.assertEqual(tr.format_state_summary(lang='ko'), '앉은 상태')
        self.assertEqual(tr.format_state_summary(lang='en'), 'crouched')

        # Standing back up after cooldown
        self.assertEqual(tr.update(_make_snap(eye_h=1.60, tilt_deg=30.0), now=1.30, lang='en'), ())
        self.assertEqual(tr.update(_make_snap(eye_h=1.60, tilt_deg=30.0), now=1.46, lang='en'), ('Standing',))
        self.assertEqual(tr.posture, 'standing')
        self.assertEqual(tr.format_state_summary(lang='en'), '')

    def test_gait_transitions_ramp_rejection_and_crouch_suppression(self) -> None:
        tr = OnFootLocomotionTracker()
        # First steady normal walk (2.8 m/s) latches silently
        for i in range(10):
            msgs = tr.update(_make_snap(speed_fwd=2.8), now=i * 0.08, lang='ko')
            self.assertEqual(msgs, ())
        self.assertEqual(tr.gait, 'normal')

        # Transition to sprint (4.0 m/s) emits '달리기'
        out: list[str] = []
        for i in range(10, 22):
            out.extend(tr.update(_make_snap(speed_fwd=4.0), now=i * 0.08, lang='ko'))
        self.assertEqual(out, ['달리기'])
        self.assertEqual(tr.gait, 'sprint')

        # Transition to slow walk (1.4 m/s) emits '느리게 걷기'
        out.clear()
        for i in range(25, 42):
            out.extend(tr.update(_make_snap(speed_fwd=1.4), now=i * 0.08, lang='ko'))
        self.assertEqual(out, ['느리게 걷기'])
        self.assertEqual(tr.gait, 'slow_walk')

        # Transition back to normal (2.8 m/s) emits '보통 걷기' (English check)
        out.clear()
        for i in range(45, 62):
            out.extend(tr.update(_make_snap(speed_fwd=2.8), now=i * 0.08, lang='en'))
        self.assertEqual(out, ['Normal walk'])
        self.assertEqual(tr.gait, 'normal')

        # First steady observation at sprint announces immediately after reset
        tr.reset()
        out.clear()
        for i in range(12):
            out.extend(tr.update(_make_snap(speed_fwd=4.0), now=i * 0.08, lang='ko'))
        self.assertEqual(out, ['달리기'])

        # Fast ramp 0 -> 4.0 m/s must NOT emit false '느리게 걷기' or '보통 걷기'
        tr.reset()
        out.clear()
        for idx, sp in enumerate((0.8, 1.4, 2.0, 2.7, 3.4, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0)):
            out.extend(tr.update(_make_snap(speed_fwd=sp), now=idx * 0.08, lang='ko'))
        self.assertEqual(out, ['달리기'])

        # Backward and strafe motion ignored
        tr.reset()
        for i in range(12):
            self.assertEqual(tr.update(_make_snap(speed_fwd=-1.4), now=i * 0.08, lang='ko'), ())
            self.assertEqual(tr.update(_make_snap(speed_fwd=0.2, speed_lat=1.5), now=i * 0.08 + 0.04, lang='ko'), ())

        # Stair speed (~2.3 m/s) stays normal without flickering to slow walk
        tr.reset()
        for i in range(12):
            self.assertEqual(tr.update(_make_snap(speed_fwd=2.3), now=i * 0.08, lang='ko'), ())
        self.assertEqual(tr.gait, 'normal')

        # Crouching suppresses slow-walk spam
        tr.reset()
        for t in (0.0, 0.05, 0.10):
            tr.update(_make_snap(eye_h=1.65), now=t, lang='ko')
        out.clear()
        for i in range(15):
            out.extend(tr.update(_make_snap(eye_h=1.10, speed_fwd=1.4), now=0.20 + i * 0.08, lang='ko'))
        self.assertEqual(out, ['앉기'])

    def test_monitor_integration_and_trace_fields(self) -> None:
        now = [10.0]
        mon = OnFootMonitor(clock=lambda: now[0])
        for _ in range(3):
            ev = mon.update(_make_snap(eye_h=1.65), lang='ko')
            self.assertEqual(ev.messages, ())
            now[0] += 0.05
        # Menu pause clears transient buffers cleanly
        mon.update(_make_snap(eye_h=1.10), menu_open=True, lang='ko')
        self.assertEqual(mon.locomotion_tracker.posture, 'standing')

        msgs: list[str] = []
        for _ in range(5):
            now[0] += 0.06
            msgs.extend(mon.update(_make_snap(eye_h=1.10), lang='ko').messages)
        self.assertEqual(msgs, ['앉기'])

        recorded: list[tuple[str, str, dict]] = []

        class _FakeRuntime:
            def record(self, src, kind, payload):
                recorded.append((src, kind, payload))

        snap = _make_snap(eye_h=1.10, speed_fwd=1.4)
        sol = build_onfoot_nav_solution(snap, beacon_enabled=True)
        self.assertTrue(
            maybe_record_onfoot_trace(_FakeRuntime(), snap, sol, locomotion=mon.locomotion_tracker, now=20.0),
        )
        payload = recorded[-1][2]
        self.assertAlmostEqual(payload['eye_h'], 1.10, places=3)
        self.assertEqual(payload['posture'], 'crouched')
        self.assertIn('gait', payload)


if __name__ == '__main__':
    unittest.main()
