# EliteDangerousAccess — Known Issues & Current Limitations

> **Language / 언어:** English (default) | [한국어 (KNOWN-ISSUES-kr.md)](KNOWN-ISSUES-kr.md)  
> **Related Docs:** [README](../README.md) | [Roadmap](ROADMAP.md) | [Player Tutorial](../tutorial.md)  
> **Last Updated:** 2026-12-17 (KST)

This page lists what is not supported yet, what happens right after an Elite Dangerous game update, and practical workarounds while playing.

---

## 1. Gameplay Limitations

1. **Odyssey On-Foot Gameplay Is Not Included Yet:**
   - On-foot navigation and suit HUD support are still in development separately.
   - **What to do:** If your account owns Odyssey, open the **Elite Launcher** tab inside the accessibility launcher, choose **Live `Elite Dangerous: Horizons`** (not `Legacy Horizons`) from the **Game Version** list, and press Play. If you ever launch into Odyssey on foot by mistake, the mod warns you immediately—exit to desktop and select **Elite Dangerous: Horizons** in the **Elite Launcher** tab (or under **VERSIONS** in Frontier Launcher).
2. **In-Game Training / Pilot Assessment Limitations:**
   - Elite Dangerous's built-in tutorial does not emit normal live flight and mission events, and its scripted rings and practice canisters do not appear as normal Contacts.
   - **What to do:** Skip Pilot Assessment / Training Simulations and start directly in **Solo Play** inside the starter systems (`Matet`, `Sharur`, `Dromi`), following the [Player Tutorial](../tutorial.md).
3. **Exterior Mail-Slot Manual Entry Is Not Implemented Yet:**
   - Manual docking guidance (`Left Alt + L`) helps line up with your **landing pad** once docking is granted (both inside stations and on exterior outposts or surface pads), but does not yet guide flying through an enclosed station's exterior mail slot.
   - **What to do:** Keep an **Advanced Docking Computer** and **Supercruise Assist** equipped for enclosed station runs.
4. **Gameplay Activities Still on the Roadmap:**
   - **Surface mapping (`DSS`)**, **SRV surface driving**, **asteroid mining & refining**, **GalNet news**, and **Powerplay 2.0** screens are planned on the [Roadmap](ROADMAP.md) and are not playable yet. For the `FSS`, the mod guides you from the discovery scan to every signal; see "Finding Every Body in a System" in the [Player Tutorial](../tutorial.md). Tuning and aiming guidance works only on game build 4.5.0.2. On other builds you still hear the discovery scan's counts, each identified body and its signals. So far it has been used with the keyboard in two systems, to find asteroid clusters, icy bodies and signal sources, so other body types are less tested. Small bodies can be missing from the scanner's list until you zoom in near them; the mod says how many are missing. There is no guidance for the `DSS` yet.
5. **Space Combat Refinement In Progress:**
   - Manual audio aiming is playable and verified in single-target combat, while large multi-ship live-galaxy engagements, subsystem targeting workflows, and rarer tactical edge cases are still being refined.
6. **Open-Terrain Planetary Landings:**
   - Approaching and landing at **planetary surface starports** (`Orbital Cruise` -> `Glide` -> `Docking Computer`) works reliably, while manual landings on rough open terrain away from ports still need further tuning.

---

## 2. Game Updates & Practical Notes

1. **Right After a Frontier Game Update (Patch Day):**
   - Whenever Frontier releases a new Elite Dangerous update, menu reading and 3D audio cues automatically pause until the mod is updated for the new game version—this ensures you never hear incorrect labels or directions.
   - Basic ship status, fuel, docking, and mission event announcements continue working right away even before a patch update is released.
   - When the game starts on a build the mod does not fully support yet, the mod says once which memory-reading features are off and which still work, for example: "This game build is not fully supported yet. Not available: menus and radar. Still working: docking pad guidance, collision warnings, and Journal and status announcements."
2. **Avoid `Alt + Tab` While Assigning a Key in Game Options:**
   - If you switch windows (`Alt + Tab`) while Elite Dangerous's key-binding prompt is waiting for a key, the game may temporarily bind `Alt`. Always press `Escape` to cancel or double-check the binding before choosing **Apply**.
3. **Occasional Unformatted Game Text:**
   - When a game update introduces brand-new mission or station wording, you might occasionally hear raw placeholder text (such as `$Token_Name;`) instead of the normal label. Nothing breaks—please report what screen you were on and what was spoken so it can be fixed.
4. **Supported Platform & Screen Reader:**
   - Currently built and tested for **Windows 10/11 (64-bit)** with **NVDA** on **Elite Dangerous Live**. Legacy 3.8, Linux/Proton, and other screen readers (JAWS / Narrator) are not officially supported yet.
5. **Mod Says Another Program Is Using Its Hotkeys:**
   - The mod uses `Ctrl + Alt + F9` through `F12`. If another program already holds `Ctrl + Alt + F12`, the emergency stop key, the mod names every taken key and does not start. If only `F9`, `F10` or `F11` is taken, the mod still starts. Those keys do not work, and after the normal start announcement the mod names them. Graphics driver helpers such as Intel graphics hotkeys are a common cause. Turn off that program or its hotkeys, then start the mod again.
6. **Planned Follow-Ups (`v1.0.0-beta.3`):**
   - **New Commander Wizard & Existing Commander Select:** The wizard now announces the current step ("Step 2 of 5"), reads each starting-package card and starting location, and reads the package details and the final licence summary once when you reach those steps. The existing Commander selection screen is not yet covered.
   - **HOTAS / Joystick & Non-Steam Launcher Open:** The keyboard preset keeps the axes and buttons you have set on a stick, throttle or gamepad, and Epic/Standalone installs are now auto-detected when the game/launcher is running or installed via standard Epic/Standalone paths. Full joystick/HOTAS input detection, single-slot analog axis labeling, and launching Epic/Standalone from scratch via the **Open Elite Launcher** button (instead of opening it via Epic/Frontier first) are planned for a follow-up update.
   - **Menu End-of-List Cues & Launcher Refresh UX:** Menu wrap-around / end-of-list indicators, a manual version-list refresh button in the **Elite Launcher** tab, and clearer in-system destination-lock and Supercruise Assist handoff cues are also queued for upcoming updates.

---

## 3. Reporting a Problem

If you run into silence, a wrong menu announcement, garbled text, slow response, or a confusing audio cue, please open a GitHub issue with:

1. Where you were in the game (menu, station service, Supercruise, combat, etc.).
2. What key or action you used.
3. What NVDA or the audio cues actually did (or failed to do).
