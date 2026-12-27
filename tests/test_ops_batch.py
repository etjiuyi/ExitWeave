import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from exitweave import config
from exitweave.protocols import ProtocolGateway
from exitweave.update import UpdateManager

ROOT = Path(__file__).resolve().parent.parent


def not_after(days):
    when = datetime.now(timezone.utc) + timedelta(days=days)
    return {'notAfter': when.strftime('%b %d %H:%M:%S %Y GMT')}


class UpdateRollbackTests(unittest.TestCase):
    def _manager(self, directory, healthy):
        manager = UpdateManager(repo_dir=Path(directory))
        manager._validate_repository = lambda: None
        manager._validate_candidate = lambda target: None
        manager._run = lambda *a, **k: ''
        manager._health_check = lambda: next(healthy)
        calls = []
        previous, target = 'a' * 40, 'b' * 40
        state = {'head': previous}

        def fake_git(*args, **kwargs):
            calls.append(args)
            if args[:2] == ('rev-parse', 'HEAD'):
                return state['head']
            if args[:2] == ('rev-parse', 'FETCH_HEAD'):
                return target
            if 'merge' in args:
                state['head'] = target
            if 'reset' in args:
                state['head'] = previous
            return ''

        manager._git = fake_git
        return manager, calls, previous, target

    def test_failed_health_check_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            manager, calls, previous, target = self._manager(
                directory, iter([False, True]))
            self.assertEqual(manager.run_worker(target, previous), 1)
            self.assertTrue(any('reset' in c and previous in c for c in calls))
            status = json.loads(manager.status_file.read_text())
            self.assertEqual(status['state'], 'failed')
            self.assertIn('已自动回滚', status['message'])

    def test_healthy_update_succeeds_without_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            manager, calls, previous, target = self._manager(
                directory, iter([True]))
            self.assertEqual(manager.run_worker(target, previous), 0)
            self.assertFalse(any('reset' in c for c in calls))
            status = json.loads(manager.status_file.read_text())
            self.assertEqual(status['state'], 'succeeded')
            self.assertIn('健康检查通过', status['message'])


class CertificateStatusTests(unittest.TestCase):
    def _gateway(self, directory):
        live = Path(directory) / 'panel.example.com'
        live.mkdir(parents=True)
        (live / 'fullchain.pem').write_text('cert')
        (live / 'privkey.pem').write_text('key')
        return ProtocolGateway()

    def test_expired_certificate_is_not_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            gateway = self._gateway(directory)
            with patch.object(config, 'LETSENCRYPT_LIVE_DIR', Path(directory)), \
                    patch('ssl._ssl._test_decode_cert', return_value=not_after(-1)):
                status = gateway.certificate_status('panel.example.com')
                self.assertTrue(status['expired'])
                self.assertFalse(status['ready'])
                self.assertFalse(gateway.certificate_ready('panel.example.com'))

    def test_expiring_soon_warns_but_stays_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            gateway = self._gateway(directory)
            with patch.object(config, 'LETSENCRYPT_LIVE_DIR', Path(directory)), \
                    patch('ssl._ssl._test_decode_cert', return_value=not_after(10)):
                status = gateway.certificate_status('panel.example.com')
                self.assertTrue(status['ready'])
                self.assertTrue(status['expiring_soon'])
                self.assertIn('自动续期', status['error'])

    def test_missing_certificate(self):
        with tempfile.TemporaryDirectory() as directory:
            gateway = ProtocolGateway()
            with patch.object(config, 'LETSENCRYPT_LIVE_DIR', Path(directory)):
                status = gateway.certificate_status('panel.example.com')
                self.assertFalse(status['ready'])
                self.assertIn('尚未申请', status['error'])


class OpsScriptsTests(unittest.TestCase):
    def test_preflight_os_gate(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'preflight', ROOT / 'scripts' / 'vps_preflight.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertFalse(module.supported_os(
            {'ID': 'ubuntu', 'VERSION_ID': '20.04'})[0])
        self.assertTrue(module.supported_os(
            {'ID': 'ubuntu', 'VERSION_ID': '24.04'})[0])
        self.assertFalse(module.supported_os(
            {'ID': 'debian', 'VERSION_ID': '11'})[0])
        self.assertTrue(module.supported_os(
            {'ID': 'debian', 'VERSION_ID': '12'})[0])

    def test_install_preserves_settings_and_health_gates(self):
        install = (ROOT / 'install.sh').read_text()
        # Re-run keeps domain/host instead of clearing/widening.
        self.assertIn('panel_domain="$existing_panel_domain"', install)
        self.assertIn('host = values.get("EXITWEAVE_UI_HOST", "") or "::"', install)
        self.assertNotIn('host = "::"\n', install.replace(
            'or "::"', ''))
        self.assertIn('健康检查未通过', install)
        self.assertIn('certbot.timer', install)
        self.assertIn('exitweave-backup', install)
        self.assertIn('exitweave-uninstall', install)
        # Unit change backs up instead of refusing the upgrade.
        self.assertIn('unit_backup=', install)

    def test_backup_uninstall_scripts_parse(self):
        for name in ('install.sh', 'scripts/exitweave-backup',
                     'scripts/exitweave-uninstall'):
            result = subprocess.run(['bash', '-n', str(ROOT / name)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        backup = (ROOT / 'scripts' / 'exitweave-backup').read_text()
        self.assertIn('chmod 600 "$archive"', backup)
        self.assertIn('拒绝恢复', backup)
        uninstall = (ROOT / 'scripts' / 'exitweave-uninstall').read_text()
        self.assertIn('--purge', uninstall)


if __name__ == '__main__':
    unittest.main()
