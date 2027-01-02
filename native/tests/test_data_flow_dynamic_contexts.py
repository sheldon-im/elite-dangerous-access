"""Offline unit tests for DataFlowHub on-demand dynamic extra_contexts."""
from __future__ import annotations

from types import MappingProxyType, SimpleNamespace
import unittest

from native.core.datastore import DataStoreBridge
from native.core.status import LiveStatusSnapshot
from native.hubs.data_flow import DataFlowHub, DataFlowSnapshot
from native.hubs.data_flow.hub import _DATA_FLOW_ROOT_CONTEXTS
from tests.test_datastore_ipc_perf import _build_datastore_fixture


def _status_snap() -> LiveStatusSnapshot:
    return LiveStatusSnapshot(
        flags=(1 << 24) | 1,
        flags2=0,
        fire_group=0,
        pips=(4, 4, 4),
        gui_focus=0,
        balance=500000,
        fuel_main=16.0,
        fuel_reservoir=0.4,
        cargo=0.0,
        latitude=None,
        longitude=None,
        heading=0,
        altitude=0,
        planet_radius=0.0,
        legal_state='Clean',
        disk_throttle_elapsed_s=0.1,
        dirty=False,
        status_mgr_addr=0x2162BBD0080,
    )


class _StubStatusBridge:
    def __init__(self, snap: LiveStatusSnapshot | None = None) -> None:
        self.snap = snap or _status_snap()

    def invalidate(self) -> None:
        pass

    def read_snapshot(self, _session, _game):
        return self.snap

    def read_etds_subsystems(self, _session, _game):
        return {'player_manager': 0x200000100}


class _PacketSessionProxy:
    """Wrap an instrumented memory session with DataFlowHub packet lifecycle hooks."""

    def __init__(self, inner, *, validated: bool = True) -> None:
        self._inner = inner
        self.validated = validated
        self.begin_calls: list[tuple[int, int, bool]] = []
        self.end_calls = 0
        self.discard_calls = 0
        self._inner.packet_id = None

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    @property
    def packet_id(self):
        return self._inner.packet_id

    def begin(self, max_cmds: int, max_ms: int, fast: bool = False) -> None:
        self.begin_calls.append((max_cmds, max_ms, fast))
        self._inner.packet_id = 1

    def end_retry(self):
        self.end_calls += 1
        self._inner.packet_id = None
        return {'validated': self.validated}

    def discard(self) -> None:
        self.discard_calls += 1
        self._inner.packet_id = None


class _StubBatchDataStore:
    def __init__(self, trees: dict[str, dict]) -> None:
        self.trees = trees
        self.calls: list[tuple[tuple[str, int, int], ...]] = []

    def invalidate(self) -> None:
        pass

    def read_subtrees(self, _session, _game, specs):
        self.calls.append(tuple(specs))
        out = {
            path: self.trees[path]
            for path, _depth, _nodes in specs
            if path in self.trees
        }
        return list(self.trees.keys()), out


class _StubSerialDataStore:
    def __init__(self, trees: dict[str, dict]) -> None:
        self.trees = trees
        self.subtree_calls: list[tuple[str, int, int]] = []

    def invalidate(self) -> None:
        pass

    def list_root_contexts(self, _session, _game):
        return list(self.trees.keys())

    def read_subtree(self, _session, _game, root_name: str, max_depth: int = 3, max_properties: int = 4096):
        self.subtree_calls.append((root_name, max_depth, max_properties))
        return self.trees.get(root_name)


class DataFlowDynamicContextsTests(unittest.TestCase):
    def test_snapshot_extra_contexts_defaults_to_none_and_freezes_defensive_copy(self) -> None:
        default_snap = DataFlowSnapshot()
        self.assertIsNone(default_snap.extra_contexts)
        self.assertIsNone(default_snap.query('extra_contexts'))

        raw = {'Outfitting': {'selectedSlot': 'TinyHardpoint1', 'nested': {'price': 1200}}}
        pop_snap = DataFlowSnapshot(extra_contexts=raw)
        raw['Outfitting']['selectedSlot'] = 'MUTATED'
        raw['Outfitting']['nested']['price'] = 999999

        self.assertIsInstance(pop_snap.extra_contexts, MappingProxyType)
        self.assertIs(pop_snap.query('extra_contexts'), pop_snap.extra_contexts)
        self.assertEqual(pop_snap.extra_contexts['Outfitting']['selectedSlot'], 'TinyHardpoint1')
        self.assertEqual(pop_snap.extra_contexts['Outfitting']['nested']['price'], 1200)
        with self.assertRaises(TypeError):
            pop_snap.extra_contexts['Other'] = {}  # type: ignore[index]
        with self.assertRaises(TypeError):
            pop_snap.extra_contexts['Outfitting']['selectedSlot'] = 'x'  # type: ignore[index]

    def test_default_read_snapshot_performs_zero_extra_reads_and_leaves_extra_contexts_none(self) -> None:
        trees = {
            'gameState': {'isOnline': True, 'platform': 'PC'},
            'Outfitting': {'selectedSlot': 'FrameShiftDrive'},
            'Market': {'commodity': 'Gold'},
            'HumanoidHUDDataStore': {'oxygen': 100},
        }
        ds = _StubBatchDataStore(trees)
        hub = DataFlowHub(datastore_bridge=ds, status_bridge=_StubStatusBridge())
        sess = _PacketSessionProxy(SimpleNamespace(build_id='b1', module_base=0x7FF600000000, closed=False, connection_failed=False, game={'pid': 1, 'creation': '1'}))
        game = {'pid': 1, 'creation': '1', 'build_id': 'b1'}

        snap = hub.read_snapshot(sess, game, now_mono=1.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertIsNone(snap.extra_contexts)
        self.assertIsNone(snap.query('extra_contexts'))
        # Only the fixed _DATA_FLOW_ROOT_CONTEXTS specs were requested (single batch call).
        self.assertEqual(len(ds.calls), 1)
        self.assertEqual(tuple(p for p, _, _ in ds.calls[0]), _DATA_FLOW_ROOT_CONTEXTS)

    def test_on_demand_reads_real_datastore_inside_single_packet_and_caps_roots_depth_nodes(self) -> None:
        tree: dict = {
            'gameState': {'isOnline': True, 'platform': 'PC'},
            'PlayerData': {'commanderName': 'CMDR TEST'},
        }
        for i in range(15):
            tree[f'DynamicRoot{i:02d}'] = {'idx': i}
        # Inserted last so they appear near the head of the DataStore linked list
        # ahead of the 12-root cap while still leaving >12 total extra roots.
        tree['HumanoidHUDDataStore'] = {'shouldBeExcluded': True}
        tree['Outfitting'] = {
            'title': 'Outfitting',
            'depth1': {'depth2': {'tooDeep': 'omitted'}, 'ok': 42},
        }
        tree['Shipyard'] = {f'k{i}': i for i in range(80)}  # > 64 properties -> capped at 64

        raw_sess, game, _ = _build_datastore_fixture(tree, nodes_cap=2048)
        sess = _PacketSessionProxy(raw_sess, validated=True)
        hub = DataFlowHub(datastore_bridge=DataStoreBridge(), status_bridge=_StubStatusBridge())

        snap = hub.read_snapshot(sess, game, include_extra_contexts=True, max_extra_roots=12, now_mono=2.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(sess.begin_calls, [(1792, 2500, True)])
        self.assertEqual(sess.end_calls, 1)

        extras = snap.query('extra_contexts')
        self.assertIsInstance(extras, MappingProxyType)
        assert extras is not None
        self.assertLessEqual(len(extras), 12)
        for fixed_root in _DATA_FLOW_ROOT_CONTEXTS:
            self.assertNotIn(fixed_root, extras)
        self.assertNotIn('HumanoidHUDDataStore', extras)
        self.assertIn('Outfitting', extras)
        self.assertEqual(extras['Outfitting']['title'], 'Outfitting')
        # max_depth=2 -> depth1 is depth 1, depth2 is depth 2 (dict exists with empty or capped children; tooDeep at depth 3 is excluded)
        self.assertEqual(extras['Outfitting']['depth1']['ok'], 42)
        self.assertNotIn('tooDeep', extras['Outfitting']['depth1'].get('depth2', {}))
        self.assertLessEqual(len(extras['Shipyard']), 64)

        # Subsequent default poll drops extra_contexts without extra IPCs or cached pollution.
        raw_sess.reset_counts()
        snap2 = hub.read_snapshot(sess, game, now_mono=3.0)
        self.assertIsNotNone(snap2)
        assert snap2 is not None
        self.assertIsNone(snap2.extra_contexts)
        self.assertIsNone(snap2.query('extra_contexts'))

    def test_packet_validation_failure_does_not_commit_extra_contexts(self) -> None:
        ds = _StubSerialDataStore({
            'gameState': {'isOnline': True},
            'Outfitting': {'selectedSlot': 'PowerPlant'},
            'Market': {'station': 'Mawson Dock'},
            'HumanoidHUDDataStore': {'ignored': 1},
        })
        hub = DataFlowHub(datastore_bridge=ds, status_bridge=_StubStatusBridge())
        game = {'pid': 1, 'creation': '1', 'build_id': 'b1'}
        base_sess = SimpleNamespace(build_id='b1', module_base=0x7FF600000000, closed=False, connection_failed=False, game={'pid': 1, 'creation': '1'})

        ok_sess = _PacketSessionProxy(base_sess, validated=True)
        snap1 = hub.read_snapshot(ok_sess, game, include_extra_contexts=False, now_mono=1.0)
        self.assertIsNotNone(snap1)
        assert snap1 is not None
        self.assertIsNone(snap1.extra_contexts)

        ds.subtree_calls.clear()
        bad_sess = _PacketSessionProxy(base_sess, validated=False)
        snap2 = hub.read_snapshot(bad_sess, game, include_extra_contexts=True, now_mono=2.0)
        # Unvalidated packet returns prior snapshot without committing staged extra_contexts.
        self.assertIs(snap2, snap1)
        self.assertIsNone(snap2.extra_contexts)
        # Serial fallback respected max_depth=2 and max_properties=64 and skipped HumanoidHUDDataStore.
        extra_calls = [c for c in ds.subtree_calls if c[0] not in _DATA_FLOW_ROOT_CONTEXTS]
        self.assertEqual(extra_calls, [('Outfitting', 2, 64), ('Market', 2, 64)])


if __name__ == '__main__':
    unittest.main()
