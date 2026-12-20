# EliteDangerousAccess — Live-Game Player Tutorial

> **Language / 언어:** English (default) | [한국어 (tutorial-kr.md)](tutorial-kr.md)  
> **Related Docs:** [README](README.md) | [Roadmap](docs/ROADMAP.md) | [Known Issues](docs/KNOWN-ISSUES.md)

This guide walks you through learning **Elite Dangerous** with **NVDA** and **3D spatial audio** by flying directly in the live game (**Solo Play**, Pilots' Federation starter district) rather than relying on the in-game Training mode. Every step below comes from real starter-district flights.

---

## 1. Why Learn in the Live Game Instead of In-Game Training?

Skip the built-in Pilot Assessment / Training Simulations and start directly in **Solo Play** inside the Pilots' Federation starter systems (`Matet`, `Sharur`, `Dromi`). Learning in live Solo mode is faster, clearer, and far more reliable:

1. **In-Game Training Omits Normal Flight Events:** During the built-in tutorial, Elite Dangerous does not report normal live events such as undocking, collecting cargo, mission updates, or incoming messages. Many of the mod's clearest spoken confirmations depend on those events.
2. **Training Objects Do Not Behave Like Normal Space:** The training obstacle rings do not show up in Navigation or Contacts, and the on-screen target marker disappears as soon as a ring enters a wide front window rather than dead center. Practice canisters are also missing from Contacts, and drifting outside invisible boundaries triggers forced control locks.
3. **Live Solo Play Is Safe for Beginners:** Your starter Sidewinder comes with an **Advanced Docking Computer**, **Supercruise Assist**, and a free replacement safety net on the Insurance / Redeploy screen. You earn real credits while practicing the exact controls you will use throughout the galaxy.

---

## 2. First Launch & Recommended Keyboard Preset

1. **Start NVDA and Open the Accessibility Launcher** by double-clicking `EliteDangerousAccess.bat`.
   - The launcher connects read-only to the game—you can start, pause, or close it anytime without closing Elite Dangerous.
2. **Choose Your Game Version and Launch Elite Dangerous:**
   - Switch to the **Elite Launcher** tab inside the accessibility launcher window, open Frontier Launcher via Steam (`Open Elite Launcher - Steam`), select your version in the **Game Version** list, and press Play. (If Elite Dangerous is already running, the mod attaches automatically.)
   - **If your account owns Odyssey:** Frontier Launcher defaults to `Elite Dangerous: Odyssey`, where a brand-new Commander begins in an on-foot tutorial instead of a ship cockpit. Select **Live `Elite Dangerous: Horizons`** (not `Legacy Horizons`) in the **Elite Launcher** tab before pressing Play. If you ever launch Odyssey on foot by mistake, the mod warns you right away—exit to desktop and choose **`Elite Dangerous: Horizons`** in the **Elite Launcher** tab (or under **VERSIONS** in Frontier Launcher).
3. **Choose Your Mod Language:** The launcher automatically matches your Windows language (English or Korean), and you can switch anytime in the launcher window.
4. **Apply the `EliteAccessKeyboard` v2 Preset (Strongly Recommended):**
   - Apply the `EliteAccessKeyboard` preset from the launcher. It backs up your existing keyboard settings and configures ship and SRV controls for keyboard-only play without touching game installation files:
     - **Right-Hand 3-Axis Rotation (no mouse drift):** `I` Pitch Up, `K` Pitch Down, `J` Yaw Left, `L` Yaw Right, `U` Roll Left, `O` Roll Right.
     - **Left-Hand 3-Axis Thrust & Throttle:** `W`/`S` throttle up/down, `A`/`D` lateral thrust left/right, `R`/`F` vertical thrust up/down, `X` 0% Stop, `Tab` Engine Boost; throttle presets on `Shift+1` (25%), `Shift+2` (50% blue zone — best turn rate), `Shift+3` (75% Supercruise 7-second deceleration), `Shift+4` (100%).
     - **Weapons, Targeting & Defense:** `Space` Primary Fire / Scan, `B` Secondary Fire, `T` Target Ahead, `H` Highest Threat, `,` / `.` Cycle Hostiles, `G` / `Shift+G` Cycle Ships, `Y` / `Shift+Y` Subsystems, `N` / `Shift+N` Fire Groups; defense keys on `Shift+X` Heat Sink, `Shift+C` Chaff, `Shift+V` Shield Cell, `Shift+B` ECM, `Ctrl+B` Scan Neutraliser.
     - **Navigation & Ship Toggles (right-hand toggles on `Left Ctrl` to avoid combat `Shift` conflicts):** `Ctrl+J` Frame Shift Drive (Jump / Supercruise), `Ctrl+H` Supercruise only (and SRV Recall/Dismiss Ship), `Ctrl+K` Target Next System in Route, `Ctrl+L` Landing Gear, `Ctrl+U` Hardpoints (and SRV Turret), `Ctrl+O` Codex; left-hand toggles `Shift+;` Cargo Scoop, `Shift+M` Combat/Analysis HUD Mode, `Shift+Z` Flight/Drive Assist, `Shift+Delete` Silent Running; maps on `` ` `` (grave) Galaxy Map and `\` System Map; `Z` Previous Page.
     - **Safety, SRV & NVDA Protection:** Unbinds **Jettison All Cargo**, bare `Left Shift`, and visual-only lights/night-vision keys that conflict with NVDA (`Insert` and Numpad), disables mouse drift, aligns SRV driving to `W`/`S`/`A`/`D` with `I`/`K` air pitch, `F` vertical thrusters, `R` reverse, and `I`/`K`/`J`/`L` turret aim, pre-binds FSS/DSS keys (`Space`, `E`/`Q`, `I`/`K`/`J`/`L`), and moves fighter orders onto `Ctrl+5` through `Ctrl+-`.

### Keeping the Mod Up to Date

1. **Automatic & Manual Checks:** On startup, the launcher checks the GitHub `Latest` release automatically (toggle **Auto-check for updates on startup** in settings; enabled by default). You can also open the **Mod** tab and press **Check for Updates** anytime.
2. **Verified In-Place Updates (Portable Builds):** The updater detects both newer versions and newer same-tag hotfixes (comparing content/ZIP SHA-256 hashes and build timestamps without downgrading). It verifies GitHub downloads with Windows TLS (OS root CA, OCSP/CRL revocation check, strict GitHub host allowlist) and SHA-256 before replacing files in place, preserves `runtime/` (settings and logs), and rolls back automatically if replacement fails.
3. **No Game Interruption:** The updater asks for confirmation first and never steals focus while you are playing or when the launcher is in the background. After updating, only the launcher restarts while Elite Dangerous stays running.
4. **Read-Only Folders:** If installed in a read-only folder such as `Program Files`, Windows prompts for administrator approval (UAC) to swap the files, then relaunches the launcher with standard user permissions.
5. **Source Checkouts & CLI Check:** Source/Git checkouts are check-only—use `git pull` instead. For a read-only CLI check, run `python access.py --check-update` (exit code `0` up to date, `10` update available, `1` error).

---

## 3. Entering Solo Play & Getting a Feel for Ship Movement

1. On the Main Menu, use Arrow keys and `Enter`/`Space` to choose **Continue** -> **Solo Play**. (If you are creating a brand-new Commander, the mod reads the Commander name field, each step's position, the starting-package cards, the starting locations, the final licence summary, and confirmation dialogs; you can skip the starter tutorial when prompted or exit it from the pause menu into Solo Play.)
2. Once inside the cockpit, learn two flight habits early:
   - **Rotation Axis Speeds:** On a Sidewinder, **Roll** (`U` / `O`) is very fast (~120°/s—tap briefly), **Pitch** (`I` / `K`) is medium (~45°/s), and **Yaw** (`J` / `L`) is slow (~15°/s). For big turns, **roll so the target is at 12 o'clock or 6 o'clock, then pitch** instead of holding yaw for 10 seconds.
   - **`Tab` Boost Protection:** Engine Boost (`Tab`) sits right next to `Q`/`W`/`A`. Near stations or obstacles, or while landing gear or the cargo scoop is deployed, the mod blocks an accidental single tap and warns you (double-tap within 1.5 seconds only if you truly want to boost).

---

## 4. Essential Shortcuts & Cockpit Panels

### Cockpit Panels (Standard Game Keys)
- `1`: **External Panel** (Navigation, Transactions/Missions, Contacts).
- `2`: **Comms Panel** (Chat, Inbox, Social).
- `3`: **Role Panel** (Helm, SRV, Fighters).
- `4`: **Internal Panel** (Home, Modules, Fire Groups, Ship, Inventory/Cargo, Status).
- Inside panels: `Q`/`E` switch top tabs, Arrow keys move focus, `Space`/`Enter` selects, `Backspace`/`Escape` goes back.

### `/` Ship Dashboard (Quick Browsing + 23 Ship Controls)
- Press `/` (or Numpad `/`) to open the dashboard; press `Escape` or `/` to close.
- Use Left/Right arrows for categories, Up/Down arrows for items, and `Enter`/`Space` to hear details or trigger a ship control (landing gear, cargo scoop, hardpoints, FSD, power pips, lights, panel shortcuts, and more).
- Single-letter quick-read keys inside the dashboard: `F` Fuel, `S` Shields, `H` Hull & Heat, `P` Power Pips, `G` Ship Systems, `T` Target, `N` Navigation & FSD, `L` Location & Docking, `C` Cargo, `M` Missions, `W` Warnings, `R` Recent Comms, `A` Coordinates, `I` or `K` Help.

### One-Stroke Flight Hotkeys (`Left Alt` + Letter — Outside Dashboard)
Always use **Left Alt** so Right Alt (language/IME key) is never affected:

1. `Left Alt + S`: Speed, throttle gauge, and proximity warning (`PROX`).
2. `Left Alt + D`: Distance and Supercruise ETA to your target inside the current system (a station, body, or signal). For the next star system on your route, use `Left Alt + R`.
3. `Left Alt + H`: Shields, hull, and heat.
4. `Left Alt + V`: One-line flight summary.
5. `Left Alt + C`: Toggle 3D compass / cargo-scoop audio beacon.
6. `Left Alt + G`: Spoken clock direction and up/down/left/right angle to target.
7. `Left Alt + R`: Current system, fuel %, next jump on your route (including whether the star is scoopable), and any FSD blockers (landing gear, cargo scoop, hardpoints, mass-lock, cooldown).
8. `Left Alt + M`: Recent ship computer messages and damaged or offline module alerts.
9. `Left Alt + O`: Active objectives and mission prompts.
10. `Left Alt + P`: Planetary attitude, altitude, gravity, and landing guide.
11. `Left Alt + A`: Toggle planetary horizon audio beacon.
12. `Left Alt + L`: Manual landing-pad alignment status (inside stations and on exterior pads once docking is granted).
13. `Left Alt + T`: Combat target (shields, hull, subsystem) and weapon/hardpoint/fire-group status.
14. `Left Alt + B`: Nearby stars/bodies and 3D radar contacts summary (hostiles, armed ships, locked target, nearest contact).

### Global Controls
- `Ctrl + Alt + F9`: Accessibility help.
- `Ctrl + Alt + F10`: Repeat last announcement.
- `Ctrl + Alt + F11`: Switch speech verbosity (quiet, normal, verbose).
- `Ctrl + Alt + F12`: Stop the mod while keeping Elite Dangerous running.

---

## 5. Your First Real Flight Loop (Undock -> Jump -> Supercruise -> Dock)

Practice this loop between `Matet` (`Coelho Station`) and `Sharur` (`Archias Port`):

1. **Undock:** In the docked station menu, select **Auto Launch** (or **Launch**). Wait until you hear undocking complete and mass-lock clear.
2. **Plot a Route:** Press `` ` `` to open the Galaxy Map (see Section 6) and plot a route to `Sharur`, or pick a nearby system directly from `1` External Panel -> Navigation.
3. **Check FSD Readiness & Jump:** Press `Left Alt + R` to verify landing gear, cargo scoop, and hardpoints are stowed and mass-lock is clear. Press `Ctrl+J` to charge the Frame Shift Drive.
   - If the target system is behind you or off-center, follow the 3D alignment beacon and FSD alignment cues until you are centered on the destination.
4. **Post-Jump Star Safety:** Right after arriving at the destination star, the mod automatically cuts throttle to **0% (`X`)** and turns on the 3D directional beacon so you can safely steer away from the star toward your next target (touching any flight key gives immediate manual control).
   - **Audio Polarity:** Follow the steady **low 3D guide tone** (when `Left Alt + C` is on) or the crisp **directional double-tick** (when `Left Alt + C` is off) toward safety.
   - **Safe-Heat Fuel Scooping:** While actively scooping fuel in supercruise with verified heat **below 68%** and no overheating, `IMPACT`, or obscured target warning, automatic star-evasion speech and beacon detours relax into a calm, low-volume star-position soundscape so you can hold course and scoop smoothly. Full evasion resumes immediately if heat reaches **68%+**, heat telemetry is unavailable, overheating/`IMPACT`/obscured warnings trigger, or you stop scooping (and FSD-charge thermal warnings remain active whenever scooping).
   - The **star rumble/crackle soundscape** marks where the star or obstacle itself sits—always steer **away** from it until you hear **"Path clear"**, and keep the star behind/clear before throttling up or charging FSD.
5. **Select Station & Fly Supercruise:**
   - Open `1` External Panel -> Navigation, pick your destination station (for example, `Archias Port`), and choose **Lock Destination** (or **Lock and Supercruise Assist** if equipped).
   - Turn on `Left Alt + C` (3D compass beacon). A steady low 3D tone pans toward the destination and fades out with a rising two-tone chime when you are lined up dead ahead.
   - Accelerate to 100% (`Shift+4`). Listen to the automatic ETA prompts: at **10 seconds**, get ready to slow down; at **7 seconds**, press **`Shift+3` (75% throttle)** so you never overshoot the station.
   - When you hear **`SAFE DISENGAGE READY`** (within 1 Mm and under 1 Mm/s), press `Ctrl+J` to drop into normal space near the station.
6. **Approach & Dock:**
   - Fly toward the station (use `Left Alt + C` or `Left Alt + D` anytime). As soon as you pass within **7.5 km**, the mod announces docking request range.
   - Open `1` External Panel -> press `E` twice to reach **Contacts** -> select the station -> **Request Docking**.
   - Once docking is granted, cut throttle to **0% (`X`)** to let the **Advanced Docking Computer** land automatically, or use `Left Alt + L` for live landing-pad alignment cues (inside stations as well as on exterior outposts and surface pads).

---

## 6. Using the Galaxy Map & System Map

- Press `` ` `` for the **Galaxy Map** or `\` for the **System Map**.
- **Searching and Plotting Routes:**
  1. Move to the **Search** icon on the left bar and activate the search box. While the Galaxy Map (or Comms / any text input field) is open, the `/` dashboard pauses automatically so your keystrokes go straight into search.
  2. Type a system name (such as `Sharur` or `Matet`), press `Enter`, then move down to the search result and choose **Plot Route** on the right-hand bar.
- **Browsing Map Modes & Filters:**
  - Open **Map Mode** on the left bar to filter by **Pilots' Federation**, **Allegiance**, **Economy**, **Star Type**, **User Data**, and more. Each button announces its label and current filter setting.
  - Moving across stars in the map announces nearby system info cards.
- Press `Escape` or `` ` `` to return to the cockpit.

---

## 7. Learning Missions Step by Step (Recommended Order)

Inside any starter station, open **Starport Services** -> **Mission Board** and try these four mission types in order:

### Stage 1: Data Courier Missions (Best First Mission)
- Pick **Courier Job Available** missions between `Matet`, `Sharur`, and `Dromi`.
- They require **0 cargo space** and zero combat. Take 1–3 missions heading to the same station, jump there, dock, open **Mission Board** -> **Completed Missions**, and turn them in for credits.

### Stage 2: Source & Return / Commodity Missions
- Example: missions asking you to buy and deliver a commodity such as `Basic Medicines`.
- Open **Commodities Market**, buy the required tons, check your hold in `4` Internal Panel -> **Inventory** -> **Cargo**, fly back, and turn in the mission.

### Stage 3: Salvage & Cargo Scoop Missions (e.g., `Encrypted Data Storage`)
This is the best way to practice normal-space maneuvering and 3D cargo-scoop audio:
1. Accept 1–3 legal **Encrypted Data Storage Salvage Operation** missions (usually in a neighboring starter system such as `Sharur`).
2. Jump to the target system. Open `1` External Panel -> **Navigation** and look for a blue **Mission Signal Source** (if none appear, drop at the **Nav Beacon**, target the physical Nav Beacon in Contacts, and point at it for a few seconds to reveal the signal sources).
3. Supercruise to the **Mission Signal Source** using the 7-second rule and drop with `Ctrl+J` when `SAFE DISENGAGE READY` sounds.
4. In normal space, open `1` External Panel -> **Contacts** and select **`Canister (Encrypted Data Storage)`** (ignore unrelated floating canisters such as `Grain` unless you want them).
5. Deploy the **Cargo Scoop** (`Shift+;`) and keep your speed low (`Shift+1` 25% throttle, **under 40 m/s** so you do not destroy the canister on impact).
6. Follow the **3D audio beacon** (`Left Alt + C`):
   - Even when the canister is behind you or outside the front scoop cone, the beacon tracks it smoothly in full 360°.
   - As the canister enters your front scoop cone, follow the fine alignment cues and distance callouts (`100m`, `50m`, `25m`) straight into the scoop.
7. When you hear **`Encrypted Data Storage` collected, mission cargo** and **`Mission Redirected`** (back to `Matet / Coelho Station`), retract the Cargo Scoop (`Shift+;`).
8. You can double-check your hold in `4` Internal Panel -> **Inventory** -> **Cargo** (each row reads item name, tons, average price, and `Mission` tag—matching mission items are numbered `1st`, `2nd`, `3rd`). Return to the station and turn in your completed missions.

### Stage 4: Planetary Surface Ports (e.g., `Dromi 3 a / Aitkins Hub`)
1. Lock the surface settlement from Navigation and approach in Supercruise.
2. In **Orbital Cruise**, fly level using `Left Alt + P` (attitude, altitude, gravity) and `Left Alt + A` (horizon audio beacon) until the mod announces the **32°–48° descent corridor** below the horizon, then pitch down to descend while keeping pitch gentler than **-52°** (and steeper than **-7°** during Glide).
3. Follow the **Glide** callouts down to normal space, approach within 7.5 km, request docking in `1` Contacts, and let the Docking Computer land you on the surface pad.

---

## 8. Emergencies, Recovery & Safe Habits

- **`PROX` & Obstacle Recovery:** If you hear `PROX` or your speed drops to `0` while throttle is up, stop forward thrust (`X`), reverse briefly, turn away using the obstacle avoidance callout, and then fly forward again.
- **Interdiction:** If an NPC interdicts you in Supercruise, either follow the automatic 3D escape-vector beacon or cut throttle to **0% (`X`)** to submit (giving a much shorter FSD cooldown), put power pips into Systems and Engines, boost away, and jump (`Ctrl+J`) as soon as cooldown clears.
- **Space Combat & Survival:** Press `Left Alt + T` for active combat target and weapon/hardpoint/fire-group status, `Left Alt + H` for shields/hull/heat, and `Left Alt + B` for nearby stars/bodies and 3D radar contacts (heat, oxygen, and interdiction alerts speak automatically). During normal-space ship combat, the manual audio crosshair automatically guides your aim with two-note stereo elevation cues and a steady lock-on tone when your target is in the firing cone.
- **Ship Destruction (Insurance / Redeploy):** If your ship is destroyed, the mod reads the full Insurance / Redeploy screen—review your rebuy cost and choose **Redeploy** to respawn at your last station with your insured ship.
- **Exiting Cleanly:** Press `Escape` -> **Exit to Main Menu** (or **Exit to Desktop**). Closing the accessibility launcher (`Alt+F4`) always leaves Elite Dangerous running safely.
