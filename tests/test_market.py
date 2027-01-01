"""Commodities Market: what the numbers mean, the stations that buy and sell, and the window for buying."""
from __future__ import annotations

from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from elite_access.cargo_names import CargoNames
from elite_access.i18n import use_language
from native.hubs.scaleform import constants as sf_constants
from native.hubs.scaleform.focus_extract import _extract_focused_node_hit
from native.hubs.scaleform.focus_format import format_ui_focus
from native.hubs.scaleform.models import UIFocusSnapshot, UISessionCache
from native.hubs.scaleform.screens import market
from scaleform_tree import Tree

ITEMS = 'components.itemRenderers::'
HEADINGS = ((0, '$MARKET_category_chemicals;'), (2, '$MARKET_category_foods;'))
SELLERS = (('LSE 239 (7.41Ly)', '1163 Cr', 'Sasaki Agricultural Base', True), ('Matet (12.58Ly)', '1297 Cr', 'Coelho Station', False))
BUYERS = (('Orna (0.00Ly)', '1894 Cr', 'Fuzong Base', False),)


class _Market(Tree):
    """The part of the screen recorded on 2026-12-25. Rows lie in memory in another order than on screen."""

    def __init__(self, shown='Coffee', lore='A good source of caffeine. ' * 8):
        super().__init__()
        self.water = self.row('Water', '159', '505 Cr', '240 Cr')
        self.coffee = self.row('Coffee', '205', '1,743 Cr', '320 Cr', _isMission=True, _data={'info': {'missionUnitsRequired': 2}})
        self.meat = self.row('Synthetic Meat', '120', '252 Cr', '-160 Cr', cargo='3', _isStolen=True)
        self.list = self.part(None, [self.water, self.coffee, self.meat], 'core.components::VList', _headings=HEADINGS)
        self.box = self.part(None, [self.list], 'components::MarketItemsContainer', marketList=self.list)
        self.item = self.part(None, [self.text('textField', shown)])
        sold, bought = self.places(SELLERS), self.places(BUYERS)
        needed, held = self.label('2'), self.label('(0 in cargo)')
        note = self.part(None, [self.label('Active missions require this commodity'), self.label('Total Units Needed:'), needed, held],
                         'components::MissionItemNotification', neededLabel=needed, inCargoLabel=held)
        fields = {'missionNotification': note, 'consumedLabel': self.label('Also Consumed By:'), 'consumedList': bought,
                  'producedLabel': self.label('Produced By:'), 'producedList': sold,
                  'profitItem': self.part(None, [self.label('1,425 Cr'), self.label('Galactic average Price')]),
                  'warningInfo': self.label('Mission goods sell with care'), 'description': self.label(lore)}
        self.pane = self.part('paneContents', list(fields.values()), 'core.components::VBox', _isFocused=True)
        general = self.part(None, [self.pane], 'components::GeneralMarketInfo', **fields)
        category = self.label('Foods')
        self.info = self.part(None, [category, self.item, general], 'components::MarketInfoContainer',
                              itemLabel=self.item, categoryLabel=category, generalMarketInfo=general)
        self.content = self.part(None, [self.box, self.info], 'components::Content', marketInfo=self.info)

    def reference(self, obj, name, **_kwargs):
        node = obj['values'].get(name)
        if not isinstance(node, dict) or 'address' not in node:
            raise ValueError('missing_ref')
        found = self.objects.get(node['address'])
        return {**found, 'own_visible': node['own_visible']} if found else super().reference(obj, name)

    def label(self, text, visible=True):
        return self.part(None, [self.text('textField', text)], 'core.components::Label', visible)

    def row(self, name, amount, price, profit, cargo='', selling=True, **fields):
        texts = {'cargoField': cargo, 'labelField': name, 'supplyDemandField': amount, 'buySellField': price, 'averageField': profit}
        return self.part(None, [self.text(k, v) for k, v in texts.items()], ITEMS + 'MarketItem',
                         _isFocused=True, _isSelling=selling, **fields)

    def places(self, rows):
        parts = [self.part(None, [self.text('labelField', a), self.text('valueLabelField', b), self.text('marketField', c)],
                           ITEMS + 'LocationItem', _isFocused=True, _isPlanetMarket=d) for a, b, c, d in rows]
        stale = self.part(None, [self.text('labelField', 'Dromi (6.44Ly)')], ITEMS + 'LocationItem', False)
        holder = self.part(None, [*reversed(parts), stale], 'core.components::VList',
                           _visibleItemRenderers=[p['address'] + 0x100000 for p in parts])
        holder['parts'] = parts
        return holder

    def hit(self, node, *chain, cache=None, index=None, popup=None):
        obj = self.objects[node['address']]
        found = _extract_focused_node_hit(
            self, node, obj, obj['class'], cache=cache, root_class='TradeCargoMenu2App', focused_index=index,
            popup_label=popup, ancestors=tuple((n, self.objects[n['address']]['class']) for n in chain))
        fields = {k: v for k, v in found.items() if k in UIFocusSnapshot.__dataclass_fields__}
        return UIFocusSnapshot(screen_kind='station_service', root_class='TradeCargoMenu2App',
                               screen_label='Commodities Market', **fields)

    def on_row(self, node, index, cache=None):
        return self.hit(node, self.content, self.box, self.list, cache=cache, index=index)


class RowTests(unittest.TestCase):
    def test_each_number_gets_its_meaning(self):
        screen = _Market()
        with use_language('en'):
            water, coffee = screen.on_row(screen.water, 1), screen.on_row(screen.coffee, 3)
            self.assertEqual(format_ui_focus(coffee, prev_obs=water),
                             'Foods, Coffee, sell for 1,743 credits, demand 205, profit 320, mission needs 2, item 2')
            meat = screen.on_row(screen.meat, 4)
            # The category is said only when it changes, and the headings are not counted.
            self.assertEqual(format_ui_focus(meat, prev_obs=coffee),
                             'Synthetic Meat, sell for 252 credits, demand 120, loss 160, 3 in cargo, stolen, item 3')
        with use_language('ko'):
            self.assertEqual(screen.on_row(screen.coffee, 3).texts,
                             ('Coffee', '판매가 1,743 크레딧', '수요 205', '이익 320', '임무에 2 필요'))

    def test_mission_goods_on_board_come_with_the_warning_of_the_game(self):
        screen, cache = _Market(), UISessionCache()
        mission = {'_isMission': True, '_data': {'info': {'missionUnitsRequired': 2}}}
        rows = {held: screen.row('Coffee', '205', '1,741 Cr', 'N/A', cargo=held, **mission) for held in ('2', '')}
        bought = screen.row('Coffee', '17,835', '1,297 Cr', '600 Cr', cargo='2', selling=False, **mission)
        with use_language('en'):
            self.assertEqual(screen.on_row(rows['2'], 3, cache).texts[:3], ('Coffee', 'Mission goods sell with care', 'sell for 1,741 credits'))
            self.assertEqual(cache.market_careful, 'Coffee')
            for row in (rows[''], bought):
                self.assertNotIn('Mission goods sell with care', screen.on_row(row, 3, cache).texts)
                self.assertIsNone(cache.market_careful)

    def test_buy_tab_says_buy_and_supply(self):
        screen = _Market()
        scrap = screen.row('Scrap', '9,572', '111 Cr', '160 Cr', selling=False)
        with use_language('en'):
            self.assertEqual(screen.on_row(scrap, 1).texts, ('Scrap', 'buy for 111 credits', 'supply 9,572', 'profit 160'))

    def test_goods_the_station_sells_itself_have_no_real_demand(self):
        screen = _Market()
        rows = [screen.row('Reactive Armour', '1', '1,826 Cr', '-280 Cr', cargo='2', _supplyDemandLevel=level) for level in (0, 1)]
        with use_language('en'):
            self.assertEqual(screen.on_row(rows[0], 3).texts,
                             ('Reactive Armour', 'sell for 1,826 credits', 'no real demand, sold here', 'loss 280', '2 in cargo'))
            self.assertIn('demand 1', screen.on_row(rows[1], 3).texts)

    def test_goods_the_compared_market_does_not_trade(self):
        screen = _Market()
        fish = screen.row('Fish', '372', '788 Cr', 'N/A')
        with use_language('en'):
            self.assertEqual(screen.on_row(fish, 3).texts[-1], 'no price to compare')

    def test_the_row_knows_its_place_when_the_list_focus_is_already_on_the_next(self):
        screen = _Market()
        water = screen.row('Water', '159', '505 Cr', '240 Cr', _data={'id': 1})
        with use_language('en'):
            said = screen.on_row(water, 3)
        self.assertEqual((said.section_label, said.focused_index), ('Chemicals', 0))

    def test_a_mission_item_without_a_number_is_still_marked(self):
        screen = _Market()
        row = screen.row('Tea', '72', '1,927 Cr', '320 Cr', _isMission=True)
        with use_language('en'):
            self.assertEqual(screen.on_row(row, 3).texts[-1], 'mission goods')

    def test_category_name_comes_from_the_game_once_seen(self):
        cache = UISessionCache()
        with use_language('en'):
            self.assertEqual(market._category_name('$MARKET_category_industrial_materials;', cache), 'Industrial materials')
            cache.market_categories['$MARKET_category_drugs;'] = 'Legal drugs'
            self.assertEqual(market._category_name('$MARKET_category_drugs;', cache), 'Legal drugs')


class _Memory:
    """Game memory with one goods list, for the part that reads the category headings."""

    BASE = 0x7FF600000000

    def __init__(self, entries):
        self.blocks, self.next, self.reads = {}, 0x20000, 0
        self.base, self.io, self.ensure_catalog = self.BASE, self, None
        self.session = SimpleNamespace(build_id=sf_constants.BUILD_ID)
        objects = [self.dynamic(entry) for entry in entries]
        self.values = self.block(b''.join(struct.pack('<IIQQQ', 0x0C, 0, 0, o, 0) for o in objects))
        head = bytearray(0x88)
        struct.pack_into('<Q', head, 0, self.base + sf_constants.AS3_ARRAY_VTABLE_RVA)
        struct.pack_into('<I', head, 0x40, len(objects))
        struct.pack_into('<QQ', head, 0x78, self.values, len(objects))
        self.array = self.block(bytes(head))
        self.collection = self.block(bytes(0x80) + struct.pack('<Q', self.array))

    def block(self, raw):
        at, self.next = self.next, (self.next + len(raw) + 0x100) & ~0xF
        self.blocks[at] = raw
        return at

    def string(self, text):
        chars = self.block(text.encode())
        return self.block(struct.pack('<Q', chars) + bytes(24) + struct.pack('<Q', len(text)))

    def dynamic(self, entry):
        room = 32
        keys = b''.join(bytes(8) + struct.pack('<Q', self.string(k)) for k in entry).ljust(room * 16, b'\0')
        cells = [struct.pack('<IIQQQ', 0x0A, 0, 0, self.string(v), 0) if isinstance(v, str)
                 else struct.pack('<IIQQQ', 2, 0, 0, v, 0) for v in entry.values()]
        keys, cells = self.block(keys), self.block(b''.join(cells).ljust(room * 32, b'\0'))
        table = self.next
        self.block(struct.pack('<QIIQIIQQ', 0, len(entry), 0, table + 0x48, room, 0, keys, cells).ljust(0x40, b'\0')
                   + struct.pack('<Q', (1 << len(entry)) - 1))
        return self.block(struct.pack('<Q', self.base + sf_constants.AS3_DYNAMIC_OBJECT_VTABLE_RVA).ljust(0x30, b'\0')
                          + struct.pack('<Q', table))

    def read(self, address, size, *_owner):
        self.reads += 1
        at = max(b for b in self.blocks if b <= address)
        raw = self.blocks[at][address - at:address - at + size]
        if len(raw) != size:
            raise ValueError('outside of the block')
        return raw

    def read_many(self, keys):
        return tuple(self.read(*key) for key in keys)


class HeadingTests(unittest.TestCase):
    ITEM = {f'value{i}': i for i in range(18)}
    LIST = {'as3': 0x1000, 'owner_slot': 0x2000, 'traits': 1}

    def headings(self, game, cache=None):
        with mock.patch.object(market, '_read_plain_ref_ptr', return_value=(game.collection, 0x1000)):
            return market._headings(game, self.LIST, cache)

    def test_headings_are_found_among_the_goods_and_kept(self):
        head = {'categoryName': '$MARKET_category_chemicals;', 'isHeading': 1}
        game = _Memory([head, self.ITEM, self.ITEM, {**head, 'categoryName': '$MARKET_category_foods;'}, self.ITEM])
        cache = UISessionCache()
        found = ((0, '$MARKET_category_chemicals;'), (3, '$MARKET_category_foods;'))
        self.assertEqual(self.headings(game, cache), found)
        before = game.reads
        self.assertEqual(self.headings(game, cache), found)
        self.assertLess(game.reads - before, 5)

    def test_a_pointer_to_something_else_gives_no_headings(self):
        game = _Memory([self.ITEM])
        game.blocks[game.array] = struct.pack('<Q', game.base + 0x1234) + game.blocks[game.array][8:]
        self.assertEqual(self.headings(game), ())


class DetailsTests(unittest.TestCase):
    LINES = (
        'Active missions require this commodity, Total Units Needed: 2, 0 in cargo',
        'Produced By LSE 239, 7.41 light years, Sasaki Agricultural Base, on a planet, costs 1,163 credits',
        'Produced By Matet, 12.58 light years, Coelho Station, costs 1,297 credits',
        'Also Consumed By Orna, this system, Fuzong Base, pays 1,894 credits',
        'Mission goods sell with care',
        'Galactic average Price: 1,425 credits',
    )

    def test_sellers_come_first_and_the_long_text_waits_for_the_line_keys(self):
        screen = _Market()
        with use_language('en'):
            pane = screen.hit(screen.pane, screen.content, screen.info)
        self.assertEqual(pane.texts, self.LINES)
        self.assertEqual(pane.reader_lines[:-1], self.LINES)
        self.assertTrue(pane.reader_lines[-1].startswith('A good source of caffeine.'))

    def test_a_new_row_is_spoken_before_its_details_are_read(self):
        screen, cache = _Market(), UISessionCache()
        with use_language('en'), mock.patch.object(market.time, 'monotonic', return_value=100.0) as clock:
            self.assertEqual(screen.on_row(screen.coffee, 3, cache).reader_lines, ())
            clock.return_value = 100.1
            coffee = screen.on_row(screen.coffee, 3, cache)
            self.assertEqual(coffee.reader_lines[:-1], self.LINES)
            self.assertIn('Coelho Station', format_ui_focus(coffee, full=True))
            self.assertNotIn('Coelho Station', format_ui_focus(coffee))

    def test_details_of_the_row_before_are_not_read_for_this_one(self):
        screen, cache = _Market(shown='Coffee'), UISessionCache()
        with use_language('en'), mock.patch.object(market.time, 'monotonic', return_value=100.0) as clock:
            screen.on_row(screen.water, 1, cache)
            for clock.return_value in (100.1, 101.0, 102.0):
                self.assertEqual(screen.on_row(screen.water, 1, cache).reader_lines, ())


class DetailsFailureTests(unittest.TestCase):
    def test_a_fault_in_the_details_does_not_silence_the_row(self):
        screen, cache = _Market(), UISessionCache()
        with use_language('en'), mock.patch.object(market.time, 'monotonic', return_value=100.0) as clock, \
                mock.patch.object(market, '_details_lines', side_effect=KeyError('field')):
            screen.on_row(screen.coffee, 3, cache)
            clock.return_value = 101.0
            coffee = screen.on_row(screen.coffee, 3, cache)
        self.assertEqual((coffee.texts[0], coffee.reader_lines), ('Coffee', ()))

    def test_moving_to_a_tab_forgets_the_details(self):
        screen, cache = _Market(), UISessionCache()
        cache.market_details = ('Coffee', 100.0, ('old',), True)
        tab = screen.part(None, [screen.text('labelField', 'Buy')], 'core.components::Button', _isFocused=True)
        screen.hit(tab, screen.content, cache=cache)
        self.assertIsNone(cache.market_details)


class BuyWindowTests(unittest.TestCase):
    def setUp(self):
        self.screen = s = _Market()
        self.stepper = s.part(None, [s.text('labelField', '1/2')], 'core.components::NumericStepper', _isFocused=True)
        self.buy = s.part(None, [s.text('labelField', 'Buy')], 'core.components::Button', _isFocused=True)
        self.cancel = s.part(None, [s.text('labelField', 'Cancel')], 'core.components::Button', _isFocused=True)
        fields = {'stockStepper': self.stepper, 'totalValue': s.label('1,297 Cr'), 'perItemValue': s.label('1,297 Cr per unit'),
                  'buySellButton': self.buy}
        self.data = s.part(None, list(fields.values()), 'components::GeneralBuySellData', **fields)
        cargo = s.part(None, [s.label('Balance'), s.label('805,150 Cr'), s.label('Cargo Capacity'), s.label('2/4')],
                       'components::ShipCargoInfo')
        self.sellers, self.buyers = s.places(SELLERS), s.places(BUYERS)
        fields = {'headingLabel': s.label('Buy Commodity'), 'itemLabel': s.label('Coffee'), 'generalBuySellData': self.data,
                  'cargoInfo': cargo, 'consumedByLabel': s.label('Consumed By:'), 'consumedByList': self.buyers,
                  'producedByLabel': s.label('Also Produced By:'), 'producedByList': self.sellers}
        self.popup = s.part(None, [*fields.values(), self.cancel], 'components::BuySellPopup', **fields)

    def hit(self, node, *between, index=None, cache=None):
        return self.screen.hit(node, self.screen.content, self.popup, *between, index=index, popup='Buy or Sell', cache=cache)

    def test_a_sale_says_what_it_makes(self):
        values, data = (self.screen.objects[n['address']]['values'] for n in (self.popup, self.data))
        with use_language('en'):
            for buying, shown, expected in (
                (False, '862 Cr Profit', '862 credits Profit'), (False, '0 Cr', None), (True, '862 Cr Profit', None), (False, None, None),
            ):
                values['_isBuyingFromMarket'] = buying
                data['additionalValue'] = self.screen.label(shown) if shown else None
                with self.subTest(buying=buying, shown=shown):
                    extra = (expected,) if expected else ()
                    self.assertEqual(self.hit(self.stepper, self.data).texts, ('Amount', '1 of 2', '1,297 credits', *extra))
                    self.assertEqual(self.hit(self.buy, self.data).texts, ('Buy', '1 of 2', '1,297 credits', *extra))

    def test_the_window_repeats_the_warning_only_for_selling_these_goods(self):
        values = self.screen.objects[self.popup['address']]['values']
        for buying, careful, expected in ((False, 'Coffee', True), (True, 'Coffee', False), (False, 'Gold', False), (False, None, False)):
            values['_isBuyingFromMarket'], cache = buying, UISessionCache()
            cache.market_careful = careful
            with self.subTest(buying=buying, careful=careful), use_language('en'):
                label = self.hit(self.stepper, self.data, cache=cache).popup_label
                self.assertEqual('Coffee, Mission goods sell with care, 1,297 credits' in label, expected)

    def test_amount_and_total_are_named_once_and_then_only_counted(self):
        with use_language('en'):
            row = self.screen.on_row(self.screen.coffee, 3)
            first = self.hit(self.stepper, self.data)
            self.assertEqual(format_ui_focus(first, prev_obs=row),
                             'Buy Commodity, Coffee, 1,297 credits per unit, Amount, 1 of 2, 1,297 credits')
            self.screen.texts[self.screen.kids[self.stepper['address']][0]['address']] = '2/2'
            self.assertEqual(format_ui_focus(self.hit(self.stepper, self.data), prev_obs=first), '2 of 2, 1,297 credits')

    def test_only_the_buy_button_repeats_the_amount(self):
        with use_language('en'):
            self.assertEqual(self.hit(self.buy, self.data).texts, ('Buy', '1 of 2', '1,297 credits'))
            self.assertEqual(self.hit(self.cancel).texts, ('Cancel',))

    def test_the_two_station_lists_are_told_apart(self):
        with use_language('en'):
            cancel = self.hit(self.cancel)
            buyer = self.hit(self.buyers['parts'][0], self.buyers, index=0)
            seller = self.hit(self.sellers['parts'][1], self.sellers, index=1)
            self.assertEqual(format_ui_focus(buyer, prev_obs=cancel),
                             'Stations that buy it, Orna, this system, Fuzong Base, pays 1,894 credits, item 1')
            self.assertEqual(format_ui_focus(seller, prev_obs=buyer),
                             'Stations that sell it, Matet, 12.58 light years, Coelho Station, costs 1,297 credits, item 2')

    def test_the_line_keys_read_the_whole_window(self):
        with use_language('en'):
            self.assertEqual(self.hit(self.cancel).reader_lines, (
                'Buy Commodity, Coffee, 1,297 credits per unit', 'Balance 805,150 credits', 'Cargo 2 of 4',
                'Also Produced By LSE 239, 7.41 light years, Sasaki Agricultural Base, on a planet, costs 1,163 credits',
                'Also Produced By Matet, 12.58 light years, Coelho Station, costs 1,297 credits',
                'Consumed By Orna, this system, Fuzong Base, pays 1,894 credits'))


class CargoNameTests(unittest.TestCase):
    MEMORY = {'Name': 'encripteddatastorage', 'Name_Localised': 'encripteddatastorage', 'Count': 2}

    def test_the_journal_gives_the_name_that_memory_lacks(self):
        names = CargoNames()
        self.assertEqual(names.name(self.MEMORY), 'Encripteddatastorage')
        names.learn({'event': 'Cargo', 'Inventory': [
            {'Name': 'encripteddatastorage', 'Name_Localised': 'Encrypted Data Storage', 'Count': 1}]})
        self.assertEqual(names.name(self.MEMORY), 'Encrypted Data Storage')

    def test_a_mission_token_and_the_plain_name_are_the_same_goods(self):
        names = CargoNames()
        names.learn({'event': 'MissionAccepted', 'Commodity': '$AgriculturalMedicines_Name;', 'Commodity_Localised': 'Agri-Medicines'})
        self.assertEqual(names.name({'Name': 'agriculturalmedicines'}), 'Agri-Medicines')
        self.assertEqual(names.name({'Name': 'gold', 'Name_Localised': 'Gold'}), 'Gold')
        self.assertEqual(names.name({'Name': 'coffee', 'Name_Localised': 'coffee'}), 'Coffee')


if __name__ == '__main__':
    unittest.main()
