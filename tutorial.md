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
   - **Disable the Steam Overlay before launching (Steam players):** In Steam, open Elite Dangerous **Properties -> General** and turn **Enable the Steam Overlay while in-game** **Off**. Pressing `Shift+Tab` (used when stepping backward through Galaxy Map zones, or hit by mistake) opens the Steam Overlay and silently traps keyboard focus away from the game.
   - **If your account owns Odyssey:** Frontier Launcher defaults to `Elite Dangerous: Odyssey`, where a brand-new Commander begins in an on-foot tutorial instead of a ship cockpit. Select **Live `Elite Dangerous: Horizons`** (not `Legacy Horizons`) in the **Elite Launcher** tab before pressing Play. If you ever launch Odyssey on foot by mistake, the mod warns you right away—exit to desktop and choose **`Elite Dangerous: Horizons`** in the **Elite Launcher** tab (or under **VERSIONS** in Frontier Launcher).
3. **Choose Your Mod Language & Audio Beacon Volume:** The launcher automatically matches your Windows language (English or Korean), and you can switch anytime in the launcher window. Use **Audio Beacon Volume** (`Alt+B`, `5%`–`100%`, default `100%`) under Accessibility Settings to balance all 3D beacons and mod audio cues against game audio and NVDA; changes apply live and persist across sessions.
4. **Apply the `EliteAccessKeyboard` v2 Preset (Strongly Recommended):**
   - Apply the `EliteAccessKeyboard` preset from the launcher. It backs up your existing keyboard settings and configures ship and SRV controls for keyboard-only play without touching game installation files. It keeps what you have set on a stick, throttle or gamepad, including reversed directions, dead zones and the throttle range. The game stores two inputs for each action, so the preset's key takes the first place and your button the second. If you had two buttons on the same action, the launcher names the action whose second button was replaced. Each time you apply the preset, a copy of the old file is saved next to it in the game's `Bindings` folder, with a name ending in `.bak`. The keys are:
     - **Right-Hand 3-Axis Rotation (no mouse drift):** `I` Pitch Up, `K` Pitch Down, `J` Yaw Left, `L` Yaw Right, `U` Roll Left, `O` Roll Right.
     - **Left-Hand 3-Axis Thrust & Throttle:** `W`/`S` throttle up/down, `A`/`D` lateral thrust left/right, `R`/`F` vertical thrust up/down, `X` 0% Stop, `Tab` Engine Boost; throttle presets on `Shift+1` (25%), `Shift+2` (50%), `Shift+3` (75% Supercruise 7-second deceleration), `Shift+4` (100%).
     - **Weapons, Targeting & Defense:** `Space` Primary Fire / Scan, `B` Secondary Fire, `T` Target Ahead, `H` Highest Threat, `,` / `.` Cycle Hostiles, `G` / `Shift+G` Cycle Ships, `Y` / `Shift+Y` Subsystems, `N` / `Shift+N` Fire Groups; defense keys on `Shift+X` Heat Sink, `Shift+C` Chaff, `Shift+V` Shield Cell, `Shift+B` ECM, `Ctrl+B` Scan Neutraliser.
     - **Navigation & Ship Toggles (right-hand toggles on `Left Ctrl` to avoid combat `Shift` conflicts):** `Ctrl+J` Frame Shift Drive (Jump / Supercruise), `Ctrl+H` Supercruise only (and SRV Recall/Dismiss Ship), `Ctrl+K` Target Next System in Route, `Ctrl+L` Landing Gear, `Ctrl+U` Hardpoints (and SRV Turret), `Ctrl+O` new Codex discovery (only while its message is on the screen); left-hand toggles `Shift+;` Cargo Scoop, `Shift+M` Combat/Analysis HUD Mode, `Shift+Z` Flight/Drive Assist, `Shift+Delete` Silent Running; maps on `` ` `` (grave) Galaxy Map and `\` System Map; `Z` Previous Page.
     - **Safety, SRV & NVDA Protection:** Unbinds **Jettison All Cargo**, bare `Left Shift`, and visual-only lights/night-vision keys that conflict with NVDA (`Insert` and Numpad), disables mouse drift, aligns SRV driving to `W`/`S`/`A`/`D` with `I`/`K` air pitch up/down, `F` vertical thrusters, `R` reverse, `N` / `Shift+N` fire groups, `Shift+M` Combat/Analysis HUD Mode, and `I`/`K`/`J`/`L` turret aim, sets FSS keys (`Space` scan, `E`/`Q` zoom, camera up `I`, down `K`, left `J`, right `L`) and DSS keys (`Space` fires a probe, `I`/`K`/`J`/`L` aim, `V` switches between the front and back of the planet), and moves fighter orders onto `Ctrl+5` through `Ctrl+-`.

### Keeping the Mod Up to Date

1. **Automatic & Manual Checks:** On startup, the launcher checks the GitHub `Latest` release automatically (toggle **Auto-check for updates on startup** in settings; enabled by default). You can also open the **Mod** tab and press **Check for Updates** anytime.
2. **Verified In-Place Updates (Portable Builds):** The updater detects both newer versions and newer same-tag hotfixes (comparing content/ZIP SHA-256 hashes and build timestamps without downgrading). It verifies GitHub downloads with Windows TLS (OS root CA, OCSP/CRL revocation check, strict GitHub host allowlist) and SHA-256 before replacing files in place, preserves `runtime/` (settings and logs), and rolls back automatically if replacement fails.
3. **No Game Interruption:** The updater asks for confirmation first and never steals focus while you are playing or when the launcher is in the background. After updating, only the launcher restarts while Elite Dangerous stays running.
4. **Read-Only Folders:** If installed in a read-only folder such as `Program Files`, Windows prompts for administrator approval (UAC) to swap the files, then relaunches the launcher with standard user permissions.
5. **Source Checkouts & CLI Check:** Source/Git checkouts are check-only—use `git pull` instead. For a read-only CLI check, run `python access.py --check-update` (exit code `0` up to date, `10` update available, `1` error).

---

## 3. Entering Solo Play & Getting a Feel for Ship Movement

1. On the Main Menu, use Arrow keys and **`Space`** to choose **Continue** -> **Solo Play**. Use **`Space`** as your primary select key across in-game menus, Station Services, and cockpit panels; `Enter` does not select on every game screen (use `Enter` to confirm text inputs such as Galaxy Map search, and either `Enter` or `Space` inside the mod's `/` dashboard). (If you are creating a brand-new Commander, the mod reads the Commander name field, each step's position, the starting-package cards, the starting locations, the final licence summary, and confirmation dialogs; you can skip the starter tutorial when prompted or exit it from the pause menu into Solo Play.)
2. Once inside the cockpit, learn two flight habits early:
   - **Rotation Axis Speeds & Ship-Relative Alignment:** On a Sidewinder, **Roll** (`U` / `O`) is very fast (~120°/s—tap briefly), **Pitch** (`I` / `K`) is medium (~45°/s), and **Yaw** (`J` / `L`) is slow (~15°/s). For big turns, **roll first, then pitch** instead of holding yaw for 10 seconds. The 3D compass beacon (`Left Alt + C`) is always ship-relative, so you do not need to count roll degrees—simply roll until the left/right pull disappears (placing the target purely above or below), then pitch onto it.
   - **`Tab` Boost Protection:** Engine Boost (`Tab`) sits right next to `Q`/`W`/`A`. Near stations or obstacles, or while landing gear or the cargo scoop is deployed, the mod blocks an accidental single tap and warns you (double-tap within 1.5 seconds only if you truly want to boost).

---

## 4. Essential Shortcuts & Cockpit Panels

### Cockpit Panels (Standard Game Keys)
- `1`: **External Panel** (Navigation, Transactions/Missions, Contacts).
- `2`: **Comms Panel** (Chat, Inbox, Social).
- `3`: **Role Panel** (Helm, SRV, Fighters).
- `4`: **Internal Panel** (Home, Modules, Fire Groups, Ship, Inventory/Cargo, Status).
- Inside panels: `Q`/`E` switch top tabs, Arrow keys move focus, **`Space`** selects (use `Space` as the primary in-game select key; `Enter` only works on certain screens, text inputs, and the mod's `/` dashboard), `Backspace`/`Escape` goes back.

### `/` Ship Dashboard (Quick Browsing + 23 Ship Controls)
- Press `/` (or Numpad `/`) to open the dashboard; press `Escape` or `/` to close.
- Use Left/Right arrows for categories, Up/Down arrows for items, and `Enter`/`Space` to hear details or trigger a ship control (landing gear, cargo scoop, hardpoints, FSD, power pips, lights, panel shortcuts, and more).
- Single-letter quick-read keys inside the dashboard: `F` Fuel, `S` Shields, `H` Hull & Heat, `P` Power Pips, `G` Ship Systems, `T` Target, `N` Navigation & FSD, `L` Location & Docking, `C` Cargo, `M` Missions, `W` Warnings, `R` Recent Comms, `A` Coordinates, `U` Universe & Mining, `I` or `K` Help.

### One-Stroke Flight Hotkeys (`Left Alt` + Letter — Outside Dashboard)
Always use **Left Alt** so Right Alt (language/IME key) is never affected:

1. `Left Alt + S`: Speed, throttle gauge, and proximity warning (`PROX`).
2. `Left Alt + D`: Where you are heading. For a place in this system, its distance and Supercruise ETA. For another star system, "Next jump" with its name and distance. An object you have only selected nearby is read by `Left Alt + T`.
3. `Left Alt + H`: Shields, hull, and heat.
4. `Left Alt + V`: One-line flight summary.
5. `Left Alt + C`: Toggle 3D compass / cargo-scoop audio beacon.
6. `Left Alt + G`: Which way to turn, and how far, to face your destination. `Left Alt + D` says what the destination is.
7. `Left Alt + R`: Current system, fuel %, next jump on your route (including whether the star is scoopable), and any FSD blockers (landing gear, cargo scoop, hardpoints, mass-lock, cooldown).
8. `Left Alt + M`: Recent ship computer messages and damaged or offline module alerts.
9. `Left Alt + O`: Active objectives and mission prompts.
10. `Left Alt + P`: Planetary attitude, altitude, gravity, and landing guide.
11. `Left Alt + A`: Toggle planetary horizon audio beacon.
12. `Left Alt + L`: Manual landing-pad alignment status (inside stations and on exterior pads once docking is granted).
13. `Left Alt + T`: Target (name, distance, and shields, hull and subsystem for a ship) and weapon/hardpoint/fire-group status.
14. `Left Alt + B`: Nearby stars/bodies and 3D radar contacts summary (hostiles, armed ships, locked target, nearest contact).
15. `Left Alt + F`: Nearest star or planetary body neutral 3D bearing (matching `Left Alt + G` degrees) with hazard-zone status, heat, fuel, scoopable star class, and active scoop rate.
16. `Left Alt + X`: Arm or clear a 1-shot celestial detour bypass for the currently targeted star/planet while keeping emergency thermal and exclusion alerts active.
17. `Left Alt + E`: Hostile ship count and nearest hostile neutral 3D bearing, distance (`m`/`km` in normal space), closing/opening cue, and lock status (or armed ships separately when no hostiles are present).
18. `Left Alt + U`: Surrounding universe and mining briefing (current system, space zone, celestial bodies, planetary rings/belts, stations, signals, active ring asteroids, refinery, and limpets).
19. `Left Alt + N`: Toggle the 3D mining asteroid audio sonar (reuses the planetary horizon 330 Hz guide tone and lock/range chimes inside planetary rings and asteroid belts, adapts the optimal range chime to your equipped mining laser range and asteroid size, holds aim on a newly prospected rock with wanted minerals until depletion or departure, suppresses harmless collector-limpet proximity chatter while keeping genuine collision warnings active, automatically yields to combat on hostile threats, and saves its toggle state).
20. `Left Alt + K`: Full live mining status on demand (active or nearest asteroid, ring prospecting/depletion counts, refinery bins and jam warnings, collector/prospector limpets, cargo fill, and ignore list). While mining inside a ring, prospector mineral breakdowns (respecting your Ignore list), asteroid depletion, refinery jams, 0 active collectors, 90%/100% cargo capacity, and pirate scans or hostile ships announce automatically.

### Reading the Details Pop-Up Line by Line
Opening an entry in the Navigation list reads its facts and description in full. To hear them again one at a time:

1. `Left Alt + Down Arrow`: Next line. A line is one fact, such as "Has Rings: Yes", or one sentence.
2. `Left Alt + Up Arrow`: Previous line.

At the last or first line, the same line is read again. Focus stays on the pop-up's button, so `Space` still activates it. These two keys also read the open mission on the Mission Board, the goods in the Commodities Market, the summary on the Fire Groups tab, and descriptions or multi-line details on other in-game menus (such as Outfitting, Shipyard, Codex, Powerplay, GalNet, and dialogs). On plain single-line buttons and outside menus, the game receives them normally.

### Reading a Mission
In the list of the Mission Board, each mission says its name, destination, and reward. Press `Space` to open one.

On the mission's page, `Left Alt + Down Arrow` and `Left Alt + Up Arrow` read the whole mission one line at a time. You hear the tasks, the threat level, the time left, the place, the cargo, and the reward. This works from every button on the page, including **Accept Mission**. Missions without a reward, such as "Conflict Training Area", have no details panel to move to, so these keys are the only way to read them.

### Buying and Selling Goods
The Commodities Market has a **Buy** tab with the goods this station sells, and a **Sell** tab with the goods it takes. The mod says the category when it changes, and then the item.

- On the **Buy** tab you hear "Scrap, buy for 111 credits, supply 9,572, profit 160". Supply is how many units the station has. Profit is what you would make on one unit at the galactic average price. The **Profit** button lets you compare with one station instead, and "no price to compare" then means that this station does not trade the item.
- On the **Sell** tab you hear "Coffee, sell for 1,743 credits, demand 205, profit 320, mission needs 2". Demand is how many units the station wants. "No real demand, sold here" means that the station sells the item itself and pays little for it. Goods on this tab are not for sale here. "Mission goods sell with care" means that you carry goods a mission needs, so do not sell them.

`Left Alt + Down Arrow` and `Left Alt + Up Arrow` read the details of the item one line at a time. Stations that sell it come first, such as "Produced By Matet, 12.58 light years, Coelho Station, costs 1,297 credits". Stations that buy it follow. This is how you find out where to buy goods for a mission.

Press `Space` on an item to open the window for buying or selling it.

1. The focus starts on the amount. `Right Arrow` and `Left Arrow` change it, and you hear the amount and the total, such as "1 of 2, 1,744 credits". When you sell, it also says what you make compared with the price you paid, such as "862 credits Profit".
2. `Down Arrow` moves to **Buy** or **Sell**, and `Space` confirms.
3. The right side of the window lists stations. "Stations that buy it" says what each one pays, and "Stations that sell it" says what each one charges. `Space` on a station shows it on the galaxy map. You don't need this side to buy or sell.

### Setting Up Fire Groups
A fire group decides what your two triggers do. `Space` is primary fire and `B` is secondary fire. You can have up to eight groups, and `N` and `Shift+N` switch between them while you fly.

Open the Internal Panel with `4` and press `E` until you hear "Fire Groups". The tab is a grid. Each row is one weapon or scanner, and each column is one group.

1. `Up Arrow` and `Down Arrow` move between weapons and scanners. `Left Arrow` and `Right Arrow` move between groups.
2. Each cell says the name, the size and rating, the group, and the trigger, such as "First Pulse Laser, 1G, group A, primary fire". "Empty" means the weapon does nothing in that group. "First" and "Second" are added when you have several of the same weapon, in the order of the list.
3. `Space` changes the cell from empty to primary fire, then to secondary fire, then back to empty. You hear only the new value.
4. The last column says "new group". Putting something in it creates that group.
5. `Left Alt + Down Arrow` and `Left Alt + Up Arrow` read a summary one line at a time. It says what is on each trigger in each group, and then what is not assigned to any group.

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
4. **Post-Jump Star Safety & Non-Coercive Celestial Safety Guard:** Right after arriving at the destination star, depending on **Post-Jump Behavior** (`dethrottle_only` by default, `dethrottle_and_turn`, or `off`), the mod cuts throttle to **0% (`X`)** (and optionally turns clear of front stars) so you can safely orient toward your next target (touching any flight key gives immediate manual control).
   - **Audio Polarity:** Follow the steady **low 3D guide tone** (when `Left Alt + C` is on) or the crisp **directional double-tick** (when `Left Alt + C` is off) toward safety.
   - **Concise System Overview:** Right after the arrival safety alert, when the game journal provides them, you hear a short overview of the system (primary star class and scoopable status, security level, allegiance, economy, and inhabited/uninhabited status). Unverified or missing fields are omitted instead of guessed. The same details appear when you inspect **Location** in the `/` dashboard.
   - **Non-Coercive Detours & Thermal Thresholds:** While fuel scooping (including an 8-second grace period after reaching a full tank), heat below 72% stays quiet, 72%–81% raises a brief awareness notice, and 82%+ (or fast heating at 78%+) triggers an emergency overheat alert. During FSD charging, thermal alerts hold until 85%+. In `Balanced` mode (default), steering directly toward your target or a body for 1.5 seconds yields advisory detours to manual steering (`Keeping manual steering`), or you can press **`Left Alt + X`** anytime to arm a 1-shot bypass for that target or body. Supercruise Assist, surface landings, and Orbital Cruise/Glide never trigger star-detour hijacks.
   - The **star rumble/crackle soundscape** marks where the star or obstacle itself sits—always steer **away** from it until you hear **"Path clear"** (after 1.5 seconds of continuous clearance), and keep the star behind/clear before throttling up or charging FSD.
5. **Select Station & Fly Supercruise:**
   - Open `1` External Panel -> Navigation, pick your destination station (for example, `Archias Port`), and choose **Lock Destination** (or **Lock and Supercruise Assist** if equipped).
   - Turn on `Left Alt + C` (3D compass beacon). It moves relative to your ship so you can roll until left/right pull disappears, then pitch straight onto the target. Its four audio cues are:
     1. **In front:** Steady low 3D tone panning toward the target.
     2. **Behind:** Lower-pitched pulsing tone panning toward the turn direction.
     3. **Above or below:** Higher pitch when the target is above your nose, lower pitch when below.
     4. **Aligned straight ahead:** Ascending two-tone lock chime, followed by silence while you stay on target.
   - Accelerate to 100% (`Shift+4`). Listen to the automatic ETA prompts: at **10 seconds**, get ready to slow down; at **7 seconds**, press **`Shift+3` (75% throttle)** so you never overshoot the station. Both the 7-second deceleration prompt and the overspeed warning also play a distinct descending audio chime that steering or throttle keypresses cannot cut off.
   - When you hear **`SAFE DISENGAGE READY`** (within 1 Mm and under 1 Mm/s), press `Ctrl+J` to drop into normal space near the station.
6. **Approach & Dock:**
   - Fly toward the station (use `Left Alt + C` or `Left Alt + D` anytime). As soon as you pass within **7.5 km**, the mod announces docking request range.
   - Open `1` External Panel -> press `E` twice to reach **Contacts** -> select the station -> **Request Docking**.
   - Once docking is granted, cut throttle to **0% (`X`)** to let the **Advanced Docking Computer** land automatically, or use `Left Alt + L` for live landing-pad alignment cues (inside stations as well as on exterior outposts and surface pads).

---

## 6. Galaxy Map: Understanding the 3D Map, Camera & Keyboard Exploration

Press `` ` `` to open the **Galaxy Map** and `\` to open the **System Map**. Press `Escape` or `` ` `` to return to your cockpit.

### 6.1 How the 3D Galaxy Map and Camera Work

Unlike a flat station menu, the Galaxy Map places star systems in open 3D space (forward/back, left/right, and up/down). Moving around the map moves a virtual **camera** through space—your ship stays safely parked wherever it is until you plot a route and jump.

1. **Two Reference Points (Current Ship System vs Camera Center):**
   - **Current ship system:** Where your ship actually is right now. By default, distance and direction announcements for every star are anchored from here so you know real jump range and heading.
   - **Camera center:** The point in the galaxy your map view is currently looking at. As you pan away from home, the star list updates around the camera center. Press `Home` anytime to snap the camera right back to your current system.
2. **Zoom Out (`X`) vs Zoom In (`Z`):**
   - **Zoom Out (`X`):** Pulls the camera higher above the galaxy. Each press of `W`/`S`/`A`/`D`/`R`/`F` now covers hundreds or thousands of light-years quickly so you can travel across whole sectors. However, when zoomed very far out, Elite Dangerous hides individual local stars and keeps only about 27 galaxy-wide landmark icons rendered. When that happens, the mod lets you know and prompts you to zoom back in with `Z`.
   - **Zoom In (`Z`):** Drops the camera back down into the local starfield. Movement becomes finer, and nearby individual systems (including unexplored procedural systems) load into the star list.
   - **Practical rhythm for long trips:** Hold `X` to zoom out → pan toward a distant region with `W`/`A`/`S`/`D`/`R`/`F` → hold `Z` to zoom back in until the local star cluster loads → browse the stars around your new viewpoint.
3. **Automatic Empty-Space Skipping:**
   - When you release the camera movement keys, the navigator waits for the camera to settle, automatically skips empty void between clusters, and refreshes the loaded star list around the camera—announcing the sector name, star count, and the first star.

### 6.2 Moving Between Map Zones & List Edges

The Galaxy Map has four screen zones in predictable order: **Top search bar**, **Left menu bar**, **Right panel** (shown when a system is selected), and **3D map canvas**.

1. Press `Tab` / `Shift+Tab` (outside active text editing and pop-ups) to cycle cleanly through those zones in order. `Alt+Tab` and `Ctrl+Tab` remain untouched.
2. Pressing `Up` at the top of a list or `Down` at the bottom of a submenu or empty search box stays clamped inside that list with a short edge cue (`Top of list`, `End of list`, or `No search results`) instead of jumping unexpectedly to the search bar or Back button.
3. When crossing between icon groups in the left top-level menu, the mod announces `Group X of Y`.

### 6.3 Exploring Stars & Plotting Routes Step by Step

1. **Open the Galaxy Map** with `` ` ``. The `/` dashboard pauses automatically while the map or any text box is open so every keystroke reaches the map cleanly.
2. **Move the camera** with `W`/`S` (forward/back), `A`/`D` (left/right), `R`/`F` (up/down), `Q`/`E` (turn left/right), `T`/`G` (tilt up/down), and `Z`/`X` (zoom in/out), then release the keys so the nearby star list refreshes. Press `Home` to return to your current system.
3. **Step through stars on the 3D map canvas** using **`J` / `K`** or **`Left Alt + Left/Right Arrow`** (hold any of these keys to repeat continuously). Each step announces the star's position in the list, name, star class (including whether it is KGBFOAM fuel-scoopable), distance, and direction.
4. **Preview the pointed star's details** with **`Left Alt + Up/Down Arrow`** line by line (keeping `Space` selection ready), or press **`Left Alt + I`** to hear full details plus the camera-to-star steering distance.
5. **Select and open the star** by pressing **`Space`** on the 3D map canvas. Using your own camera movement bindings (`W`/`S`/`A`/`D`/`R`/`F`, and `Z`/`X` if needed), the mod guides the game's 3D reticle straight onto that star, confirms it is hovered, and opens it. Press `Space` or any movement key to cancel mid-move. Whenever focus is on a panel button (such as **Plot Route**), a search result, or a text input, `Space` passes normally to the game.
6. **Inspect system details and plot your route:** Press `Tab` to enter the **Right panel**. Open **System Information** or **Powerplay Information** and use **`Left Alt + Up/Down Arrow`** to read every astronomical, political, and powerplay line cleanly without moving focus (star type, star class, distance, allegiance, population, government, state, economies, security level, controlling Power, control points, and defence ratings). Then return to the right-panel actions to choose **Plot Route**, **Set Target**, or **Add to Bookmarks**.

### 6.4 Galaxy Map Keyboard Shortcut Reference

Action hotkeys use **`Left Alt` only** so `Right Alt` (IME language toggle) stays untouched.

- **Camera movement (in-game):** `W`/`S` forward/back, `A`/`D` left/right, `R`/`F` up/down, `Q`/`E` turn left/right, `T`/`G` tilt up/down, `Z` zoom in, `X` zoom out, `Home` return to current system.
- **Zone navigation:** `Tab` / `Shift+Tab` cycle Top search, Left menu, Right panel (when open), and 3D map canvas.
- **Star stepping & selection (3D map canvas):** `J` / `K` or `Left Alt + Left/Right Arrow` (hold to repeat) to step stars; `Space` to move the 3D reticle onto the pointed star and select/open it.
- **Line-by-line reading:** `Left Alt + Up/Down Arrow` reads pointed star details on the 3D map canvas (without clearing `Space` readiness), or reads **System Information**, **Powerplay Information**, and pop-up text line by line.
- **Star list & info actions (`Left Alt`):**
  - `Left Alt + I`: Full star detail plus camera-to-star steering distance.
  - `Left Alt + C`: Copy the pointed star name to the clipboard (paste with `Ctrl+V` in Search).
  - `Left Alt + F`: Cycle filters (`All` -> `Scoopable KGBFOAM` -> `Special stars`).
  - `Left Alt + S`: Toggle sorting (`Nearest to camera` / `Nearest to current system`).
  - `Left Alt + D`: Toggle direction mode (`Camera-relative` front/back/left/right/up/down vs `Galactic cardinal`).
  - `Left Alt + R`: Refresh the star list manually around the current camera position.

### 6.5 Searching by Name, Map Modes & System Map

1. **Searching by system name:** Press `Tab` to reach the **Top search bar**, type a system name (such as `Sharur` or `Matet`, or press `Ctrl+V` to paste a name copied with `Left Alt + C`), press `Enter`, move `Down` to the search result, and trigger **Plot Route** in the right panel.
2. **Map Modes & Filters:** Open **Map Mode** on the left bar to filter by **Pilots' Federation**, **Allegiance**, **Economy**, **Star Type**, **User Data**, and more. Each button announces its live label and current filter value. Moving across the 3D map also announces hovered system cards when present.
3. **System Map:** Press `\` to inspect bodies and stations inside a system, and use `Tab` / `Shift+Tab` and `Left Alt + Up/Down Arrow` on the right information panel the same way. Press `Escape` or `` ` `` to return to the cockpit.

---

## 7. Learning Missions Step by Step (Recommended Order)

Inside any starter station, open **Starport Services** -> **Mission Board** and try these four mission types in order:

### Stage 1: Data Courier Missions (Best First Mission)
- Pick **Courier Job Available** missions between `Matet`, `Sharur`, and `Dromi`.
- They require **0 cargo space** and zero combat. Take 1–3 missions heading to the same station, jump there, dock, open **Mission Board** -> **Completed Missions**, and turn them in for credits.

### Stage 2: Source & Return / Commodity Missions
- Example: missions asking you to buy and deliver a commodity such as `Basic Medicines`.
- Find a station that sells the goods, as described under "Buying and Selling Goods" in Section 4. There, open **Commodities Market**, buy the required tons, check your hold in `4` Internal Panel -> **Inventory** -> **Cargo**, and fly back.
- Do not sell the goods in the market there. Open the **Mission Board** and press `Down Arrow` past "No completed missions" to **Mission Depot**. The board says "Mission Depot, 1" first when it opens and there is something to hand in. Press `Space`, choose the mission, and press `Space` again.
- You hear "Deliver Items, Items Delivering 0 / 2". Move to **Confirm**, raise the amount with `Right Arrow`, and press `Space`. The reward comes up right away. Press `Space` on it to complete the mission.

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
2. In **Orbital Cruise**, fly level using `Left Alt + P` (attitude, altitude, gravity) and `Left Alt + A` (horizon audio beacon) until the mod announces the spherical-geometry descent corridor below the horizon, then pitch down to the announced angle—the horizon beacon chimes once and fades to silence when you lock onto it, stays quiet through the healthy **Glide** band (`-46°` to `-12°`), and guards against pitching steeper than **-52°** (or shallower than **-7°** during Glide).
3. Follow the **Glide** callouts down to normal space, approach within 7.5 km, request docking in `1` Contacts, and let the Docking Computer land you on the surface pad.

### Finding Every Body in a System (Full Spectrum Scanner)

The Full Spectrum Scanner (FSS) finds the planets, belts, and signal sources of a system from where you are. The keys below are those of the `EliteAccessKeyboard` preset. Tuning and aiming guidance needs game build 4.5.0.2.

1. In supercruise, set the throttle to zero (`X`) and switch the HUD to Analysis mode (`Shift+M`). Open the scanner with `'` (apostrophe).
2. If this system has not been scanned yet, the mod reads the game's prompt for the discovery scan. Hold `Space` until you hear "Discovery scan complete" with the number of bodies.
3. The mod says what is left, for example "Left to find: 1 icy body, 12 asteroid clusters".
4. Tune with `D` (up) and `A` (down). Short tones rise and fall with the tuner, and the mod says the type you are on and how many are left.
5. The mod leads you to the nearest signal of that type, for example "Signal 1, icy body, 14 left, 23 up". Turn with `J` (left), `L` (right), `I` (up), and `K` (down). The beacon ticks come from the signal's direction. The mod says the direction again when you stop turning, in tenths of a degree when you are close.
6. At "Centred", you also hear "matches", or whether to tune higher or lower. When it matches, press `E` to zoom in.
7. One zoom is often not enough. After "Zoomed in", the angles are larger, so center the signal again and press `E` again until the mod names what you found. If you hear "Adaptive zoom failed", center it more closely and try again. `Q` zooms out. "Outside the view, zoom out" means that the next signal is too far away to reach at this zoom.
8. Go on with the next signal. If you hear "5 more bodies not in the scanner's list yet", the game counts more bodies than it shows here. Small ones can show up only after you zoom in near them. In the wide view, "3 more here" means that other signals lie on top of this one.
9. Close the scanner with `Backspace`.

---

## 8. Emergencies, Recovery & Safe Habits

- **`PROX` & Obstacle Recovery:** If you hear `PROX` or your speed drops to `0` while throttle is up, stop forward thrust (`X`), reverse briefly, turn away using the obstacle avoidance callout, and then fly forward again.
- **Interdiction:** If an NPC interdicts you in Supercruise, either follow the automatic 3D escape-vector beacon or cut throttle to **0% (`X`)** to submit (giving a much shorter FSD cooldown), put power pips into Systems and Engines, boost away, and jump (`Ctrl+J`) as soon as cooldown clears.
- **Space Combat & Survival:** Press `Left Alt + T` for your target and weapon/hardpoint/fire-group status, `Left Alt + H` for shields/hull/heat, `Left Alt + E` for hostile ship count, bearing, and distance, and `Left Alt + B` for nearby stars/bodies and 3D radar contacts (heat, oxygen, and interdiction alerts speak automatically). During normal-space ship combat, the manual audio crosshair automatically guides your aim with two-note stereo elevation cues and a steady lock-on tone when your target is in the firing cone.
- **Ship Destruction (Insurance / Redeploy):** If your ship is destroyed, the mod reads the full Insurance / Redeploy screen—review your rebuy cost and choose **Redeploy** to respawn at your last station with your insured ship.
- **Exiting Cleanly:** Press `Escape` -> **Exit to Main Menu** (or **Exit to Desktop**). Closing the accessibility launcher (`Alt+F4`) always leaves Elite Dangerous running safely.
