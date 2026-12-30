"""Typed immutable snapshot views and build pool descriptors for UIRootHub."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from native.core.frontier_tokens import clean_frontier_text
from native.core.pools import CobraComponentPoolSpec
from native.core.status import LiveStatusSnapshot


def _clean_ui_text(text: str) -> str:
    """Strip Frontier UI control bytes, unresolved/leaked localization tokens, and normalize whitespace."""
    return clean_frontier_text(text)


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


KNOWN_UI_COMPONENT_POOLS_BY_BUILD: dict[str, tuple[CobraComponentPoolSpec, ...]] = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': (
        CobraComponentPoolSpec('ExternalToolsDataStore', 0x5FACE40, vtable_rva=0x533AEF0),
        CobraComponentPoolSpec('CockpitPanelVisibilityManager', 0x5FB86C0, vtable_rva=0x5353B68),
        CobraComponentPoolSpec('CockpitGunsightComponent', 0x5FB8120, vtable_rva=0x5351798),
        CobraComponentPoolSpec('CockpitGunsightGlobal', 0x5FB7400, vtable_rva=0x535C688),
        CobraComponentPoolSpec('CockpitOrbitalHudComponent', 0x5FB8990, vtable_rva=0x5352858),
        CobraComponentPoolSpec('CockpitDataComponent', 0x5FA6E30, vtable_rva=0x5336728),
        CobraComponentPoolSpec('ExternalPanelMissionList', 0x5F89900, vtable_rva=0x525EB68),
        CobraComponentPoolSpec('CharacterMissionsComponent', 0x5F017E0, vtable_rva=0x525E2A8),
        CobraComponentPoolSpec('MissionManager', 0x5F46310, vtable_rva=0x525E6B8),
        CobraComponentPoolSpec('GalacticMarketComponent', 0x5F85B50, vtable_rva=0x52418E8),
        CobraComponentPoolSpec('MarketPriceDataCache', 0x5F85E30, vtable_rva=None),
        CobraComponentPoolSpec('StationComponent', 0x5FAB7C0, vtable_rva=0x5325670),
        CobraComponentPoolSpec('JournalLogging', 0x5F00850, vtable_rva=0x511F560),
        CobraComponentPoolSpec('PlayerFSSDataStore', 0x5F95D20, vtable_rva=None),
        CobraComponentPoolSpec('CargoBuckets', 0x5FA49D0, vtable_rva=0x530B728),
        CobraComponentPoolSpec('FuelManager', 0x5FD01E0, vtable_rva=0x550E778),
        CobraComponentPoolSpec('HeatManager', 0x5FD06A0, vtable_rva=0x550F2B8),
        CobraComponentPoolSpec('DockingComputer', 0x5F47EF0, vtable_rva=0x5165118),
        CobraComponentPoolSpec('CompassComponent', 0x5F6C6E0, vtable_rva=0x51F7140),
    ),
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': (
        CobraComponentPoolSpec('ExternalToolsDataStore', 0x60730D0, vtable_rva=0x53EDE80),
        CobraComponentPoolSpec('CockpitPanelVisibilityManager', 0x607F2B0, vtable_rva=0x5407580),
        CobraComponentPoolSpec('CockpitGunsightComponent', 0x607E950, vtable_rva=0x5404E28),
        CobraComponentPoolSpec('CockpitGunsightGlobal', 0x607DC30, vtable_rva=0x5410808),
        CobraComponentPoolSpec('CockpitOrbitalHudComponent', 0x607F1C0, vtable_rva=0x5405EE8),
        CobraComponentPoolSpec('CockpitDataComponent', 0x606D0C0, vtable_rva=0x53E9660),
        CobraComponentPoolSpec('ExternalPanelMissionList', 0x601FE20, vtable_rva=0x5310A20),
        CobraComponentPoolSpec('CharacterMissionsComponent', 0x5FC6E60, vtable_rva=0x530FEB0),
        CobraComponentPoolSpec('MissionManager', 0x600BEA0, vtable_rva=0x53102C0),
        CobraComponentPoolSpec('GalacticMarketComponent', 0x604BC50, vtable_rva=0x52F3228),
        CobraComponentPoolSpec('MarketPriceDataCache', 0x604BE30, vtable_rva=None),
        CobraComponentPoolSpec('StationComponent', 0x6071A50, vtable_rva=0x53D8090),
        CobraComponentPoolSpec('JournalLogging', 0x5FC5ED0, vtable_rva=0x51CE240),
        CobraComponentPoolSpec('PlayerFSSDataStore', 0x605BF10, vtable_rva=None),
        CobraComponentPoolSpec('CargoBuckets', 0x606AC40, vtable_rva=0x53BDF30),
        CobraComponentPoolSpec('FuelManager', 0x6096DF0, vtable_rva=0x55C5AC0),
        CobraComponentPoolSpec('HeatManager', 0x60972B0, vtable_rva=0x55C6600),
        CobraComponentPoolSpec('DockingComputer', 0x600DA80, vtable_rva=0x5215070),
        CobraComponentPoolSpec('CompassComponent', 0x6018910, vtable_rva=0x52A7B80),
    ),
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': (
        CobraComponentPoolSpec('ExternalToolsDataStore', 0x60730D0, vtable_rva=0x53EE0C0),
        CobraComponentPoolSpec('CockpitPanelVisibilityManager', 0x607F2B0, vtable_rva=0x54077D0),
        CobraComponentPoolSpec('CockpitGunsightComponent', 0x607E950, vtable_rva=0x5405078),
        CobraComponentPoolSpec('CockpitGunsightGlobal', 0x607DC30, vtable_rva=0x5410A58),
        CobraComponentPoolSpec('CockpitOrbitalHudComponent', 0x607F1C0, vtable_rva=0x5406138),
        CobraComponentPoolSpec('CockpitDataComponent', 0x606D0C0, vtable_rva=0x53E98A8),
        CobraComponentPoolSpec('ExternalPanelMissionList', 0x601FE20, vtable_rva=0x5310B28),
        CobraComponentPoolSpec('CharacterMissionsComponent', 0x5FC6E60, vtable_rva=0x530FFB8),
        CobraComponentPoolSpec('MissionManager', 0x600BEA0, vtable_rva=0x53103C8),
        CobraComponentPoolSpec('GalacticMarketComponent', 0x604BC50, vtable_rva=0x52F3338),
        CobraComponentPoolSpec('MarketPriceDataCache', 0x604BE30, vtable_rva=None),
        CobraComponentPoolSpec('StationComponent', 0x6071A50, vtable_rva=0x53D82C0),
        CobraComponentPoolSpec('JournalLogging', 0x5FC5ED0, vtable_rva=0x51CE290),
        CobraComponentPoolSpec('PlayerFSSDataStore', 0x605BF10, vtable_rva=None),
        CobraComponentPoolSpec('CargoBuckets', 0x606AC40, vtable_rva=0x53BE0A0),
        CobraComponentPoolSpec('FuelManager', 0x6096DF0, vtable_rva=0x55C5D10),
        CobraComponentPoolSpec('HeatManager', 0x60972B0, vtable_rva=0x55C6850),
        CobraComponentPoolSpec('DockingComputer', 0x600DA80, vtable_rva=0x5215120),
        CobraComponentPoolSpec('CompassComponent', 0x6018910, vtable_rva=0x52A7C80),
    ),
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': (
        CobraComponentPoolSpec('ExternalToolsDataStore', 0x60730E0, vtable_rva=0x53EE170),
        CobraComponentPoolSpec('CockpitPanelVisibilityManager', 0x607F2C0, vtable_rva=0x5407870),
        CobraComponentPoolSpec('CockpitGunsightComponent', 0x607E960, vtable_rva=0x5405118),
        CobraComponentPoolSpec('CockpitGunsightGlobal', 0x607DC40, vtable_rva=0x5410AF8),
        CobraComponentPoolSpec('CockpitOrbitalHudComponent', 0x607F1D0, vtable_rva=0x54061D8),
        CobraComponentPoolSpec('CockpitDataComponent', 0x606D0D0, vtable_rva=0x53E9958),
        CobraComponentPoolSpec('ExternalPanelMissionList', 0x601FE20, vtable_rva=0x5310B98),
        CobraComponentPoolSpec('CharacterMissionsComponent', 0x5FC6E60, vtable_rva=0x5310028),
        CobraComponentPoolSpec('MissionManager', 0x600BEA0, vtable_rva=0x5310438),
        CobraComponentPoolSpec('GalacticMarketComponent', 0x604BC60, vtable_rva=0x52F33A8),
        CobraComponentPoolSpec('MarketPriceDataCache', 0x604BE40, vtable_rva=None),
        CobraComponentPoolSpec('StationComponent', 0x6071A60, vtable_rva=0x53D8370),
        CobraComponentPoolSpec('JournalLogging', 0x5FC5ED0, vtable_rva=0x51CE320),
        CobraComponentPoolSpec('PlayerFSSDataStore', 0x605BF20, vtable_rva=None),
        CobraComponentPoolSpec('CargoBuckets', 0x606AC50, vtable_rva=0x53BE150),
        CobraComponentPoolSpec('FuelManager', 0x6096E00, vtable_rva=0x55C5D70),
        CobraComponentPoolSpec('HeatManager', 0x60972C0, vtable_rva=0x55C68B0),
        CobraComponentPoolSpec('DockingComputer', 0x600DA80, vtable_rva=0x52151A0),
        CobraComponentPoolSpec('CompassComponent', 0x6018910, vtable_rva=0x52A7CF0),
    ),
}


@dataclass(frozen=True)
class ScaleformRootGate:
    """O(1) UI readiness and modal state from Scaleform's shared root managers."""

    num_invalid_components: int = 0
    is_validating: bool = False
    focus_locked_globally: bool = False
    focus_locked_above: int = 0
    focused_class: str = ''
    popup_count: int = 0

    @property
    def is_settled(self) -> bool:
        return self.num_invalid_components == 0 and not self.is_validating

    @property
    def is_modal_locked(self) -> bool:
        return bool(self.focus_locked_globally or self.focus_locked_above != 0 or self.popup_count > 0)


@dataclass(frozen=True)
class GameStateRootView:
    """Typed view over ``/gameState`` DataStore flags."""

    is_online: bool = False
    is_supercruise: bool = False
    is_hyperspace: bool = False
    is_charging_fsd: bool = False
    is_srv: bool = False
    is_fighter: bool = False
    is_multicrew: bool = False
    is_fss: bool = False
    is_shuttle: bool = False
    is_training: bool = False
    is_cqc: bool = False
    platform: str = ''
    has_carrier_access: bool = False
    is_carrier_owner: bool = False
    has_squadron_carrier_access: bool = False
    is_tutorial_flow: bool = False
    is_operation_disabled: bool = False
    has_operations_access: bool = False
    toggled_binding: bool = False


@dataclass(frozen=True)
class PlayerDataRootView:
    """Typed view over ``/PlayerData`` DataStore context."""

    commander_name: str = ''
    balance_text: str = ''
    arx_value: int = 0
    total_merits_text: str = ''


@dataclass(frozen=True)
class MissionCategoryCountView:
    """One category row inside ``/MissionBoard/Missions``."""

    category_id: int
    sort_field: int
    title: str
    current_available: int
    max_available: int
    selectable: bool


@dataclass(frozen=True)
class MissionListEntryView:
    """One selectable mission row inside ``/MissionBoard/MissionList``."""

    mission_id: int
    title: str
    destination: str = ''
    faction: str = ''
    reward_text: str = ''
    selectable: bool = True
    completed: bool = False
    is_illegal: bool = False


@dataclass(frozen=True)
class MissionRewardView:
    """One reward package inside ``/MissionBoard/MissionInformation/Rewards``."""

    reward_id: int
    label: str
    amount_text: str = ''
    reward_type: int = 0
    reputation: int = 0
    selectable: bool = True


@dataclass(frozen=True)
class MissionDetailView:
    """Depth 3-5 mission details inside ``/MissionBoard/MissionInformation``."""

    title: str
    mission_type: str = ''
    objectives: tuple[str, ...] = ()
    rewards: tuple[MissionRewardView, ...] = ()
    location_text: str = ''
    requirements_text: str = ''
    passenger_text: str = ''


@dataclass(frozen=True)
class CompleteMissionView:
    """Active turn-in mission summary inside ``/MissionBoard/CompleteMission``."""

    title: str
    selectable: bool = False
    completed: bool = False
    reward_summary: tuple[str, ...] = ()


@dataclass(frozen=True)
class AftermathView:
    """Post-completion aftermath inside ``/MissionBoard/Aftermath``."""

    faction_relationship: int = 0
    contact_summary: str = ''


@dataclass(frozen=True)
class CommunityGoalView:
    """Community goal summary inside ``/MissionBoard/CommunityGoalInformation``."""

    title: str
    location: str = ''
    progress: str = ''
    objectives: tuple[str, ...] = ()


@dataclass(frozen=True)
class MissionBoardRootView:
    """Typed view over ``/MissionBoard`` DataStore context (Depth 2-5)."""

    commander_name: str
    credits_text: str
    missions_progress: str
    cargo_capacity: str
    jump_range_text: str
    status: str
    depot_available: int
    complete_available: int
    categories: tuple[MissionCategoryCountView, ...]
    mission_list: tuple[MissionListEntryView, ...] = ()
    selected_detail: MissionDetailView | None = None
    complete_mission: CompleteMissionView | None = None
    aftermath: AftermathView | None = None
    community_goals: tuple[CommunityGoalView, ...] = ()


@dataclass(frozen=True)
class RolePanelRootView:
    """Typed view over ``/RolePanelDataStore`` context (Depth 2-3)."""

    ship_model: str
    ship_manufacturer: str
    ship_name: str
    hull_pct: int | None
    shield_pct: int | None
    shield_status: int
    commander_name: str
    suit_name: str
    loadout_name: str
    crew_count: int
    has_fighter: bool
    has_srv: bool
    gunner_status: str
    multicrew: bool
    srv_names: tuple[str, ...] = ()
    fighter_names: tuple[str, ...] = ()
    crew_names: tuple[str, ...] = ()
    loadout_info: str = ''


@dataclass(frozen=True)
class AudioPlayerRootView:
    """Typed view over ``/audioPlayer`` DataStore context (GalNet / Codex audio)."""

    title: str
    state: int
    position: float
    duration: float
    playlist_count: int = 0
    playlist_titles: tuple[str, ...] = ()

    @property
    def is_playing(self) -> bool:
        return self.state == 1

    @property
    def is_paused(self) -> bool:
        return self.state == 2


@dataclass(frozen=True)
class OutfittingGroupView:
    group_id: int
    display_index: int
    label: str
    description: str
    stored_count: int
    credits_available_count: int
    arx_available_count: int
    enabled: bool
    visible: bool
    has_modified_items: bool


@dataclass(frozen=True)
class OutfittingCategoryView:
    category_id: int
    group_id: int
    label: str
    available_count: int = 0
    stored_count: int = 0
    enabled: bool = True


@dataclass(frozen=True)
class OutfittingSlotView:
    slot_id: str
    label: str
    module_name: str
    module_size: int = 0
    module_class: str = ''
    is_empty: bool = False
    is_modified: bool = False
    is_hot: bool = False
    slot_size: int = 0
    slot_index: int = -1
    group_id: int = 0
    enabled: bool = True
    disabled_text: str = ''

    @property
    def module_display(self) -> str:
        name = _clean_ui_text(self.module_name)
        if not name:
            return ''
        cls = _clean_ui_text(self.module_class)
        if self.module_size > 0 and cls:
            prefix = f'{self.module_size}{cls}'
            if not name.upper().startswith(prefix.upper() + ' '):
                return f'{prefix} {name}'
        return name


@dataclass(frozen=True)
class OutfittingStatView:
    name: str
    value_text: str
    unit_text: str = ''


@dataclass(frozen=True)
class OutfittingComparisonStatView:
    name: str
    current_text: str = ''
    proposed_text: str = ''
    delta_text: str = ''
    improved: bool | None = None


@dataclass(frozen=True)
class OutfittingItemView:
    item_id: int
    category_id: int
    group_id: int
    name: str
    module_size: int
    module_class: str
    base_price: int
    mass: float | None
    available_slot_count: int
    empty_slot_count: int
    is_equipped: bool
    is_stored: bool
    is_hot: bool
    is_modified: bool
    purchase_disallowed_reason: str
    compatible: bool


@dataclass(frozen=True)
class OutfittingRootView:
    ship_name: str
    credits_balance: int
    insurance_cost: int
    stored_modules_count: int
    max_stored_modules: int
    ship_is_hot: bool
    invalid_slot_reason: str
    groups: tuple[OutfittingGroupView, ...]
    items_by_category: dict[int, tuple[OutfittingItemView, ...]]
    categories: tuple[OutfittingCategoryView, ...] = ()
    item_slots: tuple[OutfittingSlotView, ...] = ()
    loadout_stats: tuple[OutfittingStatView, ...] = ()
    comparison_stats: tuple[OutfittingComparisonStatView, ...] = ()


@dataclass(frozen=True)
class StationMenuRootView:
    """Typed view over Station Services DataStore (``StationMenu2App``, Depth 2-3)."""

    station_name: str = ''
    faction_name: str = ''
    allegiance: str = ''
    status_text: str = ''
    services_available: tuple[str, ...] = ()
    services_unavailable: tuple[str, ...] = ()
    news_headlines: tuple[str, ...] = ()
    material_transfer_count: int = 0


@dataclass(frozen=True)
class ExternalPanelRootView:
    """Typed view over Left External Panel DataStore (``/CockpitExternal``, Depth 2-4)."""

    active_mission_count: int = 0
    mission_titles: tuple[str, ...] = ()
    selected_mission_title: str = ''
    selected_objectives: tuple[str, ...] = ()
    selected_rewards: tuple[str, ...] = ()
    selected_depot_text: str = ''
    voucher_summary: str = ''
    conflict_summary: str = ''
    motherlode_detonation_s: float | None = None


FACTION_STATE_TOKENS_BY_ENUM: tuple[str, ...] = (
    '$FactionState_None;',
    '$FactionState_Boom;',
    '$FactionState_Bust;',
    '$FactionState_CivilUnrest;',
    '$FactionState_CivilWar;',
    '$FactionState_Famine;',
    '$FactionState_Outbreak;',
    '$FactionState_Expansion;',
    '$FactionState_War;',
    '$FactionState_Lockdown;',
    '$FactionState_Election;',
    '$FactionState_Retreat;',
    '$FactionState_Investment;',
    '$FactionState_Infested;',
    '$FactionState_Unknown;',
    '$FactionState_Incursion;',
    '$FactionState_InfestedCured;',
    '$FactionState_CivilLiberty;',
    '$FactionState_PirateAttack;',
    '$FactionState_InfrastructureFailure;',
    '$FactionState_PublicHoliday;',
    '$FactionState_NaturalDisaster;',
    '$FactionState_Aid;',
    '$FactionState_Colonisation;',
    '$FactionState_Drought;',
    '$FactionState_Revolution;',
    '$FactionState_ColdWar;',
    '$FactionState_TechnologicalLeap;',
    '$FactionState_TradeWar;',
    '$FactionState_Terrorism;',
    '$FactionState_HistoricEvent;',
    '$FactionState_IncursionPending;',
    '$FactionState_Blight;',
    '$FactionState_Thargoid_Probing;',
    '$FactionState_Thargoid_Harvest;',
    '$FactionState_Thargoid_Controlled;',
    '$FactionState_Thargoid_Stronghold;',
    '$FactionState_Thargoid_Recovery;',
)

POWERPLAY_SYSTEM_STATE_TOKENS_BY_ENUM: dict[int, str] = {
    1: '$PP2_Hub_SystemState_Unoccupied;',
    3: '$PP2_Hub_SystemState_Exploited;',
    5: '$PP2_Hub_SystemState_Fortified;',
    6: '$PP2_Hub_SystemState_Stronghold;',
    7: '$PP2_Hub_SystemState_Contested;',
}


@dataclass(frozen=True)
class MapPowerplayInfoView:
    """Labeled view of ``SelectedSystemDetails.Powerplay.PowerplayInfo``."""

    power_name: str = ''
    opposing_power_name: str = ''
    state_name: str = ''
    state_description: str = ''
    control_points: int | None = None
    opposing_control_points: int | None = None
    fortification_value: int | None = None
    undermining_value: int | None = None
    territory_defence: str = ''
    frontline_defence: str = ''
    last_update_label: str = ''


@dataclass(frozen=True)
class MapUIRootView:
    """Typed view over Galaxy/System Map DataStore (``MapUIApp``, Depth 2-4)."""

    is_system_map: bool = False
    selected_system_name: str = ''
    selected_body_name: str = ''
    route_jumps: int | None = None
    route_destination: str = ''
    political_summary: str = ''
    astronomical_summary: str = ''
    market_count: int = 0
    stored_ships_count: int = 0
    missions_count: int = 0
    powerplay_summary: str = ''
    distance_label: str = ''
    description: str = ''
    political_details: tuple[str, ...] = ()
    astronomical_details: tuple[str, ...] = ()
    powerplay_details: tuple[str, ...] = ()
    powerplay_info: MapPowerplayInfoView | None = None


@dataclass(frozen=True)
class CodexRootView:
    """Typed view over Codex DataStore (``CodexApp``, Depth 2-3)."""

    active_section: str = ''
    article_title: str = ''
    article_summary: str = ''
    stats_summary: str = ''
    regions_count: int = 0


@dataclass(frozen=True)
class MainMenuRootView:
    """Typed view over Main Menu DataStore (``MainMenuApp``, Depth 2-3)."""

    server_broadcast: str = ''
    continue_modes: tuple[str, ...] = ()
    private_groups_count: int = 0
    training_count: int = 0


@dataclass(frozen=True)
class PowerplayRootView:
    """Typed view over ``/Powerplay`` DataStore (lazy-decoded Depth 2-6 summary)."""

    player_power: str = ''
    player_rank: str = ''
    player_merits: str = ''
    power_count: int = 0
    power_names: tuple[str, ...] = ()
    assignments_count: int = 0
    cycle_end: str = ''


@dataclass(frozen=True)
class HumanoidDialogueOptionView:
    """One dialogue choice row inside ``/HumanoidDialogue``."""

    index: int
    label: str
    selectable: bool = True
    mission: str = ''
    reward: str = ''


@dataclass(frozen=True)
class HumanoidDialogueRootView:
    """Typed view over ``/HumanoidDialogue`` DataStore context."""

    subtitle: str = ''
    options: tuple[HumanoidDialogueOptionView, ...] = ()


@dataclass(frozen=True)
class HumanoidHudRootView:
    """Bounded typed view over ``/HumanoidHUDDataStore`` safe subpaths (Compass, ToolStatus, CommanderData)."""

    heading_deg: float | None = None
    current_body_name: str = ''
    current_system_name: str = ''
    temperature_k: float | None = None
    is_non_combat_environment: bool | None = None
    ship_distance_m: float | None = None
    ship_heading_deg: float | None = None
    tool_progress: float | None = None
    tool_progress_text: str = ''
    suit_name: str = ''
    suit_type: str = ''
    suit_grade: int | None = None
    loadout_name: str = ''


@dataclass(frozen=True)
class UIRootSnapshot:
    status: LiveStatusSnapshot | None
    active_contexts: tuple[str, ...]
    game_state: dict[str, Any]
    gate: ScaleformRootGate
    outfitting: OutfittingRootView | None = None
    game_state_view: GameStateRootView | None = None
    player_data: PlayerDataRootView | None = None
    mission_board: MissionBoardRootView | None = None
    role_panel: RolePanelRootView | None = None
    audio_player: AudioPlayerRootView | None = None
    active_components: tuple[str, ...] = ()
    station_menu: StationMenuRootView | None = None
    external_panel: ExternalPanelRootView | None = None
    map_ui: MapUIRootView | None = None
    codex: CodexRootView | None = None
    main_menu: MainMenuRootView | None = None
    powerplay: PowerplayRootView | None = None
    humanoid_hud: HumanoidHudRootView | None = None
    humanoid_dialogue: HumanoidDialogueRootView | None = None
    extra_contexts: dict[str, dict[str, Any]] | None = None

    @property
    def best_ship_model(self) -> str:
        """Best verified ship model name available directly from RAM without LoadGame."""
        if self.outfitting is not None and self.outfitting.ship_name:
            return self.outfitting.ship_name
        if self.role_panel is not None:
            if self.role_panel.ship_model and self.role_panel.ship_name:
                return f'{self.role_panel.ship_model} / {self.role_panel.ship_name}'
            if self.role_panel.ship_model:
                return self.role_panel.ship_model
            if self.role_panel.ship_name:
                return self.role_panel.ship_name
        return ''

    @property
    def best_commander_name(self) -> str:
        """Best verified commander name from direct-memory DataStore contexts."""
        if self.player_data is not None and self.player_data.commander_name:
            return self.player_data.commander_name
        if self.mission_board is not None and self.mission_board.commander_name:
            return self.mission_board.commander_name
        if self.role_panel is not None and self.role_panel.commander_name:
            return self.role_panel.commander_name
        return ''

    @property
    def best_balance(self) -> int | None:
        if self.status is not None and self.status.balance >= 0:
            return self.status.balance
        if self.outfitting is not None and self.outfitting.credits_balance >= 0:
            return self.outfitting.credits_balance
        return None
