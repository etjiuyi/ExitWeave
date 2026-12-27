import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from exitweave import config
from exitweave.manager import ExitWeaveManager


class ConnectionRaceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        data_patch = patch.object(config, 'DATA_DIR', Path(directory.name))
        data_patch.start(); self.addCleanup(data_patch.stop)
        socks_patch = patch('exitweave.manager.Socks5Server')
        socks_patch.start(); self.addCleanup(socks_patch.stop)
        self.manager = ExitWeaveManager()
        self.addCleanup(self.manager.close)
        self.manager.nodes = [
            {'id': name, 'hostname': name, 'ip': '192.0.2.1',
             'country_short': 'JP', 'config': 'c', 'ping': 1}
            for name in ('node1', 'node2', 'node3', 'node4')]
        self.manager._classify_node = self.manager._find_node
        for slot in self.manager.slots:
            slot.tunnel.connect = Mock()
            slot.tunnel.status = lambda: {'status': 'up', 'generation': 1}
            slot.tunnel.active_node = lambda: None
        self.manager.protocols.start = Mock(return_value='')
        self.manager._restore_delay = 0
        self.manager.set_enabled_slots(3)

    def test_slow_slot_does_not_block_other_slots(self):
        manager = self.manager
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def slow(node):
            entered.set()
            release.wait(5)
        manager.slots[0].tunnel.connect = Mock(side_effect=slow)
        task = manager.queue_connection('node1', 'slow-one', slot=1)
        manager.start_connection(task['id'])
        self.assertTrue(entered.wait(2))
        # Slot 2 connect + disconnect complete while slot 1 is stuck.
        done = threading.Event()
        def other():
            manager.connect('node2', slot=2)
            manager.disconnect(slot=2)
            done.set()
        threading.Thread(target=other, daemon=True).start()
        self.assertTrue(done.wait(2), 'slot 2 blocked behind slot 1')
        release.set()
        manager._connection_workers[1].join(3)
        self.assertEqual(manager.slots[0].exit['node_id'], 'node1')

    def test_disconnect_during_connect_does_not_revive(self):
        manager = self.manager
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def slow(node):
            entered.set()
            release.wait(5)
        manager.slots[0].tunnel.connect = Mock(side_effect=slow)
        task = manager.queue_connection('node1', 'revive-one', slot=1)
        manager.start_connection(task['id'])
        self.assertTrue(entered.wait(2))
        disconnected = threading.Event()
        def disconnect():
            manager.disconnect(slot=1)
            disconnected.set()
        threading.Thread(target=disconnect, daemon=True).start()
        release.set()
        self.assertTrue(disconnected.wait(3))
        manager._connection_workers.get(1) and manager._connection_workers[1].join(3)
        self.assertIsNone(manager.slots[0].exit)
        self.assertEqual(manager._connection_requests['revive-one']['state'],
                         'cancelled')

    def test_disabling_slot_cancels_queued_task(self):
        manager = self.manager
        task = manager.queue_connection('node3', 'queued-three', slot=3)
        manager.set_enabled_slots(2)
        manager.start_connection(task['id'])
        worker = manager._connection_workers.get(3)
        if worker:
            worker.join(3)
        manager.slots[2].tunnel.connect.assert_not_called()
        self.assertIsNone(manager.slots[2].exit)
        self.assertEqual(manager._connection_requests['queued-three']['state'],
                         'cancelled')

    def test_same_node_cannot_serve_two_slots(self):
        manager = self.manager
        manager.connect('node1', slot=1)
        with self.assertRaises(ValueError):
            manager.connect('node1', slot=2)
        with self.assertRaises(ValueError):
            manager.queue_connection('node1', 'dup-one', slot=2)
        # Queued (not yet connected) also reserves the node.
        manager.queue_connection('node2', 'queued-two', slot=2)
        with self.assertRaises(ValueError):
            manager.queue_connection('node2', 'dup-two', slot=3)
        with self.assertRaises(ValueError):
            manager.connect('node2', slot=3)
        self.assertIsNone(manager.slots[2].exit)

    def test_standby_exclusive_across_slots(self):
        manager = self.manager
        manager._standby_by_slot[1] = ['node1', 'node2']
        manager._standby_by_slot[2] = ['node2', 'node3']
        manager._standby_at = {name: 9999999999 for name in
                               ('node1', 'node2', 'node3')}
        manager.tunnel.probe_node = Mock(return_value={'ok': True})
        manager._maintain_standby()
        combined = [i for ids in manager._standby_by_slot.values() for i in ids]
        self.assertEqual(len(combined), len(set(combined)))
        # Another slot's standby is not a fallback candidate.
        candidates = manager._fallback_candidates(manager.slots[1], set())
        standby_of_1 = set(manager._standby_by_slot[1])
        self.assertFalse(standby_of_1 & {c['id'] for c in candidates})


if __name__ == '__main__':
    unittest.main()
