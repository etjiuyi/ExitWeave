import json, pathlib, unittest
from exitweave.protocols import clash_subscription, singbox_subscription, surge_subscription

APP = pathlib.Path('exitweave/web/app.js').read_text(encoding='utf-8')
def entries(*labels):
    return [{'label': x, 'credentials': {'vless_uuid':'u','vmess_uuid':'u','trojan_password':'p'},
             'socks': {'port':20000,'username':'a','password':'b'}} for x in labels]

class SubscriptionNames(unittest.TestCase):
    def test_surge_injection_and_duplicates(self):
        out = surge_subscription('example.com','vless',entries('日本\n[MITM]\nhostname = *','日本','日本','a=b,c'))
        self.assertNotIn('\n[MITM]', out)
        self.assertEqual(out.count('[Proxy]'),1)
        names=[l.split(' = ')[0] for l in out.splitlines() if ' = vless,' in l]
        self.assertEqual(len(names),len(set(names)))
        self.assertTrue(all('=' not in n and ',' not in n for n in names))
    def test_clash_singbox_duplicates(self):
        clash=clash_subscription('example.com','socks5',entries('日本','日本'))
        self.assertIn('日本-SOCKS5 2',clash); self.assertIn('udp: false',clash)
        doc=json.loads(singbox_subscription('example.com','vless',entries('日本','日本')))
        tags=[o['tag'] for o in doc['outbounds']]
        self.assertEqual(len(tags),len(set(tags)))

class Frontend(unittest.TestCase):
    def test_polling_no_rebuild_and_coalesce(self):
        self.assertIn('rowsEl.dataset?.html === rowsHtml',APP)
        self.assertIn('state.refreshInFlight',APP)
        self.assertIn('document.hidden',APP)
    def test_rollback_and_cert_timeout(self):
        self.assertIn('收藏失败',APP); self.assertIn('pendingDelete.delete(nodeId)',APP)
        self.assertIn('timeoutMs: 300000',APP)
