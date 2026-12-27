import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from exitweave import config, nodes
from exitweave.manager import ExitWeaveManager
from exitweave.ratelimit import AuthRateLimiter


class SecurityBatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        data_patch = patch.object(config, 'DATA_DIR', Path(directory.name))
        data_patch.start()
        self.addCleanup(data_patch.stop)
        for name in ('NODE_POOL_FILE', 'DELETED_NODES_FILE', 'IP_CACHE_FILE'):
            file_patch = patch.object(
                nodes, name, Path(directory.name) / f'{name.lower()}.json')
            file_patch.start()
            self.addCleanup(file_patch.stop)
        socks_patch = patch('exitweave.manager.Socks5Server')
        self.socks = socks_patch.start()
        self.addCleanup(socks_patch.stop)
        self.manager = ExitWeaveManager()
        self.addCleanup(self.manager.close)

    def test_classify_one_never_returns_config_or_private_key(self):
        secret = '-----BEGIN PRIVATE KEY-----\nSECRET\n-----END PRIVATE KEY-----'
        self.manager.nodes = [{
            'id': 'manual_1', 'hostname': 'h', 'ip': '192.0.2.1',
            'config': f'remote 192.0.2.1 1194\n<key>\n{secret}\n</key>',
            'manual': True,
        }]
        with patch.object(nodes, 'enrich_ip_info', lambda batch: None):
            public = self.manager.classify_one('manual_1')
        self.assertNotIn('config', public)
        self.assertNotIn('SECRET', str(public))
        self.assertEqual(public['ip'], '192.0.2.1')

    def test_address_import_template_skips_manual_nodes(self):
        manual_cfg = ('client\nproto udp\nremote 192.0.2.1 1194\n'
                      '<key>\nMANUAL-SECRET\n</key>\n')
        public_cfg = ('client\nproto udp\nremote 198.51.100.1 1194\n'
                      '<ca>\nPUBLIC-CA\n</ca>\n')
        self.manager.nodes = [
            {'id': 'manual_1', 'hostname': 'm', 'ip': '192.0.2.1',
             'config': manual_cfg, 'manual': True},
            {'id': 'pub_1', 'hostname': 'p', 'ip': '198.51.100.1',
             'config': public_cfg},
        ]
        captured = {}
        original = self.manager.add_node

        def capture(name, country, cfg):
            captured['cfg'] = cfg
            return original(name, country, cfg)

        self.manager.add_node = capture
        with patch.object(nodes, 'fetch_candidates', return_value=[]):
            self.manager.add_node('', '', '203.0.113.7:1194')
        self.assertIn('PUBLIC-CA', captured['cfg'])
        self.assertNotIn('MANUAL-SECRET', captured['cfg'])
        self.assertIn('remote 203.0.113.7 1194', captured['cfg'])

    def test_address_import_without_public_template_fails(self):
        self.manager.nodes = [{
            'id': 'manual_1', 'hostname': 'm', 'ip': '192.0.2.1',
            'config': 'client\nproto udp\nremote 192.0.2.1 1194\n<key>\nS\n</key>\n',
            'manual': True,
        }]
        with patch.object(nodes, 'fetch_candidates', return_value=[]):
            with self.assertRaisesRegex(ValueError, '暂无配置模板'):
                self.manager.add_node('', '', '203.0.113.7:1194')

    def test_rotate_credentials_revokes_old_links(self):
        manager = self.manager
        manager._classify_node = lambda node_id: {
            'id': node_id, 'hostname': node_id, 'ip': '192.0.2.9'}
        manager.tunnel.connect = Mock()
        manager.tunnel.status = lambda: {'status': 'up', 'generation': 1}
        manager.protocols.settings = lambda: {'domain': 'proxy.example.com'}
        manager.protocols.status = lambda: {
            'available': bool(manager.protocols._credentials),
            'domain': 'proxy.example.com', 'error': ''}
        manager.protocols.start = Mock(side_effect=lambda domain, creds, slots=None: (
            setattr(manager.protocols, '_domain', domain),
            setattr(manager.protocols, '_credentials', dict(creds)), '')[2])
        manager.connect('working')
        before = manager.credentials()
        old_token = manager._slot_credentials[1]['subscription_token']
        self.assertIsNotNone(manager.subscription(old_token))

        result = manager.rotate_credentials()

        after = manager.credentials()
        new_token = manager._slot_credentials[1]['subscription_token']
        self.assertNotEqual(old_token, new_token)
        self.assertIsNone(manager.subscription(old_token))
        self.assertIsNotNone(manager.subscription(new_token))
        self.assertNotEqual(before['links'], after['links'])
        self.assertNotEqual(before['password'], after['password'])
        self.assertEqual(result['connected_slots'], 1)
        # SOCKS listener restarted with the new password.
        self.assertEqual(self.socks.call_args.args[2], after['password'])
        # Shared token: every slot carries the same new one.
        tokens = {c['subscription_token']
                  for c in manager._slot_credentials.values()}
        self.assertEqual(tokens, {new_token})

    def test_rate_limiter_locks_out_and_success_clears(self):
        limiter = AuthRateLimiter(limit=3, window=600, lockout=300)
        for _ in range(2):
            limiter.record_failure('admin', '203.0.113.9')
        self.assertEqual(limiter.locked_for('admin', '203.0.113.9'), 0)
        limiter.record_success('admin', '203.0.113.9')
        for _ in range(3):
            limiter.record_failure('admin', '203.0.113.9')
        self.assertGreater(limiter.locked_for('admin', '203.0.113.9'), 0)
        # Other scopes and sources are unaffected; loopback exempt.
        self.assertEqual(limiter.locked_for('socks', '203.0.113.9'), 0)
        self.assertEqual(limiter.locked_for('admin', '203.0.113.10'), 0)
        for _ in range(10):
            limiter.record_failure('admin', '127.0.0.1')
        self.assertEqual(limiter.locked_for('admin', '127.0.0.1'), 0)


if __name__ == '__main__':
    unittest.main()
