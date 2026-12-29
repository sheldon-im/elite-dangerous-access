# EliteDangerousAccess — Developer Guide

> **Language / 언어:** English (default) | [한국어 (developer-guide-kr.md)](developer-guide-kr.md)  
> **Related Docs:** [README](README.md) | [Agent & Contribution Guidelines](AGENTS.md) | [Player Tutorial](tutorial.md) | [Roadmap](docs/ROADMAP.md) | [Known Issues](docs/KNOWN-ISSUES.md)

This guide explains how the public `elite-dangerous-access` runtime repository is structured, how to build and run offline tests on Windows x64, and how to extend UI, telemetry, flight, and combat features without requiring any external reverse-engineering dumps.

---

## 1. Repository Layout

Everything needed to build, test, and extend the mod lives directly in tracked source files:

- `src/elite_access/` — Product runtime (`runtime/`), UI polling/provider (`ui/`), official Journal/Status/Cargo/NavRoute/ModulesInfo readers, opt-in anonymized EDDN contributor (`eddn_contributor.py`, `eddn_schemas.py`), `/` modal dashboard (`dashboard.py`, `dashboard_input.py`), flight/planetary/attitude/docking/ship-computer monitors, pure-audio combat modules (`combat_audio.py`, `combat_sfx.py`, `combat_arbiter.py`, `combat_tactical_monitor.py`, `combat_survival_monitor.py`), Enhanced 3D HRTF beacons (`enhanced_beacon/`, `spatial_beacon.py`, `horizon_beacon.py`), Prism/NVDA speech service, `wxPython` window-only launcher GUI & integrated Frontier Launcher tabs (`launcher_window.py`, `launcher_tabs.py`, `launcher_tab_views.py`, `launcher_uia_proxy.py`), `EliteAccessKeyboard` v2 preset generator, and EN/KO i18n (`i18n.py`).
- `native/` — Layered read-only runtime package with 4 tracked layers: `native/collector/` (`collector.cpp`, `packet_session.py`, `module_watch.py`), `native/core/` (declarative checksum-verified build profiles `build_profiles.py` & `profiles/*.json`, `singleton_recipes.py`, `memory.py`, `profile_resolvers.py`, `pools.py`, `datastore.py`, `status.py`, `localisation.py`, `frontier_tokens.py`), `native/hubs/` (per-feature registry `build_support.py`, `scaleform/` including `constants.py`, `as3_catalog.py`, `scheduler_*`, `watch_reads.py`, `ui_root/` for `UIRootHub`, `ship_state/` + `bridges/` for `ShipStateHub`, `data_flow/` for `DataFlowHub`, `universe/` + `fss_reader.py` for `UniverseHub`), and `native/tests/` (synthetic offline unit tests and `test_architecture_invariants.py`).
- `runner/` — Read-only C++ desktop helper (`desktop.cpp`) for window/launcher UIA inspection and safe input observation.
- `scripts/` — Reproducible portable release builder (`build_portable.ps1`), offline PR hygiene gate (`check_pr_hygiene.py`), and read-only contributor live diagnostic snapshot tool (`diagnose_live.py`).
- `tests/` — Offline unit tests covering monitors, speech, dashboard, i18n, hotkeys, portable packaging, diagnostics, and runtime behavior.
- `docs/` — Bilingual project roadmap ([docs/ROADMAP.md](docs/ROADMAP.md)) and known issues ([docs/KNOWN-ISSUES.md](docs/KNOWN-ISSUES.md)).

Compiled artifacts (`build/`, `native/build/`), virtual environments (`.venv/`), and generated session data (`runtime/`) are excluded via `.gitignore`.

### Public vs. Private Scope
This public repository contains everything needed to build the runtime, run read-only diagnostics against your own running game, write synthetic offline tests, and submit pull requests—no external game dumps are required. Raw `.ovx`/`.abc` game asset extractors, whole-game reverse-engineering indexes, and automated input-driving live QA harnesses are intentionally kept outside this public repository to keep the project cleanly bounded and free of extracted game assets.

---

## 2. Prerequisites & Local Setup

### Requirements
1. **OS:** Windows 10/11 x64.
2. **Python:** 3.11 (`pyproject.toml` pins `>=3.11,<3.12`), managed with `uv`.
3. **C++ Compiler:** Visual Studio 2022 Build Tools with the **Desktop development with C++** (x64 MSVC) workload.
4. **Screen Reader (for live play):** NVDA (Prism bridges to NVDA automatically; offline unit tests run without NVDA).

### Initial Setup Commands
Run from the repository root in PowerShell:

```powershell
# 1. Create/sync the Python 3.11 virtual environment
uv sync --python 3.11

# 2. Build the read-only C++ memory collector and run its self-tests
./native/build.ps1 -Test

# 3. Build the desktop helper
./runner/build.ps1

# 4. Run syntax check and bilingual offline tests (see Section 6)
uv run python -m compileall -q native src tests scripts access.py access_gui.py
```

---

## 3. System Architecture

The runtime combines strictly read-only process telemetry with official game files, low-latency NVDA speech, and 3D spatial audio:

1. **Native Read-Only Memory Collector (`native/collector/collector.cpp`):**
   - Opens `EliteDangerous64.exe` with `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ | SYNCHRONIZE` only (`OwnedProcessHandle.attach_readonly` in `src/elite_access/process_control.py`).
   - Uses batched read packets (`begin_fast`), pointer-anchor verification (`PacketAnchorChanged` fail-closed retry), declarative checksum-verified `BuildProfile` JSON files (`native/core/build_profiles.py` loading `native/core/profiles/*.json`, currently `b1e9c86c...` Odyssey 4.5.0.2 with explicit legacy `ed5a8f8c...` 4.4.2.1 fallback tables), and per-feature capability gating via `native/hubs/build_support.py` (`menus`, `radar`, `contacts`, `docking`, `collision`, `ship_readouts`, `live_data`) so offsets never apply to an unverified patch.
2. **Scaleform AS3 UI, Token Localization & `UIRootHub` (`native/hubs/scaleform/`, `native/hubs/ui_root/`, `native/core/localisation.py`, `native/core/frontier_tokens.py`, `src/elite_access/ui/`):**
   - Resolves the active Scaleform root from `GuiFocus` and modal priority (`DialogBoxApp` > `MainMenuApp` > station sub-apps / options / redeploy > `StationMenu2App` / cockpit panels > docked services).
   - Uses an O(1) `FocusManager.instance._currentFocus` fast path before falling back to a pruned display-tree walk.
   - Resolves Frontier localization tokens recursively across multiple OVL string tables while failing closed on unverified pointers and preserving native in-game wording.
3. **Unified Native Telemetry Hubs & 3D Bridges (`native/hubs/ship_state/`, `native/hubs/data_flow/`, `native/hubs/universe/`):**
   - `ShipStateHub` & `DataFlowHub`: Always-on 1-hop Cobra `.data` pool readers for ship physics, fuel, heat, shields, hull, cargo, defence, FSD, missions, route, and station data.
   - `ship_state/bridges/radar.py` & `sensor.py`: Reads `RadarRenderSystem` ship-local 3D blips and `SensorSystem` true-meter normal-space contacts and transforms.
   - `ship_state/bridges/collision.py`: Reads `CollisionWarning` forward-sweep obstruction/proximity states, hit distance/normals, and ship world 4x4 transform.
   - `ship_state/bridges/docking.py`: Reads `DockingHudCtrl` -> `ShipDockingComponent` for manual landing pad alignment (`pad_x/y/z`, yaw error, docking phase).
   - `universe/fss_reader.py` (via `UniverseHub.read_fss()`): Reads `FSSCtrl`, the scanner camera, every unfound signal of the system, and the `FssHUDApp` texts for the Full Spectrum Scanner.
   - `core/datastore.py` & `core/status.py`: Reads native C++ `DataStore` and `StatusManager` pools.
4. **Official File Telemetry (`src/elite_access/state_catalog.py`, `official_data.py`, `ship_feedback.py`, `accessibility.py`):**
   - Tails `Journal.*.log` and watches `Status.json`, `Cargo.json`, `NavRoute.json`, and `ModulesInfo.json` with UTC clock-skew calibration (`OfficialClockSync`) and progressive 0-byte retries.
   - Discrete `Status.json` `Flags` / `Flags2` toggles speak immediately with minimal latency.
5. **Runtime Coordinator, Monitors, Spatial Audio & UI (`src/elite_access/`):**
   - `src/elite_access/runtime/`: Modular `ProductWorker` orchestrating polling, hotkeys (`DashboardKeyGate` with OS flight-axis key-repeat suppression), speech delivery, and non-destructive attach/detach.
   - Flight & Tactical Monitors: `flight_monitor.py`, `planetary_monitor.py`, `planetary_geometry.py`, `attitude_monitor.py`, `docking_monitor.py`, `ship_computer_monitor.py`, `celestial_safety/` (4-tier non-coercive safety arbiter), `post_jump_avoidance.py`, `obstacle_avoidance.py`, `combat_arbiter.py`, `combat_tactical_monitor.py`, `combat_survival_monitor.py`.
   - Exploration: `fss_guide.py` (what to say and where the beacon points), `fss_types.py` (signal type from the tuning bar), `fss_tone.py`, `runtime/fss_sync.py` (on and off with the screen, one announcement per find), and `exploration_speech.py` (journal scans, independent of the game build).
   - Audio & Speech: `speech_service.py` (`prismatoid` -> NVDA) and shared `synthizer` HRTF context (`_beacon_math.py`, `native/core/compass_geometry.py`, `enhanced_beacon/`, `spatial_beacon.py`, `horizon_beacon.py`, `combat_audio.py`, `combat_sfx.py`).
   - User Controls & Community Sharing: `dashboard.py` (`/` modal dashboard + 26 ship and safety controls: 22 binding-backed + 4 celestial-safety settings), `keyboard_preset.py` (`EliteAccessKeyboard` v2), `launcher_window.py`, `launcher_safety_controls.py` & `launcher_tabs.py` (`wxPython` GUI with integrated Elite Launcher tabs), `eddn_contributor.py` / `eddn_schemas.py` (strictly opt-in Live 4.x EDDN uploader), `i18n.py` (EN/KO).

---

## 4. Extending Features Offline

### A. Adding or Fixing a Scaleform UI Reader
1. Locate the target screen or HUD helper in `native/hubs/scaleform/` (`labels.py`, `screens/`, `hud/`, `focus*.py`, `root_select.py`).
2. Keep native in-game labels intact; use `_pick(ko, en)` / `_t(ko, en, ...)` only for mod-authored chrome (units, ordinals, icon-only fallbacks).
3. Add an offline synthetic test in `native/tests/test_scaleform_ui_handler.py` or `native/tests/test_stage2_scaleform_ui.py` and verify in both `ELITE_ACCESS_LANG=ko` and `en`.

### B. Adding a Journal or `Status.json` Feature
1. Inspect `src/elite_access/state_catalog.py` and `src/elite_access/ship_feedback.py`.
2. Prefer official `*_Localised` fields over custom translations.
3. Add regression tests in `tests/test_ship_feedback.py`, `tests/test_accessibility.py`, or `tests/test_re_flags2_and_rare_events.py`.

### C. Adding a Dashboard Item or `Left Alt` Flight Hotkey
1. Register the key in `FLIGHT_HOTKEY_MAP` (`src/elite_access/dashboard_input.py`)—always Left Alt only so Right Alt (Korean IME toggle) is never intercepted.
2. Wire the handler in `HotkeysMixin._handle_hud_hotkey` (`src/elite_access/runtime/hotkeys.py`).
3. Update `dashboard_help_text()` (`src/elite_access/dashboard.py`, KO and EN) and sync `README.md`/`README-kr.md` and `tutorial.md`/`tutorial-kr.md`.

### D. Modifying Native 3D Bridges or Telemetry Hubs
1. Verified struct layouts and coordinate axes are documented in each bridge module's docstring.
2. Keep every reader strictly read-only and fail-closed (validate build SHA-256, pointer alignment, bounds, and finite floats).
3. Add synthetic buffer tests in `native/tests/test_radar_bridge.py`, `native/tests/test_docking_bridge.py`, `native/tests/test_collision_bridge.py`, `native/tests/test_native_root_hub.py`, `native/tests/test_ship_state_hub.py`, or `native/tests/test_universe_hub.py`.

### E. Adding a Non-Focusable `Left Alt + Arrow` Review Surface
Non-focusable screen regions share a single 2-axis convention routed by `ReviewCursorRouter` (`src/elite_access/review_cursor.py`): `Left Alt + Up/Down` steps vertically through lines or rows, and `Left Alt + Left/Right` steps horizontally through columns or objects. Unused axes stay inactive so those arrows continue passing through to Elite Dangerous.

`build_default_review_router()` layers surfaces in 3 priority tiers while leaving PR #65's `LineReader` (`src/elite_access/line_reader.py`) untouched for compatibility:

1. **Primary surfaces (highest priority):** `details_popup`, Galaxy Map (`map_panel_text`, `galaxy_map_3d`), and any specialized adapter registered with `router.register(...)` (such as 1D/2D `GridReviewSurface` tables for Outfitting or Market specs).
2. **Structured `reader_lines` fallback (`fallback=True`):** Serves screen-provided `snap.reader_lines` (Mission Board, Commodities Market, Fire Groups, and `generic_ui` companion panes).
3. **Universal `generic_text` fallback (`fallback=True`):** Automatically provides 1D `Left Alt + Up/Down` reading on any active snapshot with a `description`, `companion_texts`, or multi-line `texts`, while staying inactive on plain single-line buttons and text inputs.

1. Use `TextLineReviewSurface` (wrapping PR #65's `LineReader` untouched) for 1D text such as pop-ups or side-panel descriptions.
2. Use `GridTable` + `GridReviewSurface` for 1D spec lists or 2D comparison tables (such as Outfitting or Market specs). Single-column tables leave `Left Alt + Left/Right` free automatically, edges repeat the current cell concisely, and `preserve_position=True` (default) keeps the matching row header and column across item changes.
3. Implement the `ReviewSurface` protocol (`name`, `sync(context) -> ReviewAxes`, `move(axis, step) -> str | None`, `reset()`) for custom views (with optional per-axis `vertical_repeat` / `horizontal_repeat`), register it on `ReviewCursorRouter`, and read active snapshots through `UIProvider.current_review_snapshot()` instead of modifying `DashboardKeyGate` or `HotkeysMixin`.

---

## 5. Updating for a New Game Patch

When Frontier releases a new `EliteDangerous64.exe` patch, its SHA-256 changes and memory-dependent bridges fail closed by design until re-verified for that exact build.

1. Official Journal, `Status.json`, `Cargo.json`, `NavRoute.json`, and `ModulesInfo.json` announcements continue working without memory offsets.
2. Run `uv run python scripts/diagnose_live.py --no-live --exe "<path-to-EliteDangerous64.exe>"` (or run it without `--no-live` while the game is open) to check the new executable SHA-256 and see which `native/hubs/build_support.py` features are enabled or disabled.
3. Add or update the checksum-verified `native/core/profiles/<build_id>.json` profile (`native/core/build_profiles.py` validates the schema and `content_sha256` on load), along with any remaining build-keyed bridge tables not yet consolidated into `BuildProfile`.
4. Run the full bilingual offline test suite, `scripts/check_pr_hygiene.py`, and read-only live smoke checks via `scripts/diagnose_live.py` before tagging a new portable release.

---

## 6. Testing, Running Locally & Hot-Reloading

### Offline Verification Commands (Matching CI)
```powershell
# Syntax check
uv run python -m compileall -q native src tests scripts access.py access_gui.py

# Build and test native C++ helpers and batch protocol
./native/build.ps1 -Test
./runner/build.ps1
uv run python -m unittest native/tests/test_collector_batch.py -q

# Full offline tests (Korean)
$env:ELITE_ACCESS_LANG='ko'
uv run python -m unittest discover -s tests -q
uv run python -m unittest native/tests/test_scaleform_ui_handler.py native/tests/test_stage2_scaleform_ui.py native/tests/test_scaleform_core_invariants.py native/tests/test_scaleform_companion_input.py native/tests/test_scaleform_shipyard_model_first.py native/tests/test_galaxy_map_reader.py native/tests/test_map_focus_zones.py native/tests/test_radar_bridge.py native/tests/test_docking_bridge.py native/tests/test_collision_bridge.py native/tests/test_native_root_hub.py native/tests/test_ship_state_hub.py native/tests/test_universe_hub.py native/tests/test_frontier_tokens.py native/tests/test_as3_catalog.py native/tests/test_module_watch.py native/tests/test_ui_scheduler_discovery.py native/tests/test_ui_scheduler_registry.py native/tests/test_packet_session.py native/tests/test_scaleform_constants.py native/tests/test_architecture_invariants.py -q

# Full offline tests (English)
$env:ELITE_ACCESS_LANG='en'
uv run python -m unittest discover -s tests -q
uv run python -m unittest native/tests/test_scaleform_ui_handler.py native/tests/test_stage2_scaleform_ui.py native/tests/test_scaleform_core_invariants.py native/tests/test_scaleform_companion_input.py native/tests/test_scaleform_shipyard_model_first.py native/tests/test_galaxy_map_reader.py native/tests/test_map_focus_zones.py native/tests/test_radar_bridge.py native/tests/test_docking_bridge.py native/tests/test_collision_bridge.py native/tests/test_native_root_hub.py native/tests/test_ship_state_hub.py native/tests/test_universe_hub.py native/tests/test_frontier_tokens.py native/tests/test_as3_catalog.py native/tests/test_module_watch.py native/tests/test_ui_scheduler_discovery.py native/tests/test_ui_scheduler_registry.py native/tests/test_packet_session.py native/tests/test_scaleform_constants.py native/tests/test_architecture_invariants.py -q

# PR hygiene check (800-line ceiling, bilingual doc sync, safety scan)
uv run python scripts/check_pr_hygiene.py --base origin/main --head HEAD
```

### Live Testing Against a Running Game
- Launch the GUI launcher via `EliteDangerousAccess.bat` or `uv run python access_gui.py`.
- CLI alternative (`start`, `stop`, `restart`, `status`, `preset {status|apply|restore}`, `gui`):
  ```powershell
  uv run python access.py start
  uv run python access.py status
  uv run python access.py restart
  uv run python access.py stop
  uv run python access.py preset status
  ```
- Because `attach_readonly` never owns or terminates the game process, you can edit Python files while Elite Dangerous stays open.
- **Important:** Restarting the worker inside the GUI window does **not** reload modified `.py` files. Close only the launcher window (`Alt+F4`) and run `EliteDangerousAccess.bat` again to pick up code changes while the game remains running.
- Inspect live diagnostics and speech/focus timelines in `runtime/sessions/<session_id>/.../observations.jsonl`.
- When a focused control has no readable text, the mod speaks its role (for example "Button") and logs a `ui_focus_unlabelled` event with its `class_path` (root to control). Search the log for that event to find silent-control gaps.
- Override bundled combat SFX WAVs locally by pointing `ELITE_ACCESS_COMBAT_SFX_DIR` at a custom folder.

### Read-Only Live Contributor Diagnostics (`scripts/diagnose_live.py`)
`scripts/diagnose_live.py` reuses the already-public read-only collector, `BuildProfile`, `build_support`, and runtime hubs to capture a one-shot diagnostic report (and summarize recent `observations.jsonl` errors) with personal Windows user paths automatically redacted:

```powershell
# Offline build-support & log summary (no game required)
uv run python scripts/diagnose_live.py --no-live --exe "<path-to-EliteDangerous64.exe>"

# Live 1-shot snapshot against a running game (plain text or JSON)
uv run python scripts/diagnose_live.py
uv run python scripts/diagnose_live.py --only build,focus,ship --json
```

Recommended contributor workflow:
1. Run `scripts/diagnose_live.py` (with `--json` if pasting sanitized output into an issue) to confirm the active `build_id`, feature-support flags, and live hub/focus output.
2. Add a synthetic offline regression test reproducing the issue without committing game files or raw dumps.
3. Verify syntax, bilingual `ko`/`en` tests, and `scripts/check_pr_hygiene.py`.
4. Open a pull request using the repository's 5-question PR template.

### Building the Self-Contained Portable ZIP Locally
To reproduce the GitHub Actions Windows x64 portable ZIP and run its isolated smoke test locally:

```powershell
./scripts/build_portable.ps1
```
