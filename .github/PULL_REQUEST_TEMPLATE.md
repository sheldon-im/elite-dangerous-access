<!-- Write sections 1-3 in plain player language first (what is heard in NVDA/audio or playable). Avoid internal jargon until sections 4-5 / Scope Summary. -->
- Related issue: <!-- Plain text WITHOUT backticks or code blocks so GitHub parses auto-close keywords, e.g. Fixes #<issue> (complete deterministic/pre-verified fix), Refs #<issue> (partial slice, live-retest-dependent fix, or qa-bug), or N/A -->

## 1. What player difficulty does this PR solve?
<!-- State the concrete in-game situation and what went wrong by ear or control. For internal-only PRs, name which player workflow or failure risk is protected. -->
- Situation:
- Problem observed:

## 2. What concrete benefit does the player get once merged?
<!-- Give an observable Before -> After comparison in player language. Avoid vague claims like "improves UX". -->
- Before:
- After:

## 3. What can the player do now once this PR is merged?
<!-- Name the specific unlocked or stabilized player task. Write "No new player action — hardens existing <workflow>" if purely internal/fix. -->
- 

## 4. What benefit does this PR give developers and reviewers?
<!-- Concrete engineering gain (e.g. split large file, removed duplicated checks, deterministic offline fixture, clearer failure diagnostics), or "N/A — player-facing only". -->
- 

## 5. How does this PR improve maintainability and robustness?
<!-- Explain the exact mechanism (fail-closed guard, race/leak removed, bounded packet/CPU budget, isolated module boundary) and note side effects or unchanged adjacent scope. Never write just "Yes". -->
- Mechanism:
- Side effects & unchanged scope:

## Scope Summary
<!-- Keep to 2-5 concise bullets mapping touched files to intent for fast review. -->
- 

## Verification Evidence
<!-- Distinguish offline automated verification from live gameplay and user-heard NVDA verification honestly. -->
- [ ] Syntax check passed: `uv run python -m compileall -q native src tests`
- [ ] Relevant tests passed with `ELITE_ACCESS_LANG=ko`
- [ ] Relevant tests passed with `ELITE_ACCESS_LANG=en`
- [ ] Native C++ helpers rebuilt if `native/collector.cpp` or `runner/desktop.cpp` changed
- [ ] Companion bilingual documentation updated if player-facing behavior or hotkeys changed
- [ ] Live gameplay & NVDA check: <!-- State "Verified live on build <sha>" OR "Not run yet (offline verified only)" -->
