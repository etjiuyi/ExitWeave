import http.client
import threading
import time
import unittest
from unittest import mock

from exitweave import config
from exitweave.web import ExitWeaveHTTPServer, make_handler


class StaticCacheTests(unittest.TestCase):
    def setUp(self):
        manager = mock.Mock()
        self.server = ExitWeaveHTTPServer(('127.0.0.1', 0), make_handler(manager, 't'))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def get(self, path, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        conn.request('GET', path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp, body

    def test_versioned_asset_immutable_and_etag_304(self):
        resp, body = self.get('/style.css?v=moon-night-24')
        self.assertEqual(resp.status, 200)
        self.assertIn('immutable', resp.getheader('Cache-Control'))
        etag = resp.getheader('ETag')
        self.assertTrue(etag)
        resp2, body2 = self.get('/style.css?v=moon-night-24',
                                {'If-None-Match': etag})
        self.assertEqual(resp2.status, 304)
        self.assertEqual(body2, b'')

    def test_html_revalidates_and_security_headers(self):
        resp, _ = self.get('/')
        self.assertEqual(resp.getheader('Cache-Control'), 'no-cache')
        self.assertEqual(resp.getheader('X-Frame-Options'), 'DENY')
        self.assertEqual(resp.getheader('Referrer-Policy'), 'no-referrer')
        self.assertIn('camera=()', resp.getheader('Permissions-Policy'))
        self.assertIn("frame-ancestors 'none'",
                      resp.getheader('Content-Security-Policy'))


class PortValidationTests(unittest.TestCase):
    def test_defaults_valid(self):
        config.validate_ports()

    def test_collision_and_range_rejected(self):
        with mock.patch.object(config, 'VLESS_PORT', config.UI_PORT):
            with self.assertRaises(ValueError):
                config.validate_ports()
        with mock.patch.object(config, 'UI_PORT', 70000):
            with self.assertRaises(ValueError):
                config.validate_ports()


class PruneTests(unittest.TestCase):
    def test_prune_caches_bounds_dicts(self):
        from exitweave.manager import ExitWeaveManager
        mgr = ExitWeaveManager.__new__(ExitWeaveManager)
        mgr.lock = threading.RLock()
        mgr._test_results = {
            'old': {'available': True, 'message': '', 'at': time.time() - 9999},
            'new': {'available': True, 'message': '', 'at': time.time()}}
        mgr._standby_failed_at = {'a': time.time() - 9999, 'b': time.time()}
        mgr.enabled_slots = 1
        mgr._standby_by_slot = {1: ['keep']}
        mgr._standby_at = {'keep': time.time(), 'gone': time.time()}
        with mgr.lock:
            mgr._prune_caches()
        self.assertEqual(list(mgr._test_results), ['new'])
        self.assertEqual(list(mgr._standby_failed_at), ['b'])
        self.assertEqual(list(mgr._standby_at), ['keep'])


class FrontendLowPriorityTests(unittest.TestCase):
    def test_aria_mobile_and_privacy(self):
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        html = (root / 'exitweave/web/index.html').read_text(encoding='utf-8')
        js = (root / 'exitweave/web/app.js').read_text(encoding='utf-8')
        css = (root / 'exitweave/web/style.css').read_text(encoding='utf-8')
        readme = (root / 'README.md').read_text(encoding='utf-8')
        self.assertIn('aria-pressed', html)
        self.assertIn("setAttribute('aria-pressed'", js)
        self.assertIn('@media(max-width:760px)', css)
        self.assertIn('## 隐私说明', readme)
        self.assertIn('ipquery.io', readme)


if __name__ == '__main__':
    unittest.main()
