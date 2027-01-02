# EliteDangerousAccess

> **Language / 언어:** English (default) | [한국어 (README-kr.md)](README-kr.md)

**EliteDangerousAccess** is a Windows accessibility mod for **Elite Dangerous** (Live) that lets you play the game directly with **NVDA** (speech and braille) and **3D spatial audio** using your keyboard.

It runs alongside the game strictly in read-only mode to make menus, ship instruments, navigation, and combat accessible. You stay in full manual control of your ship at all times, and starting or closing the mod never closes Elite Dangerous.

---

## What You Can Play Right Now

Everything below works in the Live ship game (**Elite Dangerous: Horizons** and **Odyssey** while in your ship):

1. **Full Menus, Cockpit Panels & Station Services:**
   - Navigate the Main Menu, Options (including key bindings), New Commander setup, Cockpit Panels (External, Internal, Comms, Role), and the Insurance / Redeploy screen.
   - Use Station Services directly: **Mission Board**, **Commodities Market**, **Outfitting** (slot compatibility, pricing, stored modules), **Shipyard**, **Contacts**, **Livery**, and **Codex**.
   - Use the **Galaxy Map** and **System Map**: search for star systems, plot routes, browse map filters, and read system info cards.
2. **Flying, Hyperspace & Supercruise:**
   - Line up with your destination using a 3D directional audio beacon and spoken clock/angle guidance.
   - Hear automatic Supercruise deceleration prompts (the 7-second rule), `SAFE DISENGAGE READY` alerts, route and fuel checks, and non-coercive celestial safety guidance (`CelestialSafetyGuard` with configurable post-jump behavior defaulting to cutting throttle to 0% on arrival, plus `Left Alt + X` 1-shot target/body bypass).
3. **Trading, Missions, Exploration, Laser Mining & Cargo Salvage:**
   - Fly data courier, commodity delivery, and cargo salvage missions from start to finish, earn credits, and buy and outfit new ships.
   - Find the bodies and signals of a system with the Full Spectrum Scanner (FSS), using spoken directions, beacon ticks, and tuning tones (game build 4.5.0.2).
   - Mine asteroids with mining lasers in planetary rings and asteroid belts (game build 4.5.0.2): hear surrounding bodies, rings, belts, and mining status (`Left Alt + U`, `Left Alt + K`), follow the 3D mining asteroid sonar (`Left Alt + N`) adapted to your equipped mining laser range and asteroid size, and get automatic prospector mineral, depletion, refinery, limpet, cargo, and pirate-threat callouts with harmless collector-limpet proximity chatter filtered out.
   - Track floating cargo canisters in 360° with 3D audio cues and distance callouts while scooping.
4. **Docking & Planetary Surface Ports:**
   - Hear 7.5 km docking-range alerts and use an **Advanced Docking Computer** smoothly, or follow manual landing-pad alignment cues (`Left Alt + L`) once docking is granted—both inside stations and on exterior pads (outposts and surface ports).
   - Descend to planetary surface ports through **Orbital Cruise** and **Glide** with scale-invariant spherical descent geometry, altitude, gravity, pitch/roll, and horizon audio cues (which lock onto the announced dive angle with a chime and stay quiet inside the safe Glide band).
5. **Manual Space Combat & Emergencies:**
   - Aim manually in space combat using a stereo audio crosshair, a steady firing-cone lock tone, and 3D cues for nearby ships and obstacles.
   - Hear shield, hull, heat, damaged-module, and interdiction alerts—including your active key bindings for countermeasures—plus accidental `Tab` boost protection near stations or obstacles.
6. **Quick Ship Dashboard, Accessible Elite Launcher & Bilingual Support:**
   - Press `/` anytime to browse ship status or trigger 26 ship and celestial-safety controls, or use quick `Left Alt` shortcuts in flight.
   - Manage **Frontier Launcher** directly inside the accessibility launcher's **Elite Launcher** tabs (open via Steam, choose your game version, check updates or validate files, adjust launcher settings, and browse launcher news).
   - Includes the `EliteAccessKeyboard` v2 keyboard-only preset designed to prevent NVDA key conflicts and accidental cargo ejection.
   - Automatically matches your Windows language (**English** or **Korean**), with an option to switch anytime in the launcher.
   - Adjust **Audio Beacon Volume** (`Alt+B`, `5%`–`100%`, default `100%`) in the launcher's Accessibility Settings to balance all 3D beacons and mod audio cues live.

---

## What Is Not Supported Yet

Some parts of **Elite Dangerous** are still in progress or planned for future updates (see [Known Issues](docs/KNOWN-ISSUES.md) and [Roadmap](docs/ROADMAP.md) for details):

1. **Odyssey On-Foot Gameplay:** Currently being built separately and not yet included in this release. If your account owns Odyssey, select **Elite Dangerous: Horizons** (Live) in the **Elite Launcher** tab of the accessibility launcher before pressing Play.
2. **In-Game Training / Pilot Assessment:** Elite Dangerous's built-in tutorial does not report normal flight or mission events reliably. Start directly in **Solo Play** in the starter systems (`Matet`, `Sharur`, `Dromi`) using the [Player Tutorial](tutorial.md).
3. **Surface Mapping (DSS), SRV Driving & Deep-Core / Subsurface Mining:** Planned on the roadmap and not yet playable (laser mining in planetary rings and asteroid belts is already playable).
4. **Exterior Manual Mail-Slot Entry & Rough Open-Terrain Landings:** Manual docking guidance (`Left Alt + L`) covers landing-pad alignment once docking is granted (including exterior pads and inside stations), not flying through a station's exterior mail slot (keep a Docking Computer for entering enclosed stations); planetary landings are currently tuned for surface starports rather than rough open terrain.
5. **In-Game GalNet News & Powerplay 2.0:** Planned for future updates (launcher GalNet news articles are already readable in the launcher's **GalNet & News** tab).
6. **Platform & Screen Reader:** Built for **Windows 10/11 (64-bit)** with **NVDA** on **Elite Dangerous Live**. Legacy 3.8, Linux/Proton, and other screen readers are not officially supported yet.

---

## Quick Start

No extra software or programming tools are required:

1. Download the latest `EliteDangerousAccess-v<version>-win64-portable.zip` from [GitHub Releases](https://github.com/sheldon-im/elite-dangerous-access/releases).
2. Extract the ZIP to any folder on Windows 10/11 (64-bit).
3. Start **NVDA** and double-click `EliteDangerousAccess.bat`. From the **Elite Launcher** tab, open Frontier Launcher via Steam, choose your game version (select **Elite Dangerous: Horizons** if your account owns Odyssey), and press Play—or let the mod attach automatically if Elite Dangerous is already running. Steam players should disable the **Steam Overlay** in Steam game properties first so `Shift+Tab` cannot trap keyboard focus.

When you are finished, press `Ctrl + Alt + F12` or close the launcher window (`Alt + F4`). Elite Dangerous stays open and untouched.

### Updating

Portable builds can check for and install updates directly from the `Latest` release on [GitHub Releases](https://github.com/sheldon-im/elite-dangerous-access/releases):

1. **Automatic & Manual Checks:** The launcher checks for updates automatically on startup (controlled by **Auto-check for updates on startup** in settings, enabled by default). You can also run a manual check anytime using the **Check for Updates** button in the **Mod** tab.
2. **Versions & Same-Tag Hotfixes:** Checks detect both newer versions and newer same-tag hotfixes by comparing content and ZIP SHA-256 hashes along with the build timestamp, without downgrading.
3. **Verified In-Place Replacement:** Downloads are verified with Windows TLS (OS root CA, OCSP/CRL revocation check, and a strict GitHub host allowlist) and SHA-256 checks before files are replaced in place. Your `runtime/` folder (settings and logs) is preserved, and replacement failures roll back automatically.
4. **Confirmation & No Game Interruption:** The updater prompts for confirmation before installing and never steals focus while you are playing or when the launcher is in the background. It restarts only the launcher while leaving Elite Dangerous running.
5. **Read-Only Folders:** If installed in a read-only folder such as `Program Files`, the updater requests Windows administrator approval (UAC) to swap the files, then relaunches the launcher with standard user permissions.
6. **Source Checkouts & CLI Check:** Source/Git checkouts are check-only; update them with `git pull` instead. For a read-only CLI check, run `python access.py --check-update` (exit code `0` up to date, `10` update available, `1` error).

---

## Essential Shortcuts

- **`/`:** Open or close the ship dashboard (`F` Fuel, `S` Shields, `H` Hull/Heat, `P` Power Pips, `G` Ship Systems, `T` Target, `N` Nav/FSD, `L` Location/Docking, `C` Cargo, `M` Missions, `W` Warnings, `R` Comms, `A` Coordinates, `U` Universe & Mining, `I`/`K` Help).
- **`Left Alt` Flight Quick-Reads:** `S` speed and proximity, `D` destination distance and Supercruise ETA, or your next jump, `H` shields/hull/heat, `V` flight summary, `C` 3D compass/scoop beacon, `G` destination direction and angle, `R` route, next jump, fuel and FSD readiness, `M` ship messages and damaged modules, `O` objectives, `P` planetary attitude and altitude, `A` horizon audio beacon, `L` docking pad alignment, `T` target and weapons/hardpoints, `B` nearby stars/bodies and 3D radar contacts, `F` nearest star/planet and fuel-scoop status, `X` 1-shot celestial detour bypass for the current target/body, `E` hostile contact bearing and distance, `U` surrounding universe and mining briefing, `N` 3D mining asteroid sonar, `K` live mining status.
- **Global Controls:** `Ctrl + Alt + F9` help, `Ctrl + Alt + F10` repeat last announcement, `Ctrl + Alt + F11` switch speech verbosity, `Ctrl + Alt + F12` stop mod (keeps the game running).

For the full keyboard layout, starter-system walkthrough, and mission tips, read the [Player Tutorial](tutorial.md).

---

## Giving Back to the Community (Opt-In EDDN)

The launcher includes an optional **EDDN (Elite Dangerous Data Network)** checkbox (`Share anonymized market and system data with EDDN`, shortcut `Alt + E`), **strictly off by default** so nothing is sent unless you choose to turn it on.

When enabled in Live play, simply flying, scanning, and docking shares anonymized system, station, commodity market, outfitting, and shipyard updates—never your Commander name or personal logs—to help keep community tools like **Inara**, **Spansh**, and **EDSM** up to date for everyone without running a separate uploader app.

---

## Guides & Links

### For Players
1. **Player Tutorial:** [tutorial.md (EN)](tutorial.md) | [tutorial-kr.md (KR)](tutorial-kr.md) — Step-by-step live Solo Play guide, full keyboard layout, first flights, missions, and emergency tips.
2. **Roadmap & Planned Features:** [docs/ROADMAP.md (EN)](docs/ROADMAP.md) | [docs/ROADMAP-kr.md (KR)](docs/ROADMAP-kr.md) — What is playable today, what is coming next, and planned activities.
3. **Known Issues & Limitations:** [docs/KNOWN-ISSUES.md (EN)](docs/KNOWN-ISSUES.md) | [docs/KNOWN-ISSUES-kr.md (KR)](docs/KNOWN-ISSUES-kr.md) — Current limitations, patch-day behavior, and practical tips.
4. **Changelog:** [CHANGELOG.md (EN)](CHANGELOG.md) | [CHANGELOG-kr.md (KR)](CHANGELOG-kr.md) — Version history and highlights.

### For Developers & Contributors
Want to build from source, inspect the architecture, run offline tests, or submit a pull request? See the developer documentation:

1. **Developer Guide:** [developer-guide.md (EN)](developer-guide.md) | [developer-guide-kr.md (KR)](developer-guide-kr.md)
2. **Contribution Guidelines:** [AGENTS.md (EN)](AGENTS.md) | [AGENTS-kr.md (KR)](AGENTS-kr.md)
3. **Code Quality Standards:** [CODE-QA.md (EN)](CODE-QA.md) | [CODE-QA-kr.md (KR)](CODE-QA-kr.md)

---

## License

- **Source Code & Native Helpers:** Licensed under **GNU GPL v3.0 or later (`GPL-3.0-or-later`)** — see [LICENSE](LICENSE). Complete corresponding source code for the compiled C++ helpers (`elite-native-collector.exe`, `desktop-helper.exe`) is hosted at https://github.com/sheldon-im/elite-dangerous-access (GPLv3 §6(d)). External contributions are welcome without a CLA.
- **Third-Party Components & Portable Runtime:** Bundled Python packages (`prismatoid` MPL-2.0, `wxPython` LGPL-2.0-or-later with WxWindows-exception-3.1 plus `libcairo`/`WebView2Loader`, `synthizer` Unlicense, `numpy`/`OpenBLAS`/`LAPACK`, `cffi`, `pycparser`) and the standalone CPython 3.11 runtime (`PSF-2.0`, OpenSSL, libffi, SQLite) are documented in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) ([한국어](THIRD-PARTY-NOTICES-kr.md)).
- **Bundled Soundscape Audio:** The `.wav` files in `src/elite_access/assets/soundscape/` carry separate non-commercial attribution terms — see [ATTRIBUTION.md](src/elite_access/assets/soundscape/ATTRIBUTION.md). Players may replace these `.wav` files with their own sounds anytime.

---

This project was developed with assistance from Google Gemini models.
