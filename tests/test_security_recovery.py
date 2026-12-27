import time
import unittest
from unittest.mock import Mock, patch

from exitweave.manager import ExitWeaveManager
from exitweave.tunnel import _build_tunnel_config


class ConfigWhitelistTests(unittest.TestCase):
    def test_dangerous_directives_dropped(self):
        cfg = "\n".join([
            "client", "dev tun", "proto udp",
            "remote vpn.example.com 1194 udp",
            "script-security 2", "up /tmp/pwn.sh", "down /tmp/pwn.sh",
            "plugin /tmp/evil.so", "management 127.0.0.1 7505",
            "--script-security 2", "setenv X Y", "route 0.0.0.0 0.0.0.0",
            "redirect-gateway def1", "dhcp-option DNS 8.8.8.8",
            "ca /etc/passwd", "key /etc/shadow", "auth-user-pass /etc/passwd",
            "log /tmp/x", "status /tmp/x", "inactive 10",
            "cipher AES-128-CBC", "auth SHA1", "remote-cert-tls server",
            "<ca>", "-----BEGIN CERTIFICATE-----", "abc",
            "-----END CERTIFICATE-----", "</ca>",
            "<key>", "-----BEGIN PRIVATE KEY-----", "xyz",
            "-----END PRIVATE KEY-----", "</key>",
        ])
        built = _build_tunnel_config(cfg, "tun0")
        for bad in ("/tmp/pwn", "evil.so", "management 127", "setenv",
                    "redirect-gateway def1", "/etc/passwd", "/etc/shadow",
                    "script-security 2", "\ninactive "):
            self.assertNotIn(bad, built)
        self.assertIn("script-security 0", built)
        self.assertIn("remote vpn.example.com 1194 udp", built)
        self.assertIn("<ca>", built)
        self.assertIn("<key>", built)
        self.assertEqual(built.count("\ndev "), 1)

    def test_unknown_and_file_refs_dropped_client_added(self):
        built = _build_tunnel_config(
            "remote 203.0.113.7 1194\ntls-auth /tmp/ta.key 1\n"
            "unknown-directive value\n", "tun90")
        self.assertTrue(built.startswith("client\n"))
        self.assertNotIn("/tmp/ta.key", built)
        self.assertNotIn("unknown-directive", built)


def make_manager():
    manager = ExitWeaveManager()
    manager._restore_delay = 0
    manager.nodes = [
        {'id': 'dead', 'hostname': 'dead', 'ip': '192.0.2.1',
         'config': 'c', 'ping': 1},
        {'id': 'standby1', 'hostname': 'standby1', 'ip': '192.0.2.9',
         'country': '日本', 'config': 'c', 'ping': 5},
    ]
    manager._standby_ids = ['standby1']
    manager.protocols = Mock()
    manager.protocols.settings.return_value = {'domain': ''}
    manager.protocols.start.return_value = ''
    return manager


class WatchdogRecoveryTests(unittest.TestCase):
    def test_connecting_timeout_standby_first(self):
        manager = make_manager()
        slot = manager.slots[0]
        slot.exit = {'node_id': 'dead', 'status': 'connecting'}
        slot.tunnel.status = lambda: {'status': 'connecting', 'generation': 1}
        slot.tunnel.active_node = lambda: dict(manager.nodes[0])
        slot.tunnel.disconnect = Mock()
        tried = []
        def fake_connect(node_id, node=None, slot=None):
            tried.append(node_id)
            slot.exit = {'node_id': node_id, 'status': 'up'}
            return {}
        with patch.object(manager, '_connect', side_effect=fake_connect), \
                patch.object(manager, '_write_access_file'):
            manager._check_tunnel()  # starts the connecting clock
            self.assertEqual(tried, [])
            slot.connecting_since = time.monotonic() - 61
            manager._check_tunnel()
        # Standby tried before the dead original node.
        self.assertEqual(tried, ['standby1'])
        self.assertEqual(slot.exit['node_id'], 'standby1')

    def test_failed_restore_retries_with_backoff(self):
        manager = make_manager()
        slot = manager.slots[0]
        slot.exit = {'node_id': 'dead', 'status': 'down'}
        slot.tunnel.status = lambda: {'status': 'down', 'generation': 1}
        slot.tunnel.active_node = lambda: dict(manager.nodes[0])
        slot.tunnel.disconnect = Mock()
        calls = []
        def flaky(node_id, node=None, slot=None):
            calls.append(node_id)
            if len(calls) <= 3:  # standby, dead, fallback all fail once
                raise RuntimeError('AUTH_FAILED')
            slot.exit = {'node_id': node_id, 'status': 'up'}
            return {}
        with patch.object(manager, '_connect', side_effect=flaky), \
                patch.object(manager, '_write_access_file'):
            manager._check_tunnel()
            self.assertIsNone(slot.exit)
            self.assertIsNotNone(slot.recovery_node)
            manager._check_tunnel()  # not due yet
            self.assertEqual(len(calls), 3)
            slot.recovery_at = time.monotonic() - 1
            manager._check_tunnel()  # background retry succeeds
        self.assertEqual(slot.exit['node_id'], 'standby1')
        self.assertIsNone(slot.recovery_node)

    def test_restore_does_not_hold_state_lock(self):
        manager = make_manager()
        slot = manager.slots[0]
        slot.exit = {'node_id': 'dead', 'status': 'down'}
        slot.tunnel.status = lambda: {'status': 'down', 'generation': 1}
        slot.tunnel.active_node = lambda: dict(manager.nodes[0])
        slot.tunnel.disconnect = Mock()
        lock_free = []
        def fake_connect(node_id, node=None, slot=None):
            acquired = manager.lock.acquire(blocking=False)
            lock_free.append(acquired)
            if acquired:
                manager.lock.release()
            slot.exit = {'node_id': node_id, 'status': 'up'}
            return {}
        with patch.object(manager, '_connect', side_effect=fake_connect), \
                patch.object(manager, '_write_access_file'):
            manager._check_tunnel()
        self.assertEqual(lock_free, [True])

    def test_manual_disconnect_cancels_recovery(self):
        manager = make_manager()
        slot = manager.slots[0]
        slot.recovery_node = dict(manager.nodes[0])
        slot.recovery_at = time.monotonic() - 1
        with patch.object(manager, '_write_access_file'):
            manager.disconnect()
            manager._check_tunnel()
        self.assertIsNone(slot.recovery_node)
        self.assertIsNone(slot.exit)


if __name__ == '__main__':
    unittest.main()
