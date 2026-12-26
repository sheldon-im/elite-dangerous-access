# EliteDangerousAccess — Agent & Contribution Guidelines

> **Language / 언어:** English (default) | [한국어 (AGENTS-kr.md)](AGENTS-kr.md)  
> **Related Docs:** [README](README.md) | [Developer Guide](developer-guide.md) | [Player Tutorial](tutorial.md) | [Roadmap](docs/ROADMAP.md) | [Known Issues](docs/KNOWN-ISSUES.md) | [Code QA](CODE-QA.md)

This document defines the shared engineering, safety, verification, and collaboration rules for human contributors and AI coding agents working in the public **`elite-dangerous-access`** repository.

---

## 1. Mission & Non-Negotiable Principles

EliteDangerousAccess provides NVDA screen-reader output (via Prism) and 3D spatial HRTF audio (via Synthizer) for **Elite Dangerous** (Windows x64 Live 4.x) so players can operate menus, fly, dock, trade, complete missions, fight, and recover from emergencies directly with standard keyboard controls.

Every contribution must uphold four non-negotiable rules:

1. **Ultra-Low Latency:** Keep menu navigation, `Status.json` discrete toggles, `/` dashboard actions, and flight alerts immediately responsive. Prefer O(1) Scaleform `FocusManager` lookups, 1-hop RAM hubs (`ShipStateHub`, `DataFlowHub`, `UIRootHub`), batched memory packets, and bounded read budgets over full-tree walks or polling bloat.
2. **Native UI Fidelity (No OCR / No Visual Classifiers):** Every spoken cue must come from verified game data—official `Journal.*.log`, `Status.json`, `Cargo.json`, `NavRoute.json`, and `ModulesInfo.json` files or verified read-only process memory (Scaleform AS3 / native 3D telemetry). Preserve native in-game wording and localized Frontier tokens; never build or invoke OCR engines, screen scrapers, or image classifiers, and never fabricate values for `unknown` states.
3. **Pure Read-Only Process Inspection:** The native C++ collector (`native/collector.cpp`) attaches strictly with `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ | SYNCHRONIZE`. Never inject DLLs, hook functions, patch game binaries, write to game memory, modify game installation files, or alter network traffic.
4. **Bilingual Parity (EN / KO):**
   - **Mod Chrome (`src/elite_access/i18n.py`):** Maintain matching English and Korean strings for launcher UI, `/` dashboard chrome, flight/combat coaching, audio descriptions, and status announcements while keeping native in-game labels untouched.
   - **All Documentation (`*.md` & `*-kr.md`):** Project docs are maintained as English (default) and Korean (`-kr.md`) pairs. External contributors may submit English-only docs or strings; the maintainer handles Korean synchronization after merge, and the CI hygiene check reports missing `*-kr.md` updates as a non-blocking warning.

---

## 2. Public Repository Scope & Safety Boundaries

- **Pure Runtime Repository:** This public repository contains the product runtime (`access.py`, `access_gui.py`, `EliteDangerousAccess.bat`, `src/elite_access/`), read-only native C++ helpers (`native/collector.cpp`, `runner/desktop.cpp`), verified build-SHA-256-bound offset tables (`native/singleton_recipes.py`, `native/sensor_recipes.py`, `native/datastore_bridge.py`, `native/ship_state/constants.py`, `native/ui_root/views.py`, `native/as3_catalog.py`), and offline synthetic test suites (`tests/`, `native/test_*.py`).
- **External Research & QA Tooling:** Offline PE64 reverse-engineering scanners and live automated QA harnesses are intentionally kept outside this public repository. Contributors never need game dumps or binaries to develop, test, or review changes.
- **Strictly Out of Scope:**
  - Real-money store / ARX transactions, commander deletion or account resets, autopilot/botting automation, automated actions targeting other players, external publishing/messaging, or bypassing authentication, DRM, or anti-tamper checks.
- **Never Commit Restricted or Generated Artifacts:**
  - Game binaries (`*.exe`, `*.dll`), game assets, raw memory dumps, extracted RE dumps (`runtime/re-atlas/`), screenshots, session logs (`runtime/sessions/`), personal save data, user-specific absolute paths (`C:\Users\<name>`), credentials/tokens, or build outputs (`build/`, `native/build/`, `.venv/`).
- **Safe Live-Testing Habits (When Testing Locally Against a Running Game):**
  - Launch Steam installations normally; never automate logins, 2FA, or account linking.
  - Never switch window focus (`Alt+Tab`) while the in-game key-binding capture modal is open, as `Alt` can be captured as a temporary binding.
  - Restarting the worker button inside `access-gui` does not reload edited `.py` modules—close only the launcher window (`Alt+F4`) and relaunch `EliteDangerousAccess.bat` while Elite Dangerous stays running.

---

## 3. Working Offline & Build-Offset Safety

- **Zero External Dumps Required:** All verified Scaleform layouts, native 3D struct offsets, build-bound tables, and synthetic fixtures live directly in tracked source files.
- **Fail-Closed Build Verification:** Memory-backed bridges are keyed strictly by exact `EliteDangerous64.exe` SHA-256 build IDs. Never extrapolate or guess offsets from one game build to an unverified build; unknown builds must fail closed so official Journal/Status output continues safely.
- **Keep Modules Focused (Advisory):** Aim to keep new production Python modules focused and maintainable (target under 600–800 lines where practical) and respect the single read-only hub boundaries (`UIRootHub`, `ShipStateHub`, `DataFlowHub`). Module-size checks in CI are non-blocking advisory warnings, not hard merge failures.

---

## 4. Required Verification Gates Before Submitting a PR

- **Stack:** Windows 10/11 x64, Python 3.11 (`uv`), Visual Studio 2022 C++ x64 Build Tools (`native/build.ps1`, `runner/build.ps1`).
- **Mandatory Offline Checks (matching `.github/workflows/offline-ci.yml`):**
  1. Syntax check:
     ```powershell
     uv run python -m compileall -q native src tests scripts access.py access_gui.py
     ```
  2. Run the full offline unit test suite and all 22 active-runtime native suites in **both** `ELITE_ACCESS_LANG=ko` and `ELITE_ACCESS_LANG=en`:
     ```powershell
     uv run python -m unittest discover -s tests -q
     uv run python -m unittest native/test_scaleform_ui_handler.py native/test_radar_bridge.py native/test_stage2_scaleform_ui.py native/test_docking_bridge.py native/test_collision_bridge.py native/test_native_root_hub.py native/test_ship_state_hub.py native/test_frontier_tokens.py native/test_as3_catalog.py native/test_current_menu_probe.py native/test_current_menu_reader.py native/test_focus_manager_domain.py native/test_focus_manager_static.py native/test_menu_discovery.py native/test_menu_watch_probe.py native/test_module_watch.py native/test_registered_ui_acquisition.py native/test_ui_button_ownership.py native/test_ui_scheduler_discovery.py native/test_ui_scheduler_registry.py native/test_galaxy_map_reader.py native/test_map_focus_zones.py -q
     ```
  3. Build and test the C++ helpers and batch protocol (run on every PR in CI, and locally whenever `native/collector.cpp` or `runner/desktop.cpp` changes):
     ```powershell
     ./native/build.ps1 -Test
     ./runner/build.ps1
     uv run python -m unittest native/test_collector_batch.py -q
     ```
  4. Include an offline regression test reproducing any bug fix in both `ko` and `en`.
- **Evidence Honesty:** Distinguish clearly between offline unit-test verification, live game log/memory checks, and direct player NVDA confirmation. Never claim unexecuted checks passed.

---

## 5. Git Workflow, Templates & Collaboration Rules

- **Intent-Scoped Commits:** Group each commit around one independently explainable, verifiable, and revertible intent, pairing implementation edits with their tests. Never bundle unrelated refactors or run blind `git add -A` / `git add .`.
- **Required Issue & PR Templates:** Every GitHub Issue and Pull Request (manual or CLI/automated) must follow the repository's unified 5-question English templates:
  - Issues: [.github/ISSUE_TEMPLATE/issue.yml](.github/ISSUE_TEMPLATE/issue.yml) (`[Area]` title prefix, `severity:*` and `area:*` labels, headings `## 1.`–`## 5.`, `## Evidence & Metadata`, `## Acceptance Criteria`).
  - Pull Requests: [.github/PULL_REQUEST_TEMPLATE.md](.github/PULL_REQUEST_TEMPLATE.md) (headings `## 1.`–`## 5.`, `## Scope Summary`, `## Verification Evidence`).
  - **Issue Link Policy (`Fixes #` vs `Refs #`):**
    - Use `Fixes #<issue>` (auto-close on merge) when one PR resolves the **entire** issue and is either deterministically verified offline (wording/i18n, placeholder cleanup, pure parser/regex, verified Scaleform dump/flag logic, config/build-table checks) or already live-verified before merge. If it closes an external contributor's issue, post a thank-you/credit comment before merging.
    - Use `Refs #<issue>` (keep open after merge) only for partial multi-PR slices, fixes requiring post-merge live confirmation (runtime timing, live memory, audio ergonomics, un-dumped live screens, or third-party hardware), or `qa-bug` issues tracked by `eda-qa-bot[bot]` for automated live TC retest.
  - Write sections 1–3 in plain player language (observable NVDA speech, audio cues, or keyboard outcomes; `Before -> After`), defer internal file/class symbols to sections 4–5 / Scope / Evidence, and write `N/A` instead of padding.
- **Reader-First Style:** Write documentation directly for players and contributors—clear, concise, screen-reader friendly (short paragraphs, numbered lists, plain text, no decorative ASCII diagrams), without meta-commentary or internal chatter.
- **Maintainer & Approval Boundaries:** Automated agents must never force-push, merge PRs, cut releases, modify branch protection, or perform external side effects without explicit maintainer direction. See [CODE-QA.md](CODE-QA.md) for blocker-first QA triage (focusing on real blockers/regressions, non-blocking Korean sync and module-size notes, and minimal re-review rounds) and retest-gated closure rules.
