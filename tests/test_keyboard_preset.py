"""Unit tests for the mode-managed 3-slot EliteAccessKeyboard preset."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from elite_access import i18n
from elite_access.environment import discover_install, read_bindings
from elite_access.keyboard_preset import (
    BACKUP_FILENAME,
    KEYBOARD_PRESET_SPECS,
    MANAGED_CONTEXTS,
    MOUSE_DRIFT_AXIS_TAGS,
    PRESET_FILENAME,
    PRESET_NAME,
    PresetBindingSpec,
    apply_keyboard_preset,
    keyboard_preset_status,
    restore_keyboard_preset,
)

SAMPLE_BASE_BINDS = """\ufeff<?xml version="1.0" encoding="utf-8"?>
<Root PresetName="KeyboardMouseOnly" SortOrder="0">
  <MouseXMode Value="Bindings_MouseRoll" />
  <MouseYMode Value="Bindings_MousePitch" />
  <FSSMouseXMode Value="Bindings_MouseYaw" />
  <FSSMouseYMode Value="Bindings_MousePitchInverted" />
  <SAAThirdPersonMouseXMode Value="Bindings_MouseYaw" />
  <SAAThirdPersonMouseYMode Value="Bindings_MousePitch" />
  <MouseBuggySteeringXMode Value="Bindings_MouseRoll" />
  <MouseBuggyRollingXMode Value="Bindings_MouseRoll" />
  <MouseBuggyYMode Value="Bindings_MousePitch" />
  <MouseTurretXMode Value="Bindings_MouseYaw" />
  <MouseTurretYMode Value="Bindings_MousePitch" />
  <YawLeftButton>
    <Primary Device="Keyboard" Key="Key_A" />
    <Secondary Device="{NoDevice}" Key="" />
  </YawLeftButton>
  <YawRightButton>
    <Primary Device="Keyboard" Key="Key_D" />
    <Secondary Device="{NoDevice}" Key="" />
  </YawRightButton>
  <PitchUpButton>
    <Primary Device="{NoDevice}" Key="" />
    <Secondary Device="{NoDevice}" Key="" />
  </PitchUpButton>
  <PitchDownButton>
    <Primary Device="{NoDevice}" Key="" />
    <Secondary Device="{NoDevice}" Key="" />
  </PitchDownButton>
  <RollLeftButton>
    <Primary Device="{NoDevice}" Key="" />
    <Secondary Device="{NoDevice}" Key="" />
  </RollLeftButton>
  <RollRightButton>
    <Primary Device="{NoDevice}" Key="" />
    <Secondary Device="{NoDevice}" Key="" />
  </RollRightButton>
  <ForwardKey>
    <Primary Device="Keyboard" Key="Key_W" />
    <Secondary Device="{NoDevice}" Key="" />
  </ForwardKey>
  <BackwardKey>
    <Primary Device="Keyboard" Key="Key_S" />
    <Secondary Device="{NoDevice}" Key="" />
  </BackwardKey>
  <SetSpeedZero>
    <Primary Device="Keyboard" Key="Key_X" />
    <Secondary Device="{NoDevice}" Key="" />
  </SetSpeedZero>
  <PrimaryFire>
    <Primary Device="Mouse" Key="Mouse_1" />
    <Secondary Device="{NoDevice}" Key="" />
  </PrimaryFire>
  <SecondaryFire>
    <Primary Device="Mouse" Key="Mouse_2" />
    <Secondary Device="{NoDevice}" Key="" />
  </SecondaryFire>
  <ShipSpotLightToggle>
    <Primary Device="Keyboard" Key="Key_Insert" />
    <Secondary Device="{NoDevice}" Key="" />
  </ShipSpotLightToggle>
  <MicrophoneMute>
    <Primary Device="Keyboard" Key="Key_backslash" />
    <Secondary Device="{NoDevice}" Key="" />
  </MicrophoneMute>
  <CyclePreviousPage>
    <Primary Device="Keyboard" Key="Key_Z" />
    <Secondary Device="Keyboard" Key="Key_Insert" />
  </CyclePreviousPage>
  <OrderRequestDock>
    <Primary Device="Keyboard" Key="Key_Numpad_0" />
    <Secondary Device="{NoDevice}" Key="" />
  </OrderRequestDock>
  <EjectAllCargo>
    <Primary Device="Keyboard" Key="Key_End" />
    <Secondary Device="{NoDevice}" Key="" />
  </EjectAllCargo>
  <EjectAllCargo_Buggy>
    <Primary Device="Keyboard" Key="Key_End" />
    <Secondary Device="{NoDevice}" Key="" />
  </EjectAllCargo_Buggy>
  <ExplorationFSSDiscoveryScan>
    <Primary Device="Mouse" Key="Mouse_3" />
    <Secondary Device="{NoDevice}" Key="" />
  </ExplorationFSSDiscoveryScan>
  <ExplorationFSSZoomIn>
    <Primary Device="Mouse" Key="Mouse_1" />
    <Secondary Device="{NoDevice}" Key="" />
  </ExplorationFSSZoomIn>
  <ExplorationFSSZoomOut>
    <Primary Device="Mouse" Key="Mouse_2" />
    <Secondary Device="{NoDevice}" Key="" />
  </ExplorationFSSZoomOut>
  <ExplorationSAAChangeScannedAreaViewToggle>
    <Primary Device="Mouse" Key="Mouse_3" />
    <Secondary Device="{NoDevice}" Key="" />
  </ExplorationSAAChangeScannedAreaViewToggle>
  <PhotoCameraToggle_Buggy>
    <Primary Device="Keyboard" Key="Key_Space">
      <Modifier Device="Keyboard" Key="Key_LeftControl" />
      <Modifier Device="Keyboard" Key="Key_LeftAlt" />
    </Primary>
    <Secondary Device="{NoDevice}" Key="" />
  </PhotoCameraToggle_Buggy>
  <VerticalThrustersButton>
    <Primary Device="Keyboard" Key="Key_Space" />
    <Secondary Device="{NoDevice}" Key="" />
  </VerticalThrustersButton>
  <BuggyPrimaryFireButton>
    <Primary Device="Mouse" Key="Mouse_1" />
    <Secondary Device="{NoDevice}" Key="" />
  </BuggyPrimaryFireButton>
  <BuggySecondaryFireButton>
    <Primary Device="Mouse" Key="Mouse_2" />
    <Secondary Device="{NoDevice}" Key="" />
  </BuggySecondaryFireButton>
  <SelectTarget_Buggy>
    <Primary Device="Mouse" Key="Mouse_2" />
    <Secondary Device="{NoDevice}" Key="" />
  </SelectTarget_Buggy>
  <MouseHumanoidXMode Value="Bindings_MouseYaw" />
  <MouseHumanoidYMode Value="Bindings_MousePitch" />
  <MouseHumanoidSensitivity Value="3.0" />
  <HumanoidWalkButton>
    <Primary Device="Keyboard" Key="Key_Slash" />
    <Secondary Device="{NoDevice}" Key="" />
  </HumanoidWalkButton>
  <HumanoidItemWheelButton>
    <Primary Device="Keyboard" Key="Key_LeftAlt" />
    <Secondary Device="Keyboard" Key="Key_LeftAlt" />
  </HumanoidItemWheelButton>
  <HumanoidPrimaryFireButton>
    <Primary Device="Mouse" Key="Mouse_1" />
    <Secondary Device="{NoDevice}" Key="" />
  </HumanoidPrimaryFireButton>
  <HumanoidZoomButton>
    <Primary Device="Mouse" Key="Mouse_2" />
    <Secondary Device="{NoDevice}" Key="" />
  </HumanoidZoomButton>
  <HumanoidUtilityWheelCycleMode>
    <Primary Device="Mouse" Key="Mouse_2" />
    <Secondary Device="{NoDevice}" Key="" />
  </HumanoidUtilityWheelCycleMode>
  <HumanoidSelectNextWeaponButton>
    <Primary Device="Mouse" Key="Neg_Mouse_ZAxis" />
    <Secondary Device="{NoDevice}" Key="" />
  </HumanoidSelectNextWeaponButton>
  <HumanoidSelectPreviousWeaponButton>
    <Primary Device="Mouse" Key="Pos_Mouse_ZAxis" />
    <Secondary Device="{NoDevice}" Key="" />
  </HumanoidSelectPreviousWeaponButton>
  <HumanoidToggleShieldBoosterModuleButton>
    <Primary Device="Keyboard" Key="Key_4" />
    <Secondary Device="Keyboard" Key="Key_LeftArrow" />
  </HumanoidToggleShieldBoosterModuleButton>
  <HumanoidToggleJumpAssistModuleButton>
    <Primary Device="Keyboard" Key="Key_5" />
    <Secondary Device="Keyboard" Key="Key_UpArrow" />
  </HumanoidToggleJumpAssistModuleButton>
  <HumanoidToggleWeaponBoosterModuleButton>
    <Primary Device="Keyboard" Key="Key_6" />
    <Secondary Device="Keyboard" Key="Key_RightArrow" />
  </HumanoidToggleWeaponBoosterModuleButton>
  <HumanoidPulseScanButton>
    <Primary Device="Keyboard" Key="Key_B" />
    <Secondary Device="Keyboard" Key="Key_DownArrow" />
  </HumanoidPulseScanButton>
</Root>
"""


def _modes_for_action(tag: str) -> list[str]:
    low = tag.lower()
    if (
        low.startswith('humanoid')
        or 'humanoid' in low
        or 'onfoot' in low
        or 'settlement' in low
        or 'construction' in low
        or 'colonisation' in low
    ):
        return ['on_foot']
    if 'buggy' in low or tag in (
        'SteerLeftButton', 'SteerRightButton', 'VerticalThrustersButton',
        'ToggleDriveAssist', 'RecallDismissShip', 'IncreaseSpeedButtonMax',
        'DecreaseSpeedButtonMax',
    ):
        return ['srv']
    if tag.startswith('ExplorationFSS'):
        return ['fss']
    if tag.startswith(('ExplorationSAA', 'SAAThirdPerson')):
        return ['saa']
    if any(
        w in low
        for w in (
            'freecam', 'vanitycam', 'cam', 'fstop', 'focusdistance', 'blur',
            'toggleadvancemode', 'togglerotationlock', 'quitcamera', 'fixcamera',
            'storecam', 'commandercreator', 'storetoggle',
        )
    ):
        if tag in ('PhotoCameraToggle', 'ToggleVanityCamera'):
            return ['ship']
        return ['camera_map']
    if tag.startswith('UI_') or tag in (
        'CycleNextPanel', 'CyclePreviousPanel', 'CycleNextPage',
        'CyclePreviousPage', 'Pause', 'UIFocus',
    ):
        return ['ui']
    if tag.startswith('MultiCrew'):
        return ['multicrew']
    if tag in ('ShowPGScoreSummaryInput', 'HMDReset', 'MicrophoneMute', 'OpenCodexGoToDiscovery'):
        return ['ship', 'srv']
    if tag in ('GalaxyMapOpen', 'SystemMapOpen'):
        return ['ship']
    if tag == 'GalaxyMapHome':
        return ['camera_map']
    return ['ship']


class KeyboardPresetTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.install = self.root / 'install'
        schemes = self.install / 'Products' / 'elite-dangerous-odyssey-64' / 'ControlSchemes'
        schemes.mkdir(parents=True)
        (schemes / 'KeyboardMouseOnly.binds').write_text(SAMPLE_BASE_BINDS, encoding='utf-8')
        self.bdir = self.root / 'Bindings'
        self.bdir.mkdir(parents=True)
        self.orig_selector = 'KeyboardMouseOnly\nKeyboardMouseOnly\nKeyboardMouseOnly\nKeyboardMouseOnly\n'
        (self.bdir / 'StartPreset.4.start').write_text(self.orig_selector, encoding='utf-8')

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_spec_dataclass_is_backwards_compatible(self) -> None:
        legacy = PresetBindingSpec('PitchUpButton', 'Key_I', '기수 올리기', 'I')
        self.assertEqual(legacy.context, 'ship')
        self.assertEqual(legacy.modifiers, ())
        self.assertFalse(legacy.unbind)
        self.assertEqual(legacy.label_en, '')

    def test_apply_is_verified_idempotent_and_restores_cleanly(self) -> None:
        before = keyboard_preset_status(directory=self.bdir, install_root=self.install)
        self.assertFalse(before['installed'])
        self.assertFalse(before['active'])
        self.assertFalse(before['all_managed_active'])
        self.assertEqual(before['managed_contexts'], list(MANAGED_CONTEXTS))
        self.assertEqual(before['ship_preset'], 'KeyboardMouseOnly')

        applied = apply_keyboard_preset(directory=self.bdir, install_root=self.install)
        self.assertTrue(applied['applied'])
        self.assertTrue(applied['installed'])
        self.assertTrue(applied['active'])
        self.assertTrue(applied['all_managed_active'])
        self.assertEqual(applied['managed_contexts'], ['general', 'ship', 'srv', 'on_foot'])
        self.assertTrue(applied['backup_exists'])
        self.assertEqual(applied['ship_preset'], PRESET_NAME)
        self.assertEqual(applied['preset_by_context']['general'], PRESET_NAME)
        self.assertEqual(applied['preset_by_context']['ship'], PRESET_NAME)
        self.assertEqual(applied['preset_by_context']['srv'], PRESET_NAME)
        self.assertEqual(applied['preset_by_context']['on_foot'], PRESET_NAME)
        self.assertTrue((self.bdir / PRESET_FILENAME).is_file())
        self.assertTrue((self.bdir / BACKUP_FILENAME).is_file())

        parsed = read_bindings(directory=self.bdir, install_root=self.install)
        self.assertTrue(parsed['confirmed'])
        preset_xml = (self.bdir / PRESET_FILENAME).read_text(encoding='utf-8-sig')
        xml_root = ET.fromstring(preset_xml)

        for spec in KEYBOARD_PRESET_SPECS:
            ctx_actions = parsed['actions_by_context'][spec.context]
            action_el = xml_root.find(spec.action)
            self.assertIsNotNone(action_el, f'Missing XML element for {spec.action}')
            if spec.unbind:
                self.assertNotIn(spec.action, ctx_actions, f'{spec.action} should be unbound')
                prim = action_el.find('Primary')
                sec = action_el.find('Secondary')
                self.assertEqual((prim.get('Device'), prim.get('Key')), ('{NoDevice}', ''))
                self.assertEqual((sec.get('Device'), sec.get('Key')), ('{NoDevice}', ''))
            else:
                self.assertIn(spec.action, ctx_actions, f'{spec.action} missing in context {spec.context}')
                self.assertEqual(ctx_actions[spec.action][0]['key'], spec.key)
                self.assertEqual(ctx_actions[spec.action][0]['modifiers'], list(spec.modifiers))

        ship = parsed['actions_by_context']['ship']
        general = parsed['actions_by_context']['general']
        srv = parsed['actions_by_context']['srv']

        # v2 right-hand 3-axis rotation & left-hand 3-axis thrust/throttle.
        self.assertEqual(ship['PitchUpButton'][0]['key'], 'Key_I')
        self.assertEqual(ship['PitchDownButton'][0]['key'], 'Key_K')
        self.assertEqual(ship['YawLeftButton'][0]['key'], 'Key_J')
        self.assertEqual(ship['YawRightButton'][0]['key'], 'Key_L')
        self.assertEqual(ship['RollLeftButton'][0]['key'], 'Key_U')
        self.assertEqual(ship['RollRightButton'][0]['key'], 'Key_O')
        self.assertEqual(ship['LeftThrustButton'][0]['key'], 'Key_A')
        self.assertEqual(ship['RightThrustButton'][0]['key'], 'Key_D')
        self.assertEqual(ship['ForwardKey'][0]['key'], 'Key_W')

        # Right-hand FSD & ship toggles live on Left Ctrl (never Left Shift + U/O/J/K/L!).
        for act, k in (
            ('HyperSuperCombination', 'Key_J'),
            ('Supercruise', 'Key_H'),
            ('TargetNextRouteSystem', 'Key_K'),
            ('LandingGearToggle', 'Key_L'),
            ('DeployHardpointToggle', 'Key_U'),
        ):
            self.assertEqual(ship[act][0]['key'], k)
            self.assertEqual(ship[act][0]['modifiers'], ['Key_LeftControl'])
        self.assertEqual(general['OpenCodexGoToDiscovery'][0]['key'], 'Key_O')
        self.assertEqual(general['OpenCodexGoToDiscovery'][0]['modifiers'], ['Key_LeftControl'])

        # Primary/Secondary fire map to Space/B while preserving Mouse_1/Mouse_2 as secondary in XML.
        self.assertEqual(ship['PrimaryFire'][0]['key'], 'Key_Space')
        self.assertEqual(ship['SecondaryFire'][0]['key'], 'Key_B')
        self.assertIn('Device="Mouse" Key="Mouse_1"', preset_xml)
        self.assertIn('Device="Mouse" Key="Mouse_2"', preset_xml)
        self.assertIn('Device="Mouse" Key="Mouse_3"', preset_xml)

        # Modifiers serialize properly as <Modifier Device="Keyboard" Key="..." /> children.
        self.assertEqual(ship['SetSpeed50'][0]['key'], 'Key_2')
        self.assertEqual(ship['SetSpeed50'][0]['modifiers'], ['Key_LeftShift'])
        self.assertEqual(ship['DeployHeatSink'][0]['key'], 'Key_X')
        self.assertEqual(ship['DeployHeatSink'][0]['modifiers'], ['Key_LeftShift'])
        self.assertEqual(ship['FireChaffLauncher'][0]['key'], 'Key_C')
        self.assertEqual(ship['FireChaffLauncher'][0]['modifiers'], ['Key_LeftShift'])
        self.assertEqual(ship['UseShieldCell'][0]['key'], 'Key_V')
        self.assertEqual(ship['UseShieldCell'][0]['modifiers'], ['Key_LeftShift'])
        self.assertEqual(ship['ChargeECM'][0]['key'], 'Key_B')
        self.assertEqual(ship['ChargeECM'][0]['modifiers'], ['Key_LeftShift'])
        self.assertEqual(ship['CycleNextHostileTarget'][0]['key'], 'Key_Comma')
        self.assertEqual(ship['CyclePreviousHostileTarget'][0]['key'], 'Key_Period')
        self.assertEqual(ship['OrderRequestDock'][0]['key'], 'Key_5')
        self.assertEqual(ship['OrderRequestDock'][0]['modifiers'], ['Key_LeftControl'])

        # NVDA conflicts & bare Left Shift UIFocus removed cleanly.
        self.assertEqual(len(general['CyclePreviousPage']), 1)
        self.assertEqual(general['CyclePreviousPage'][0]['key'], 'Key_Z')
        self.assertNotIn('UIFocus', general)
        self.assertNotIn('UIFocus_Buggy', srv)
        self.assertNotIn('ShipSpotLightToggle', ship)
        self.assertNotIn('NightVisionToggle', ship)
        self.assertNotIn('HeadlightsBuggyButton', srv)
        self.assertNotIn('Key_Insert', preset_xml)
        self.assertNotIn('Key_Numpad_0', preset_xml)

        # SRV WASD drive + IJKL air pitch/turret + Space conflict resolved cleanly.
        self.assertEqual(srv['IncreaseSpeedButtonMax'][0]['key'], 'Key_W')
        self.assertEqual(srv['DecreaseSpeedButtonMax'][0]['key'], 'Key_S')
        self.assertEqual(srv['BuggyPitchUpButton'][0]['key'], 'Key_I')
        self.assertEqual(srv['BuggyPitchDownButton'][0]['key'], 'Key_K')
        self.assertEqual(srv['BuggyTurretYawLeftButton'][0]['key'], 'Key_J')
        self.assertEqual(srv['BuggyTurretYawRightButton'][0]['key'], 'Key_L')
        self.assertEqual(srv['ToggleBuggyTurretButton'][0]['modifiers'], ['Key_LeftControl'])
        self.assertEqual(srv['RecallDismissShip'][0]['modifiers'], ['Key_LeftControl'])
        self.assertEqual(srv['AutoBreakBuggyButton'][0]['key'], 'Key_X')
        self.assertEqual(srv['AutoBreakBuggyButton'][0]['modifiers'], [])
        self.assertEqual(srv['BuggyPrimaryFireButton'][0]['key'], 'Key_Space')
        self.assertEqual(srv['VerticalThrustersButton'][0]['key'], 'Key_F')
        self.assertNotIn('PhotoCameraToggle_Buggy', srv)

        # All 11 mouse-drift axis modes are explicitly cleared.
        for axis_tag in MOUSE_DRIFT_AXIS_TAGS:
            axis_el = xml_root.find(axis_tag)
            self.assertIsNotNone(axis_el, f'Missing mouse axis tag {axis_tag}')
            self.assertEqual(axis_el.get('Value'), '', f'{axis_tag} should be empty')

        # Legacy 1-slot selector (ship only) is NOT treated as all_managed_active.
        (self.bdir / 'StartPreset.4.start').write_text(
            f'KeyboardMouseOnly\n{PRESET_NAME}\nKeyboardMouseOnly\nKeyboardMouseOnly\n',
            encoding='utf-8',
        )
        partial = keyboard_preset_status(directory=self.bdir, install_root=self.install)
        self.assertEqual(partial['ship_preset'], PRESET_NAME)
        self.assertFalse(partial['active'])
        self.assertFalse(partial['all_managed_active'])

        # Re-applying upgrades back to 3-slot and does not clobber the original backup.
        reapplied = apply_keyboard_preset(directory=self.bdir, install_root=self.install)
        self.assertTrue(reapplied['active'])
        self.assertEqual((self.bdir / BACKUP_FILENAME).read_text(encoding='utf-8'), self.orig_selector)

        # Bilingual summary labels and restart note work cleanly in both KO and EN.
        with i18n.use_language('en'):
            en_applied = apply_keyboard_preset(directory=self.bdir, install_root=self.install)
            self.assertIn('EliteAccessKeyboard', en_applied['restart_note'])
            self.assertIn('restart', en_applied['restart_note'].lower())
            en_pitch = next(b for b in en_applied['bindings'] if b['action'] == 'PitchUpButton')
            self.assertEqual(en_pitch['label'], 'Pitch Up')

        restored = restore_keyboard_preset(directory=self.bdir, install_root=self.install, remove_preset_file=True)
        self.assertTrue(restored['restored'])
        self.assertEqual(restored['restored_from'], 'backup')
        self.assertFalse(restored['active'])
        self.assertFalse(restored['installed'])
        self.assertEqual((self.bdir / 'StartPreset.4.start').read_text(encoding='utf-8'), self.orig_selector)

    def test_zero_collisions_and_zero_nvda_conflicts_against_installed_keyboard_mouse_only(self) -> None:
        try:
            inst = discover_install()
        except Exception as err:
            self.skipTest(f'Elite Dangerous install not available: {err}')
        install_root = Path(inst['install_root'])
        km_binds = install_root / 'Products' / 'elite-dangerous-odyssey-64' / 'ControlSchemes' / 'KeyboardMouseOnly.binds'
        if not km_binds.is_file():
            self.skipTest(f'KeyboardMouseOnly.binds not found: {km_binds}')

        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            (bdir / 'StartPreset.4.start').write_text(
                'KeyboardMouseOnly\nKeyboardMouseOnly\nKeyboardMouseOnly\nKeyboardMouseOnly\n',
                encoding='utf-8',
            )
            applied = apply_keyboard_preset(directory=bdir, install_root=install_root)
            self.assertTrue(applied['active'])
            self.assertEqual(applied['preset_by_context']['general'], PRESET_NAME)
            self.assertEqual(applied['preset_by_context']['ship'], PRESET_NAME)
            self.assertEqual(applied['preset_by_context']['srv'], PRESET_NAME)
            self.assertEqual(applied['preset_by_context']['on_foot'], PRESET_NAME)

            xml_root = ET.fromstring((bdir / PRESET_FILENAME).read_text(encoding='utf-8-sig'))
            allowed_stock_pairs = (
                {'SteerLeftButton', 'BuggyRollLeftButton'},
                {'SteerRightButton', 'BuggyRollRightButton'},
                {'BuggyPitchUpButton', 'BuggyTurretPitchUpButton'},
                {'BuggyPitchDownButton', 'BuggyTurretPitchDownButton'},
                {'ExplorationFSSEnter', 'ExplorationFSSQuit'},
            )
            for mode in ('ship', 'ui', 'fss', 'saa', 'srv'):
                chord_map: dict[tuple[str, tuple[str, ...]], set[str]] = {}
                for child in xml_root:
                    if mode not in _modes_for_action(child.tag):
                        continue
                    for slot in ('Primary', 'Secondary'):
                        el = child.find(slot)
                        if el is not None and el.get('Device') == 'Keyboard' and el.get('Key'):
                            key = el.get('Key', '')
                            self.assertNotIn('Insert', key, f'NVDA Insert conflict left on {child.tag} ({slot})')
                            self.assertNotIn('Numpad', key, f'NVDA Numpad conflict left on {child.tag} ({slot})')
                            mods = tuple(
                                sorted(
                                    m.get('Key', '').casefold()
                                    for m in el.findall('Modifier')
                                    if m.get('Device') == 'Keyboard'
                                )
                            )
                            chord_map.setdefault((key.casefold(), mods), set()).add(child.tag)
                collisions = {
                    chord: sorted(tags)
                    for chord, tags in chord_map.items()
                    if len(tags) > 1 and tags not in allowed_stock_pairs
                }
                self.assertEqual(collisions, {}, f'Unexpected key collisions in mode {mode}: {collisions}')

            for axis_tag in MOUSE_DRIFT_AXIS_TAGS:
                el = xml_root.find(axis_tag)
                self.assertIsNotNone(el)
                self.assertEqual(el.get('Value'), '')

            # Right-hand dogfight steering keys must NEVER be paired with Left Shift
            # (prevents accidental hardpoint retract / gear / FSD while using Shift+X/C/V/B or Shift+1..4).
            right_hand_steer = {'key_u', 'key_o', 'key_i', 'key_k', 'key_j', 'key_l'}
            for mode in ('ship', 'srv'):
                for child in xml_root:
                    if mode not in _modes_for_action(child.tag):
                        continue
                    for slot in ('Primary', 'Secondary'):
                        el = child.find(slot)
                        if el is None or el.get('Device') != 'Keyboard':
                            continue
                        key = (el.get('Key') or '').casefold()
                        mods = {m.get('Key', '').casefold() for m in el.findall('Modifier') if m.get('Device') == 'Keyboard'}
                        if key in right_hand_steer:
                            self.assertNotIn(
                                'key_leftshift',
                                mods,
                                f'Dogfight Left Shift + right-hand steering collision on {child.tag} ({key})',
                            )

    def _write_own_preset(self, body: str) -> None:
        (self.bdir / PRESET_FILENAME).write_text(
            f'<Root PresetName="{PRESET_NAME}" MajorVersion="4" MinorVersion="2">{body}</Root>', encoding='utf-8')
        (self.bdir / 'StartPreset.4.start').write_text(
            f'{PRESET_NAME}\n{PRESET_NAME}\n{PRESET_NAME}\nKeyboardMouseOnly\n', encoding='utf-8')

    def _apply(self) -> tuple[dict, ET.Element]:
        result = apply_keyboard_preset(directory=self.bdir, install_root=self.install)
        return result, ET.fromstring((self.bdir / PRESET_FILENAME).read_text(encoding='utf-8-sig'))

    def _slots(self, root: ET.Element, action: str) -> list[tuple]:
        return [(el.get('Device'), el.get('Key'), [m.get('Key') for m in el.findall('Modifier')])
                for el in map(root.find(action).find, ('Primary', 'Secondary'))]

    def test_reapplying_keeps_controller_inputs_and_resets_keys(self) -> None:
        self._write_own_preset(
            '<ThrottleRange Value="Bindings_ThrottleForewardOnly" />'
            '<PitchAxisRaw><Binding Device="231D0201" Key="Joy_YAxis" /><Inverted Value="1" />'
            '<Deadzone Value="0.05" /></PitchAxisRaw>'
            '<LandingGearToggle><Primary Device="231D0201" Key="Joy_3"><Modifier Device="231D0201" Key="Joy_9" />'
            '</Primary><Secondary Device="{NoDevice}" Key="" /></LandingGearToggle>'
            '<UI_Up><Primary Device="231D0201" Key="Joy_POV1Up" /><Secondary Device="Keyboard" Key="Key_P" /></UI_Up>'
            '<PrimaryFire><Primary Device="231D0201" Key="Joy_1" /><Secondary Device="231D0201" Key="Joy_2" />'
            '</PrimaryFire>'
            '<EjectAllCargo><Primary Device="Keyboard" Key="Key_P" /><Secondary Device="231D0201" Key="Joy_8" />'
            '</EjectAllCargo>'
            '<UseBoostJuice><Primary Device="231D0201" Key="Joy_5" /><Secondary Device="231D0201" Key="Joy_6" />'
            '</UseBoostJuice>')
        old = (self.bdir / PRESET_FILENAME).read_bytes()

        with i18n.use_language('en'):
            result, root = self._apply()

        self.assertEqual(root.find('ThrottleRange').get('Value'), 'Bindings_ThrottleForewardOnly')
        pitch = root.find('PitchAxisRaw')
        self.assertEqual(pitch.find('Binding').attrib, {'Device': '231D0201', 'Key': 'Joy_YAxis'})
        self.assertEqual(pitch.find('Inverted').get('Value'), '1')
        self.assertEqual(pitch.find('Deadzone').get('Value'), '0.05')
        stick, empty = '231D0201', ('{NoDevice}', '', [])
        self.assertEqual(self._slots(root, 'LandingGearToggle'),
                         [('Keyboard', 'Key_L', ['Key_LeftControl']), (stick, 'Joy_3', ['Joy_9'])])
        self.assertEqual(self._slots(root, 'UI_Up'), [('Keyboard', 'Key_W', []), (stick, 'Joy_POV1Up', [])])
        self.assertEqual(self._slots(root, 'PrimaryFire'), [('Keyboard', 'Key_Space', []), (stick, 'Joy_1', [])])
        self.assertEqual(self._slots(root, 'EjectAllCargo'), [(stick, 'Joy_8', []), empty])
        self.assertEqual(self._slots(root, 'UseBoostJuice'), [(stick, 'Joy_5', []), (stick, 'Joy_6', [])])
        self.assertEqual(result['controller_actions_kept'], 6)
        self.assertEqual(result['controller_buttons_replaced'], ['Primary Fire / Scan'])
        self.assertEqual([Path(p).read_bytes() for p in result['preset_file_backups']], [old])

        # A second run changes nothing, so it also makes no second backup.
        once = (self.bdir / PRESET_FILENAME).read_bytes()
        again, _root = self._apply()
        self.assertEqual((self.bdir / PRESET_FILENAME).read_bytes(), once)
        self.assertEqual(again['controller_buttons_replaced'], [])
        self.assertEqual(again['preset_file_backups'], [])

    def test_first_apply_over_a_custom_layout_moves_buttons_next_to_the_keys(self) -> None:
        (self.bdir / 'Custom.4.2.binds').write_text(
            '<Root PresetName="Custom" MajorVersion="4" MinorVersion="2">'
            '<ThrottleRange Value="Bindings_ThrottleForewardOnly" />'
            '<ThrottleAxis><Binding Device="GamePad" Key="Pad_LStickY" /><Inverted Value="1" /></ThrottleAxis>'
            '<LandingGearToggle><Primary Device="GamePad" Key="Pad_A" /><Secondary Device="Keyboard" Key="Key_P" />'
            '</LandingGearToggle>'
            '<UseBoostJuice><Primary Device="GamePad" Key="Pad_B" /><Secondary Device="Keyboard" Key="Key_P" />'
            '</UseBoostJuice></Root>', encoding='utf-8')
        (self.bdir / 'StartPreset.4.start').write_text('Custom\n' * 4, encoding='utf-8')
        result, root = self._apply()
        self.assertTrue(result['active'])
        self.assertEqual(root.find('ThrottleAxis').find('Binding').get('Key'), 'Pad_LStickY')
        self.assertEqual(root.find('ThrottleRange').get('Value'), 'Bindings_ThrottleForewardOnly')
        self.assertEqual(self._slots(root, 'LandingGearToggle'),
                         [('Keyboard', 'Key_L', ['Key_LeftControl']), ('GamePad', 'Pad_A', [])])
        # The preset sets no key here, so the player's own order stays.
        self.assertEqual(self._slots(root, 'UseBoostJuice'),
                         [('GamePad', 'Pad_B', []), ('Keyboard', 'Key_P', [])])

    def test_damaged_preset_file_is_backed_up_and_replaced(self) -> None:
        self._write_own_preset('')
        (self.bdir / PRESET_FILENAME).write_text('<Root', encoding='utf-8')
        result, _root = self._apply()
        self.assertTrue(result['active'])
        self.assertEqual(result['controller_actions_kept'], 0)
        self.assertEqual([Path(p).read_text(encoding='utf-8') for p in result['preset_file_backups']], ['<Root'])

    def test_surface_scanner_can_be_aimed_and_firing_does_not_turn_the_view(self) -> None:
        _result, root = self._apply()
        for action, key in (('SAAThirdPersonPitchUpButton', 'Key_I'), ('SAAThirdPersonPitchDownButton', 'Key_K'),
                            ('SAAThirdPersonYawLeftButton', 'Key_J'), ('SAAThirdPersonYawRightButton', 'Key_L')):
            self.assertEqual(self._slots(root, action)[0], ('Keyboard', key, []))
        view = self._slots(root, 'ExplorationSAAChangeScannedAreaViewToggle')[0]
        self.assertNotEqual(view, self._slots(root, 'PrimaryFire')[0])

    def test_no_left_shift_on_right_hand_steering_keys_offline(self) -> None:
        """Pure-offline CI guard: right-hand steering keys must never be paired with Left Shift."""
        right_hand_steer = {'key_u', 'key_o', 'key_i', 'key_k', 'key_j', 'key_l'}
        for spec in KEYBOARD_PRESET_SPECS:
            if spec.unbind:
                continue
            if spec.key.casefold() in right_hand_steer:
                mods_low = {m.casefold() for m in spec.modifiers}
                self.assertNotIn(
                    'key_leftshift',
                    mods_low,
                    f'Dogfight Left Shift + right-hand steering collision in spec {spec.action} ({spec.key})',
                )
        apply_keyboard_preset(directory=self.bdir, install_root=self.install)
        xml_root = ET.fromstring((self.bdir / PRESET_FILENAME).read_text(encoding='utf-8-sig'))
        for child in xml_root:
            for slot in ('Primary', 'Secondary'):
                el = child.find(slot)
                if el is None or el.get('Device') != 'Keyboard':
                    continue
                key = (el.get('Key') or '').casefold()
                mods = {m.get('Key', '').casefold() for m in el.findall('Modifier') if m.get('Device') == 'Keyboard'}
                if key in right_hand_steer:
                    self.assertNotIn(
                        'key_leftshift',
                        mods,
                        f'Dogfight Left Shift + right-hand steering collision in XML {child.tag} ({key})',
                    )

    def test_launcher_shortcut_help_matches_actual_hotkeys_and_v2_preset(self) -> None:
        from elite_access.launcher_controller import shortcut_help_text

        for lang in ('ko', 'en'):
            txt = shortcut_help_text(lang=lang)
            self.assertIn('Ctrl + Alt + F9', txt)
            self.assertIn('Ctrl + Alt + F10', txt)
            self.assertIn('Ctrl + Alt + F11', txt)
            self.assertIn('Ctrl + Alt + F12', txt)
            self.assertNotIn('Ctrl + Alt + H', txt)
            self.assertIn('Ctrl+J', txt)
            self.assertIn('Ctrl+U', txt)
            self.assertIn('Shift+V', txt)
            self.assertNotIn('Shift + 화살표' if lang == 'ko' else 'Shift + Arrows', txt)
            self.assertNotIn('Ctrl + Home', txt)
            self.assertIn('Vernier', txt)
            self.assertIn('60 Hz', txt)
            self.assertIn('모드 전환 K' if lang == 'ko' else 'cycle mode K', txt)
            self.assertIn('[ / ]', txt)

    def test_read_bindings_extracts_on_foot_mouse_look_metadata(self) -> None:
        from elite_access.environment import read_bindings

        stock = read_bindings(directory=self.bdir, install_root=self.install)
        ml_stock = stock.get('on_foot_mouse_look')
        self.assertIsInstance(ml_stock, dict)
        self.assertEqual(ml_stock['x_mode'], 'Bindings_MouseYaw')
        self.assertEqual(ml_stock['y_mode'], 'Bindings_MousePitch')
        self.assertAlmostEqual(ml_stock['sensitivity'], 3.0, places=2)

        apply_keyboard_preset(directory=self.bdir, install_root=self.install)
        parsed = read_bindings(directory=self.bdir, install_root=self.install)
        ml_kb = parsed.get('on_foot_mouse_look')
        self.assertIsInstance(ml_kb, dict)
        self.assertEqual(ml_kb['x_mode'], '')
        self.assertEqual(ml_kb['y_mode'], '')
        self.assertAlmostEqual(ml_kb['rotate_sensitivity'], 0.24, places=2)
        self.assertAlmostEqual(ml_kb['pitch_sensitivity'], 0.25, places=2)
        xml_root = ET.fromstring((self.bdir / PRESET_FILENAME).read_text(encoding='utf-8-sig'))
        self.assertEqual(xml_root.find('HumanoidRotateSensitivity').get('Value'), '0.24')
        self.assertEqual(xml_root.find('HumanoidPitchSensitivity').get('Value'), '0.25')
        on_foot = parsed['actions_by_context']['on_foot']
        self.assertEqual(on_foot['HumanoidRotateLeftButton'][0]['key'], 'Key_LeftArrow')
        self.assertEqual(on_foot['HumanoidRotateRightButton'][0]['key'], 'Key_RightArrow')
        self.assertEqual(on_foot['HumanoidPitchUpButton'][0]['key'], 'Key_UpArrow')
        self.assertEqual(on_foot['HumanoidPitchDownButton'][0]['key'], 'Key_DownArrow')
        self.assertEqual(on_foot['HumanoidWalkButton'][0]['key'], 'Key_Z')
        self.assertEqual(on_foot['HumanoidItemWheelButton'][0]['key'], 'Key_I')
        self.assertEqual(len(on_foot['HumanoidItemWheelButton']), 1)
        self.assertEqual(on_foot['HumanoidZoomButton'][0]['key'], 'Key_O')
        self.assertEqual(on_foot['HumanoidUtilityWheelCycleMode'][0]['key'], 'Key_K')
        self.assertEqual(on_foot['HumanoidSelectPreviousWeaponButton'][0]['key'], 'Key_LeftBracket')
        self.assertEqual(on_foot['HumanoidSelectNextWeaponButton'][0]['key'], 'Key_RightBracket')
        self.assertEqual(self._slots(xml_root, 'HumanoidUtilityWheelCycleMode')[1][:2], ('Mouse', 'Mouse_2'))
        self.assertEqual(self._slots(xml_root, 'HumanoidSelectPreviousWeaponButton')[1][:2], ('Mouse', 'Pos_Mouse_ZAxis'))
        self.assertEqual(self._slots(xml_root, 'HumanoidSelectNextWeaponButton')[1][:2], ('Mouse', 'Neg_Mouse_ZAxis'))
        self.assertEqual(on_foot['HumanoidPrimaryFireButton'][0]['key'], 'Key_RightControl')
        self.assertEqual(len(on_foot['HumanoidToggleJumpAssistModuleButton']), 1)

    def test_fss_and_srv_vertical_pitch_labels_and_docs_match_uninverted_bindings(self) -> None:
        from elite_access.launcher_controller import shortcut_help_text

        specs = {s.action: s for s in KEYBOARD_PRESET_SPECS}
        # Elite Dangerous FSS pitch buttons act opposite to their tag names:
        # Decrease tilts the camera UP and Increase tilts the camera DOWN.
        self.assertEqual(specs['ExplorationFSSCameraPitchDecreaseButton'].key, 'Key_I')
        self.assertIn('위로', specs['ExplorationFSSCameraPitchDecreaseButton'].label_kr)
        self.assertEqual(specs['ExplorationFSSCameraPitchDecreaseButton'].label_en, 'FSS Camera Look Up')
        self.assertEqual(specs['ExplorationFSSCameraPitchIncreaseButton'].key, 'Key_K')
        self.assertIn('아래로', specs['ExplorationFSSCameraPitchIncreaseButton'].label_kr)
        self.assertEqual(specs['ExplorationFSSCameraPitchIncreaseButton'].label_en, 'FSS Camera Look Down')

        apply_keyboard_preset(directory=self.bdir, install_root=self.install)
        tree = ET.parse(self.bdir / PRESET_FILENAME)
        root_el = tree.getroot()
        dec = root_el.find('ExplorationFSSCameraPitchDecreaseButton/Primary')
        inc = root_el.find('ExplorationFSSCameraPitchIncreaseButton/Primary')
        self.assertIsNotNone(dec)
        self.assertIsNotNone(inc)
        assert dec is not None and inc is not None
        self.assertEqual(dec.attrib.get('Key'), 'Key_I')
        self.assertEqual(inc.attrib.get('Key'), 'Key_K')

        self.assertEqual(specs['BuggyPitchUpButton'].key, 'Key_I')
        self.assertIn('위로', specs['BuggyPitchUpButton'].label_kr)
        self.assertIn('Up', specs['BuggyPitchUpButton'].label_en)
        self.assertEqual(specs['BuggyPitchDownButton'].key, 'Key_K')
        self.assertIn('아래로', specs['BuggyPitchDownButton'].label_kr)
        self.assertIn('Down', specs['BuggyPitchDownButton'].label_en)

        ko_help = shortcut_help_text(lang='ko')
        self.assertIn('FSS 카메라 위 I, 아래 K', ko_help)
        self.assertIn('공중 피치 위로 I, 아래로 K', ko_help)
        en_help = shortcut_help_text(lang='en')
        self.assertIn('FSS camera up I, down K', en_help)
        self.assertIn('Air pitch up I, down K', en_help)

        root = Path(__file__).resolve().parents[1]
        self.assertIn('`J` (left), `L` (right), `I` (up), and `K` (down)', (root / 'tutorial.md').read_text(encoding='utf-8'))
        self.assertIn('`J`(왼쪽), `L`(오른쪽), `I`(위), `K`(아래)', (root / 'tutorial-kr.md').read_text(encoding='utf-8'))

    def test_galaxy_map_camera_bindings_applied_with_zero_nvda_conflicts(self) -> None:
        applied = apply_keyboard_preset(directory=self.bdir, install_root=self.install)
        self.assertTrue(applied['active'])
        parsed = read_bindings(directory=self.bdir, install_root=self.install)
        general = parsed['actions_by_context']['general']
        expected = {
            'CamTranslateForward': 'Key_W',
            'CamTranslateBackward': 'Key_S',
            'CamTranslateLeft': 'Key_A',
            'CamTranslateRight': 'Key_D',
            'CamTranslateUp': 'Key_R',
            'CamTranslateDown': 'Key_F',
            'CamZoomIn': 'Key_Z',
            'CamZoomOut': 'Key_X',
            'CamYawLeft': 'Key_Q',
            'CamYawRight': 'Key_E',
            'CamPitchUp': 'Key_T',
            'CamPitchDown': 'Key_G',
            'GalaxyMapHome': 'Key_Home',
        }
        seen_keys: set[str] = set()
        for act, key in expected.items():
            self.assertIn(act, general)
            self.assertEqual(general[act][0]['key'], key)
            self.assertNotIn('Insert', key)
            self.assertNotIn('Numpad', key)
            self.assertNotIn(key, seen_keys)
            seen_keys.add(key)


if __name__ == '__main__':
    unittest.main()
