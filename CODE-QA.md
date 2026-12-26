# EliteDangerousAccess — Code QA Baseline

> **Language / 언어:** English (default) | [한국어 (CODE-QA-kr.md)](CODE-QA-kr.md)  
> **Related Docs:** [README](README.md) | [AGENTS.md](AGENTS.md) | [Developer Guide](developer-guide.md) | [Known Issues](docs/KNOWN-ISSUES.md)

Scope: Product runtime (`src/elite_access/`), Scaleform & native bridges (`native/`), desktop helper (`runner/`), portable packaging (`scripts/build_portable.ps1`), and offline test suites (`tests/`, `native/test_*.py`). Live automated QA harnesses and bot runners live outside this repository.

---

## 1. Core Quality Contracts

Every change must preserve five non-negotiable contracts:

1. **Non-Visual Operability & Agency:** A player using only NVDA speech and 3D spatial audio can perceive current screen focus, ship state, and alerts and act directly with keyboard controls.
2. **Ultra-Low Latency:** Warm menu navigation, `Status.json` discrete toggles, `/` dashboard controls, and flight/combat warnings stay responsive without silent stalls, speech drops, or polling bloat.
3. **Native UI Fidelity:** Every announcement comes from official game files or verified read-only process memory. Never fabricate missing states, never use OCR or visual classifiers, and never overwrite game-authored wording.
4. **Pure Read-Only Process Inspection:** `native/collector.cpp` attaches with `PROCESS_QUERY_INFORMATION | PROCESS_VM_READ | SYNCHRONIZE` only. Never inject, hook, patch, or write game memory.
5. **Bilingual Parity (KO / EN):** Mod-authored chrome, coaching cues, and all repository documentation stay synchronized across English and Korean without leaking untranslated chrome strings. External contributors may submit English-only docs or strings; the maintainer handles Korean synchronization after merge while CI continues running `ELITE_ACCESS_LANG=ko` tests.

---

## 2. Verification Layers

Distinguish clearly between three verification layers and never claim one substitutes for another:

1. **Offline Automated Verification (CI & Local):** `compileall` (including `scripts`), C++ helper builds (`./native/build.ps1 -Test`, `./runner/build.ps1`) and `native/test_collector_batch.py`, `tests/`, and all 22 active-runtime `native/test_*.py` suites passing under both `ELITE_ACCESS_LANG=ko` and `ELITE_ACCESS_LANG=en`.
2. **Live Product-Mode Verification:** Observing unmodified product mode (`access.py` / `access-gui`) against a running game instance across speech logs, `Status.json`/Journal/Scaleform telemetry, and latency bounds.
3. **Direct NVDA Player Acceptance:** Direct player verification of real-world usability, speech clarity, and 3D audio ergonomics.

---

## 3. PR Pass Gates & Retest-Gated Closure

1. `compileall` succeeds across `native`, `src`, `tests`, `scripts`, `access.py`, and `access_gui.py`.
2. Offline test suites (all `tests/` and the 22 active-runtime `native/test_*.py` suites) pass under both `ELITE_ACCESS_LANG=ko` and `ELITE_ACCESS_LANG=en` locally and in `.github/workflows/offline-ci.yml`.
3. Every bug fix includes an offline regression unit test reproducing the reported failure.
4. PR bodies follow `.github/PULL_REQUEST_TEMPLATE.md` and link issues using the 2-tier rule:
   - Use **`Fixes #<issue>`** when one PR resolves the entire issue and is either deterministically verified offline (wording/i18n, placeholder cleanup, pure parser/regex, verified Scaleform dump/flag logic, config/build-table checks) or already live-verified before merge.
   - Use **`Refs #<issue>`** only for partial multi-PR slices, fixes requiring post-merge live confirmation (runtime timing, live memory, audio ergonomics, un-dumped live screens, or third-party hardware), or `qa-bug` issues tracked by `eda-qa-bot[bot]`.
5. Native C++ helpers (`./native/build.ps1 -Test`, `./runner/build.ps1`) and `native/test_collector_batch.py` pass on every PR in CI (and locally when C++ sources change). Missing Korean doc companions (`*-kr.md`) and 800-line module-size notes are reported as non-blocking advisory warnings (the maintainer handles Korean sync after merge).
6. Automated QA checks (`eda-code-qa-bot[bot]` / `eda-qa-bot[bot]`) assist with static review and live retest tracking; final merge and release decisions always belong to the maintainer.

---

## 4. Blocker-First Code QA Triage

Automated and model-assisted PR reviews prioritize safe, fast progress on `main`:

1. **`BLOCK` (must fix before merge):** Read-only violations (memory write / DLL injection), OCR or vision classifiers, workflow/CI tampering, secret/PII or local path leaks, or guaranteed crashes, deadlocks, data corruption, or broken core flows.
2. **`MUST` (must fix before merge):** Verified functional bugs, CI/test failures, or clear user-facing regressions introduced by the PR.
3. **`FOLLOW-UP` (non-blocking):** Missing Korean docs (`*-kr.md`) or Korean UI strings (maintainer handles Korean sync after merge), 800-line module-size/file-splitting preferences, code style/naming nits, minor refactoring ideas, speculative edge cases, or defensive checks on untouched sibling paths.
4. **Low-round re-reviews:** On Round 2+ pushes, reviewers verify only (a) whether prior `BLOCK`/`MUST` items are resolved and (b) whether the new diff introduced a new clear `BLOCK` or crash/regression, without introducing new `MUST` items on unchanged code.
