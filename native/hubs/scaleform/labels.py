"""Native in-game Scaleform root priority, section, popup, control, and icon label maps."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
import re
from types import MappingProxyType

from native.hubs.scaleform._i18n import _pick


def _short_class_name(qualified: str | None) -> str:
    if not isinstance(qualified, str) or not qualified:
        return ''
    return qualified.rsplit('::', 1)[-1]


class _LocalizedLabelMap(Mapping[str, str]):
    """Read-only string mapping resolving bilingual (ko, en) pairs dynamically at lookup time."""

    def __init__(self, specs: dict[str, tuple[str, str]]) -> None:
        self._specs = specs

    def __getitem__(self, key: str) -> str:
        ko, en = self._specs[key]
        return _pick(ko, en)

    def __iter__(self) -> Iterator[str]:
        return iter(self._specs)

    def __len__(self) -> int:
        return len(self._specs)

    def __contains__(self, key: object) -> bool:
        return key in self._specs


GUI_FOCUS_TO_ROOT: Mapping[int, tuple[str, str]] = MappingProxyType({
    1: ('CockpitInternalPanelApp', 'Internal Panel'),
    2: ('CockpitExternalPanelApp', 'External Panel'),
    3: ('ChatWindowApp', 'Comms Panel'),
    4: ('RolePanel3App', 'Role Panel'),
    5: ('StationMenu2App', 'Starport Services'),
    6: ('MapUIApp', 'Galaxy Map'),
    7: ('MapUIApp', 'System Map'),
    8: ('MapUIApp', 'Orrery'),
    11: ('CodexApp', 'Codex'),
})

ROOT_PRIORITY: Mapping[str, tuple[int, str, str]] = MappingProxyType({
    'DialogBoxApp': (0, 'dialog', 'Dialog'),
    'AccountLinkingApp': (1, 'dialog_overlay', 'Account Linking'),
    'AccountLinkingScreenApp': (1, 'dialog_overlay', 'Account Linking'),
    'HelpPopupApp': (1, 'dialog_overlay', 'Help Popup'),
    'LandingPopupApp': (1, 'dialog_overlay', 'Notice'),
    'MainMenuApp': (1, 'main_menu', 'Main Menu'),
    'NewCommanderScreen2App': (2, 'commander_creation', 'New Commander'),
    'NewCommanderScreenApp': (2, 'commander_creation', 'New Commander'),
    'NewCommanderApp': (2, 'commander_creation', 'New Commander'),
    'NewCommander2App': (2, 'commander_creation', 'New Commander'),
    'AvatarEditorScreenApp': (2, 'avatar_editor', 'Holo-Me'),
    'AvatarEditorApp': (2, 'avatar_editor', 'Holo-Me'),
    'CommanderCreatorApp': (2, 'avatar_editor', 'Holo-Me'),
    'HumanoidEditorApp': (2, 'avatar_editor', 'Holo-Me'),
    'LocalisationOptionsScreenApp': (2, 'options', 'Language Options'),
    'InitialInteractiveScreenApp': (2, 'menu', 'Start Screen'),
    'BasicMenuApp': (2, 'menu', 'Menu'),
    'OptionScreen2App': (2, 'options', 'Options'),
    'MapUIApp': (2, 'map_ui', 'Map'),
    'MissionBoardApp': (2, 'station_service', 'Mission Board'),
    'TradeCargoMenu2App': (2, 'station_service', 'Commodities Market'),
    'ShipShop2App': (2, 'station_service', 'Shipyard'),
    'Outfitting3App': (2, 'station_service', 'Outfitting'),
    'StationContactApp': (2, 'station_service', 'Station Facilities'),
    'LiveryApp': (2, 'station_service', 'Livery'),
    'CodexApp': (2, 'codex', 'Codex'),
    'NewsApp': (2, 'overlay_panel', 'GalNet News'),
    'PowerplayPledgeApp': (2, 'overlay_panel', 'Powerplay'),
    'Squadrons2App': (2, 'overlay_panel', 'Squadrons'),
    'CommanderLogApp': (2, 'overlay_panel', 'Commander Log'),
    'SessionReportApp': (2, 'dialog_overlay', 'Session Report'),
    'DeathInsuranceMenu2App': (2, 'insurance_menu', 'Rebuy'),
    'HumanoidBoardingPanelApp': (2, 'humanoid_ui', 'Boarding'),
    'HumanoidDialogueApp': (2, 'humanoid_ui', 'Dialogue'),
    'HumanoidMissionGiverApp': (2, 'humanoid_ui', 'Mission Giver'),
    'HumanoidServiceGiverApp': (2, 'humanoid_ui', 'Concourse Service'),
    'HumanoidConflictFactionPickerApp': (2, 'humanoid_ui', 'Frontline Solutions'),
    'HumanoidConflictAftermathApp': (2, 'humanoid_ui', 'Conflict Summary'),
    'HumanoidAccessApp': (3, 'humanoid_ui', 'Access Panel'),
    'HumanoidContactsApp': (3, 'humanoid_ui', 'Contacts'),
    'HumanoidTransactionsApp': (3, 'humanoid_ui', 'Transactions'),
    'HumanoidDataApp': (3, 'humanoid_ui', 'Data'),
    'HumanoidSummaryApp': (3, 'humanoid_ui', 'Summary'),
    'HumanoidCommsApp': (3, 'humanoid_ui', 'Comms'),
    'StationMenu2App': (3, 'station_service', 'Starport Services'),
    'CockpitInternalPanelApp': (3, 'cockpit_panel', 'Internal Panel'),
    'CockpitExternalPanelApp': (3, 'cockpit_panel', 'External Panel'),
    'ChatWindowApp': (3, 'cockpit_panel', 'Comms Panel'),
    'ChatWindow2App': (3, 'chat_overlay', 'Chat Window'),
    'RolePanel3App': (3, 'cockpit_panel', 'Role Panel'),
    'Elite4CockpitServicesPanelApp': (4, 'station_menu', 'Station Menu'),
    'HumanoidHUDApp': (4, 'humanoid_hud_overlay', 'Insight Hub'),
})

# Verified non-interactive HUD, background, loading, and ambient overlays from harvested ABCs.
# Excluded from the fail-closed generic interactive root fallback so ambient flight HUDs never steal focus.
NON_UI_HUD_APPS: frozenset[str] = frozenset({
    'CockpitGaugePanelApp',
    'CockpitInfoPanelApp',
    'CockpitHUDRingApp',
    'CockpitWingPanelApp',
    'CockpitFuelScoopGaugeApp',
    'CockpitAnimationApp',
    'CockpitProvingGroundsScoreApp',
    'TargetSightsApp',
    'OrbitalHudApp',
    'InterdictionApp',
    'NotificationsApp',
    'HeadlockedTextApp',
    'TextDisplayApp',
    'VignetteApp',
    'LoadingSpinnerApp',
    'MapUILoadingApp',
    'GalaxyMapLabelsApp',
    'MainMenuIntroApp',
    'VoiceChatPanelApp',
    'TutorialApp',
    'LoadingScreenHintsApp',
    'FssHUDApp',
    'SaaHUDApp',
    'BasicLoadingScreenApp',
    'MenuBackgroundApp',
    'MouseCursorApp',
    'AnimationSandboxApp',
    'TutorialIntroApp',
    'GunnerHUDApp',
    'TurretHUDApp',
    'CockpitMiningRigApp',
    'HumanoidsTerminalStandByScreenApp',
    'ProvingGroundsIntroApp',
    'ProvingGroundsLoadingScreenApp',
    'ProvingGroundsSplashApp',
    'HumanoidMarkersApp',
    'HumanoidARApp',
    'HumanoidSubtitlesApp',
    'HumanoidWarningBoxApp',
})

_FRONTEND_SECONDARY_KINDS: frozenset[str] = frozenset({
    'commander_creation',
    'avatar_editor',
    'dialog',
    'dialog_overlay',
    'main_menu',
    'options',
    'menu',
})


def _humanize_app_name(cls: str | None) -> str:
    """Convert an unknown Scaleform *App class name into a clean screen label."""
    short = _short_class_name(cls) if cls else ''
    if not short:
        return _pick('화면', 'Screen')
    stem = re.sub(r'(?:Screen\d*|App)$', '', short)
    stem = re.sub(r'(?:Screen\d*|App)$', '', stem)
    stem = re.sub(r'\d+$', '', stem).strip('_')
    if not stem:
        stem = short
    spaced = re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', stem)
    spaced = re.sub(r'(?<=[A-Z])(?=[A-Z][a-z])', ' ', spaced)
    spaced = spaced.replace('_', ' ').strip()
    return spaced or short


SECTION_LABELS: Mapping[str, str] = MappingProxyType({
    # External panel (GuiFocus=2)
    'locationPanel': 'Navigation',
    'LocationPanelNew': 'Navigation',
    'missionPanel': 'Transactions',
    'MissionPanel': 'Transactions',
    'MissionManagementNew': 'Transactions',
    'targetListPanel': 'Contacts',
    'TargetListPanel': 'Contacts',
    'targetPanel': 'Target',
    'TargetPanel': 'Target',
    'summaryPanel': 'Summary',
    'SummaryPanel': 'Summary',
    'apexPanel': 'Apex',
    'jumpingPanel': 'Jumping',
    # Internal panel (GuiFocus=1)
    'homePanel': 'Home',
    'HomePanel': 'Home',
    'moduleManagementPanel': 'Modules',
    'ModuleManagementPanel': 'Modules',
    'fireGroupManagementPanel': 'Fire Groups',
    'FireGroupManagementPanel': 'Fire Groups',
    'shipPanel': 'Ship',
    'ShipPanel': 'Ship',
    'cargoPanel': 'Inventory',
    'CargoPanel': 'Inventory',
    'backpackPanel': 'Storage',
    'BackpackPanel': 'Storage',
    'statusPanel': 'Status',
    'StatusPanel': 'Status',
    'audioPanel': 'Audio',
    'AudioPanel': 'Audio',
    # Comms panel (GuiFocus=3, ChatWindowApp)
    'textChatPanel': 'Chat',
    'TextChatPanel': 'Chat',
    'inboxPanel': 'Inbox',
    'InboxPanelShim': 'Inbox',
    'groupPanel': 'Social',
    'GroupMatchesPanelShim': 'Social',
    'historyPanel': 'History',
    'HistoryPanelShim': 'History',
    'squadronsPanel': 'Squadrons',
    'SquadronsPanelShim': 'Squadrons',
    # Role panel (GuiFocus=4, RolePanel3App)
    'helmPanel': 'Helm',
    'srvPanel': 'SRV',
    'fighterPanel': 'Fighter',
    'crewPanel': 'Crew',
    'infoPanel': 'Info',
    'ordersPanel': 'Orders',
    'turretsPanel': 'Turrets',
    'rigsPanel': 'Rigs',
    'loadoutPanel': 'Loadout',
    'loadoutDetailsPanel': 'Loadout Details',
    'tabbedContentPanel': 'Role',
    'TabbedContentPanel': 'Role',
    # Galaxy / System Map (GuiFocus=6/7/8, MapUIApp)
    'leftHandPanel': 'Left panel',
    'LeftHandPanel': 'Left panel',
    'rightHandPanel': 'Right panel',
    'RightHandPanel': 'Right panel',
    'gmNameSearchComponent': 'System search',
    'GMNameSearchComponent': 'System search',
    # Starport services sub-layouts (StationContactApp / MissionBoardApp / StationMenu2App)
    'CartographicsHomeLayout': 'Universal Cartographics',
    'CartographicsSystemLayout': 'Universal Cartographics',
    'CartographicsAftermathLayout': 'Exploration Report',
    'AdvancedMaintenanceLayout': 'Advanced Maintenance',
    'ShipRepairPanel': 'Ship Repair',
    'RefuelPanel': 'Refuel',
    'RepairAndRestockComponentsPanel': 'Repair and Restock',
    'VehicleRestockPanel': 'Vehicle Restock',
    'AuthorityLayout': 'Authority Contact',
    'JurisdictionPanel': 'Jurisdiction',
    'SurrenderSubPanel': 'Hand Yourself In',
    'SearchAndRescuePanel': 'Search and Rescue',
    'NewsBoardLayout': 'Local News',
    'MissionDetailsPanel': 'Mission Details',
    'PassengerMissionDetailsPanel': 'Passenger Mission Details',
    'PassengerHubPanel': 'Passenger Lounge',
    'PassengerCabinSelectPanel': 'Cabin Selection',
    'MissionDepotPanel': 'Mission Depot',
    'missionDepotPanel': 'Mission Depot',
    'MissionRewardPanel': 'Mission Rewards',
    'missionRewardPanel': 'Mission Rewards',
    # LiveryApp & CodexApp screens
    'BrowseItemsScreen': 'Browse Livery',
    'browseItemsScreen': 'Browse Livery',
    'GalacticRegionsScreen': 'Galactic Regions',
    'ArticleScreen': 'Article',
    'DiscoveryArticleScreen': 'Discovery',
    'ArchiveScreen': 'Archive',
    # DeathInsuranceMenu2App panels
    'reportPanel': 'Report',
    'ReportPanel': 'Report',
    'choosePanel': 'Choose Ship',
    'ChoosePanel': 'Choose Ship',
    'financePanel': 'Finances',
    'FinancePanel': 'Finances',
    'modulePanel': 'Modules',
    'ModulePanel': 'Modules',
    'dashboard': 'Redeploy Summary',
    'Dashboard': 'Redeploy Summary',
    'spaceLegsDashboard': 'Redeploy Summary',
    'SpaceLegsDashboard': 'Redeploy Summary',
})

POPUP_LABELS: Mapping[str, str] = MappingProxyType({
    'InfoPopup': 'Details',
    'locationPopup': 'Location Details',
    'missionDetailPopup': 'Mission Details',
    'simpleMissionPopup': 'Mission Details',
    'conflictDetailPopup': 'Conflict Details',
    'biologyPopup': 'Biology Details',
    'assignmentPopup': 'Assignment Details',
    'apexPopup': 'Apex Details',
    'modulePopUp': 'Module Details',
    'cargoTransferPopup': 'Cargo Transfer',
    'CargoTransferPopup': 'Cargo Transfer',
    'CargoTransferSwitchPopup': 'Switch Transfer',
    'switchPopup': 'Switch Transfer',
    'CargoTransferFiltersPopup': 'Cargo Filters',
    'CargoTransferWarningPopup': 'Cargo Warning',
    'warningPopup': 'Warning',
    'ejectCargoPopup': 'Eject Cargo',
    'EjectCargoPopup': 'Eject Cargo',
    'Perks': 'Synthesis',
    'contactsPopup': 'Contacts',
    'StationContactPopup': 'Contacts',
    'BoardSelection': 'Board Selection',
    'boardSelection': 'Board Selection',
    'HUDPopup': 'Filters',
    'DialogPanelShim': 'Message Details',
    'deployPopup': 'Deploy',
    'dialogPanel': 'Dialog',
    'dialogBox': 'Dialog',
    'DialogBox': 'Dialog',
    'ConfirmPurchasePopup': 'Confirm Purchase',
    'confirmPurchasePopup': 'Confirm Purchase',
    'ChangeNamePopup': 'Change Name',
    'changeNamePopup': 'Change Name',
    'FiltersPopup': 'Filters',
    'filtersPopup': 'Filters',
    'CollectionPopup': 'Collection',
    'PassengerProfilePopup': 'Passenger Profile',
    'passengerProfilePopup': 'Passenger Profile',
    'AcceptMissionPopup': 'Accept Mission',
    'BuySellPopup': 'Buy or Sell',
    'buySellPopup': 'Buy or Sell',
    'CompareMarketPopup': 'Compare Markets',
    'compareMarketsPopup': 'Compare Markets',
    'ConfirmationPopup': 'Confirmation',
    'BasicPopup': 'Confirmation',
    'SaveExitPopup': 'Save and Exit',
    'CancelPopup': 'Cancel',
    'WarningPopup': 'Warning',
    'ShopItemPopup': 'Module Details',
    'EquippedItemPopup': 'Equipped Module',
    'StoreMultiplePopup': 'Store Multiple',
    'RedeployPopup': 'Confirm Redeploy',
    'redeployPopup': 'Confirm Redeploy',
    'SellShipPopup': 'Confirm Sell Ship',
    'sellPopUp': 'Confirm Sell Ship',
    'TransferCreditsPopup': 'Transfer Credits',
    'transferCreditsPopup': 'Transfer Credits',
    # MapUIApp popups
    'BookmarkAddPopup': 'Add Bookmark',
    'addPopup': 'Add Bookmark',
    'BookmarkManagementPopup': 'Manage Bookmarks',
    'bookmarkMangementPopup': 'Manage Bookmarks',
    'bookmarkManagementPopup': 'Manage Bookmarks',
    'ColonisationManagementPopup': 'Manage Colonies',
    'colonisationManagementPopup': 'Manage Colonies',
    'ConstructionPopup': 'Construction',
    'constructionPopup': 'Construction',
    'OperationsLoadingScreenPopup': 'Loading Operations',
    'operationsLoadingScreenPopup': 'Loading Operations',
    'InvitePopup': 'Invite',
    'invitePopup': 'Invite',
    'popup': 'Popup',
})

_AUDIO_CONTROL_FALLBACK_LABELS: Mapping[str, str] = MappingProxyType({
    'previousButton': 'Previous track',
    'playPauseButton': 'Play or pause',
    'nextButton': 'Next track',
    'playBtn': 'Play or pause',
    'prevBtn': 'Previous track',
    'nextBtn': 'Next track',
    'clearBtn': 'Clear playlist',
    'progressBar': 'Playback position',
})

CONTROL_FALLBACK_LABELS: Mapping[str, str] = MappingProxyType({
    'filtersbtn': 'Filters',
    'filterButton': 'Filters',
    'transferButton': 'Transfer',
    'clearbtn': 'Clear filters',
    'galaxyMapbtn': 'Galaxy Map',
    'systemMapbtn': 'System Map',
    'planetMapbtn': 'Planetary Map',
    'jumpingCancelButton': 'Cancel jump',
    **_AUDIO_CONTROL_FALLBACK_LABELS,
    'holomeButton': 'Holo-Me',
    '_back': 'Back',
})


def _control_fallback_label(
    control_name: str | None,
    *,
    root_class: str | None = None,
    section_name: str | None = None,
) -> str | None:
    if not control_name:
        return None
    if control_name in _AUDIO_CONTROL_FALLBACK_LABELS:
        if section_name in ('audioPanel', 'AudioPanel') or root_class in (None, 'CockpitInternalPanelApp'):
            return _AUDIO_CONTROL_FALLBACK_LABELS[control_name]
        return None
    return CONTROL_FALLBACK_LABELS.get(control_name)


ICON_CLASS_LABELS: Mapping[str, str] = MappingProxyType({
    # Cargo / Inventory sub-tabs (CargoPanel)
    'CargoIcon': 'Cargo',
    'RefineryIcon': 'Refinery',
    'MaterialsIcon': 'Materials',
    'DataIcon': 'Data',
    'SynthesisIcon': 'Synthesis',
    'PassengersIcon': 'Passengers',
    # Ship sub-tabs (ShipPanel)
    'FunctionsIcon': 'Ship Functions',
    'AutomatedIcon': 'Flight Assistance',
    'PilotIcon': 'Pilot Preferences',
    'StatsIcon': 'Ship Statistics',
    # Status sub-tabs (StatusPanel)
    'FactionsIcon': 'System Factions',
    'ReputationIcon': 'Reputation',
    'SessionLogIcon': 'Session Log',
    'FinanceIcon': 'Finance',
    'PermitsIcon': 'Permits',
    # Navigation sidebar icon buttons (LocationPanelNew)
    'FilterIcon': 'Filters',
    'GalaxyMapIcon': 'Galaxy Map',
    'SystemIcon': 'System Map',
    'PlanetMapIcon': 'Planetary Map',
    # Outfitting slot groups (Outfitting3App)
    'HardpointsIcon': 'Hardpoints',
    'UtilityMountsIcon': 'Utility Mounts',
    'CoreInternalIcon': 'Core Internal',
    'OptionalInternalIcon': 'Optional Internal',
    'StoredModulesIcon': 'Stored Modules',
    'LiveryIcon': 'Livery',
    'SuitLoadoutIcon': 'Suit Loadout',
    # Comms / Role panel icons (ChatWindowApp / RolePanel3App)
    'BinIcon': 'Delete',
    'RP_Fighter': 'Fighter',
    'RP_SRV': 'SRV',
    'RP_Helm': 'Helm',
    'RP_Crew': 'Crew',
    'RP_OnFoot': 'On Foot',
    'RP_Suit': 'Suit',
    'RP_Loadout': 'Loadout',
    # Station / Advanced Maintenance icons
    'ShipRepairIcon': 'Ship Repair',
    'RepairInternalsIcon': 'Repair Internals',
    'RepairExternalsIcon': 'Repair Externals',
    'RestockVehiclesIcon': 'Restock Vehicles',
    'RestockFightersIcon': 'Restock Fighters',
    'RestockLimpetsIcon': 'Restock Limpets',
    'RefuelIcon': 'Refuel',
    # Navigation / back aliases
    'Exit': 'Back',
    'ExitIcon': 'Back',
    'BackIcon': 'Back',
    'Back': 'Back',
})

_ICON_SIZE_SUFFIX_RE = re.compile(r'_\d+px$', re.IGNORECASE)
_GENERIC_IGNORED_ICON_NAMES = frozenset({
    'ButtonIcon', 'ClassRatingIcon', 'CategoryIconEmpty', 'ManufacturerIcon',
})


def _normalize_icon_label(icon_raw: str | None) -> str | None:
    if not isinstance(icon_raw, str) or not icon_raw.strip():
        return None
    short = icon_raw.strip().rsplit('.', 1)[-1].rsplit('::', 1)[-1]
    short = _ICON_SIZE_SUFFIX_RE.sub('', short)
    if not short:
        return None
    if short in ICON_CLASS_LABELS:
        return ICON_CLASS_LABELS[short]
    if short.endswith('Icon') and short not in _GENERIC_IGNORED_ICON_NAMES:
        stem = short[:-4]
        if stem in ICON_CLASS_LABELS:
            return ICON_CLASS_LABELS[stem]
        if stem:
            return re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', stem)
    return None


_INTERACTIVE_CLASS_HINTS = (
    'Button', 'Tab', 'Toggle', 'Checkbox', 'CheckBox', 'Radio',
    'Stepper', 'Slider', 'ComboBox', 'Input', 'Dropdown',
    'MenuItem', 'Renderer', 'ShipItem', 'ListItem', 'Category',
)
_INTERACTIVE_CLASS_ENDINGS = ('Item', 'Slot', 'Selector')


def _is_interactive_control_class(short_cls: str | None) -> bool:
    """Return True when an AS3 control class represents an interactive widget."""
    if not short_cls:
        return False
    return (
        any(hint in short_cls for hint in _INTERACTIVE_CLASS_HINTS)
        or short_cls.endswith(_INTERACTIVE_CLASS_ENDINGS)
    )

_CONTAINER_CLASS_HINTS = (
    'Content', 'App', 'Panel', 'Box', 'Container', 'List', 'Menu', 'Navigator',
    'Popup', 'PopUp', 'Dialog', 'Canvas', 'Stack', 'Group', 'Row', 'View', 'Screen', 'Page',
    'Pane', 'Home', 'Layout', 'Tab', 'Header', 'Section', 'Drawer', 'Modal',
    'Entry', 'Shim',
)
_ROW_CLASS_HINTS = ('Row', 'ItemRenderer')
_NON_INTERACTIVE_CHROME_HINTS = (
    'Heading', 'CommanderDetails', 'Logo', 'Background', 'Asset', 'Icon', 'Skin',
    'Spinner', 'Vignette', 'Decoration', 'Watermark', 'Divider', 'Separator',
    'PanelTab',
)
_FRONTIER_CONN_STATUS = "Can't connect to Frontier servers"
_STEPPER_CLASSES = frozenset({
    'NumericStepper',
    'HStepper',
    'LimpetStepper',
    'DSNumericStepper',
    'AdvancedStepper',
    'SearchMarketNumericStepper',
    'DataStepper',
    'LabelStepper',
    'DoubleLabelNumericStepper',
})
_SLIDER_CLASSES = frozenset({
    'SliderBase',
    'HSlider',
    'VSlider',
    'Slider',
    'SliderItemRenderer',
    'NavSlider',
    'SliderOption',
})
_LIST_CONTAINER_CLASSES = frozenset({
    'VMenu',
    'HMenu',
    'VList',
    'MapUIVList',
    'ScrollingList',
    'VerticleScrollingList',
    'HorizontalScrollingList',
    'List',
    'GridMenu',
    'TileList',
    'ScrollList',
})
_WIDGET_WRAPPER_REJECT_TOKENS = (
    'Button', 'Btn', 'Skin', 'Popup', 'PopUp', 'Panel', 'Dialog',
    'Container', 'List', 'Bar', 'Icon', 'Display', 'Background', 'Track', 'Thumb',
)
_LIST_CONTAINER_REJECT_TOKENS = (
    'Item', 'Renderer', 'Button', 'Btn', 'Skin', 'Row', 'Entry',
    'Panel', 'Bar', 'Header', 'Popup', 'PopUp', 'Dialog',
)


def _is_stepper_class(short_cls: str | None) -> bool:
    """Return True for known or novel Stepper value controls (rejecting wrapper buttons/skins)."""
    if not short_cls:
        return False
    if short_cls in _STEPPER_CLASSES:
        return True
    return 'Stepper' in short_cls and not any(tok in short_cls for tok in _WIDGET_WRAPPER_REJECT_TOKENS)


def _is_slider_class(short_cls: str | None) -> bool:
    """Return True for known or novel Slider value controls (rejecting wrapper buttons/skins)."""
    if not short_cls:
        return False
    if short_cls in _SLIDER_CLASSES:
        return True
    return 'Slider' in short_cls and not any(tok in short_cls for tok in _WIDGET_WRAPPER_REJECT_TOKENS)


def _is_list_container_class(short_cls: str | None) -> bool:
    """Return True for known or novel list containers (rejecting item renderers/panels/buttons)."""
    if not short_cls:
        return False
    if short_cls in _LIST_CONTAINER_CLASSES:
        return True
    return (
        not any(tok in short_cls for tok in _LIST_CONTAINER_REJECT_TOKENS)
        and short_cls.endswith(('ScrollingList', 'ScrollList', 'TileList', 'GridMenu'))
    )



# Spoken role for a focused control that has no readable text (never-silent fallback).
# Matched against the short AS3 class name in order; first hit wins.
_CONTROL_ROLE_RULES: tuple[tuple[tuple[str, ...], tuple[str, str]], ...] = (
    (('Slider',), ('슬라이더', 'Slider')),
    (('Stepper',), ('값 조절기', 'Stepper')),
    (('ComboBox', 'DropDown', 'Dropdown'), ('콤보상자', 'Combo box')),
    (('CheckBox', 'Checkbox', 'Toggle'), ('체크박스', 'Checkbox')),
    (('Tab',), ('탭', 'Tab')),
    (('Button', 'Btn'), ('버튼', 'Button')),
    (('Item', 'Row', 'Renderer'), ('목록 항목', 'List item')),
)


def _control_role_label(control_class: str | None) -> str:
    """Return a short bilingual role word for an unlabelled control ('Button', 'List item', ...)."""
    # Drop 'Table' first so TableRow reads as a list item, not as a 'Tab'.
    name = _short_class_name(control_class).replace('Table', '')
    for keys, (ko, en) in _CONTROL_ROLE_RULES:
        if any(k in name for k in keys):
            return _pick(ko, en)
    return _pick('이름 없는 항목', 'Unlabelled control')
