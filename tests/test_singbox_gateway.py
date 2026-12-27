import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from exitweave import config
from exitweave import protocols as protocols_module
from exitweave.protocols import ProtocolGateway


class FakeProcess:
    def __init__(self, exit_immediately=False):
        self.stdout = iter([])
        self.returncode = 1 if exit_immediately else None
        self.terminated = False
        self._exited = threading.Event()
        if exit_immediately:
            self._exited.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self._exited.wait(timeout)
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.crash(0)

    def kill(self):
        self.crash(-9)

    def crash(self, code=1):
        if self.returncode is None:
            self.returncode = code
        self._exited.set()

    def communicate(self, timeout=None):
        return 'bind: address already in use', None


class SingBoxGatewayTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patcher = patch.object(config, 'DATA_DIR', Path(self.directory.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gateway = ProtocolGateway()
        self.gateway._START_GRACE = 0.05
        self.gateway._RESTART_DELAYS = (0.05, 0.1)
        self.addCleanup(self.gateway.stop)
        self.credentials = self.gateway.new_credentials()
        self.processes = []
        self.exit_next_launch = False
        self.check_fails = False
        self.cert_ready = True

        def fake_popen(*args, **kwargs):
            process = FakeProcess(exit_immediately=self.exit_next_launch)
            self.exit_next_launch = False
            self.processes.append(process)
            return process

        def fake_run(*args, **kwargs):
            if self.check_fails:
                raise subprocess.CalledProcessError(1, args[0], stderr='bad config')
            return subprocess.CompletedProcess(args[0], 0, '', '')

        for patcher in (
            patch.object(protocols_module.shutil, 'which', return_value='/usr/bin/sing-box'),
            patch.object(ProtocolGateway, 'certificate_ready',
                         lambda gateway, domain=None: self.cert_ready),
            patch.object(protocols_module.subprocess, 'Popen', side_effect=fake_popen),
            patch.object(protocols_module.subprocess, 'run', side_effect=fake_run),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def start(self, domain='proxy.example.com', slots=None):
        return self.gateway.start(domain, self.credentials, slots)

    def wait_for(self, predicate, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def test_unchanged_config_does_not_restart(self):
        self.assertEqual(self.start(), '')
        self.assertEqual(self.start(), '')
        self.assertEqual(len(self.processes), 1)
        self.assertFalse(self.processes[0].terminated)
        self.assertTrue(self.gateway.status()['available'])

    def test_validation_failure_keeps_old_gateway_running(self):
        self.assertEqual(self.start(), '')
        self.check_fails = True
        error = self.start('other.example.com')
        self.assertIn('校验失败', error)
        self.assertIn('旧协议服务继续运行', error)
        self.assertEqual(len(self.processes), 1)
        self.assertFalse(self.processes[0].terminated)
        self.assertTrue(self.gateway.status()['available'])
        self.assertEqual(self.gateway.status()['domain'], 'proxy.example.com')

    def test_missing_certificate_keeps_old_gateway_running(self):
        self.assertEqual(self.start(), '')
        self.cert_ready = False
        error = self.start('other.example.com')
        self.assertIn('证书', error)
        self.assertFalse(self.processes[0].terminated)
        self.assertTrue(self.gateway.status()['available'])

    def test_changed_config_switches_after_validation(self):
        self.assertEqual(self.start(), '')
        slots = [{'slot': 1, 'interface': 'tun0', 'credentials': self.credentials},
                 {'slot': 2, 'interface': 'tun1', 'credentials': self.credentials}]
        self.assertEqual(self.start(slots=slots), '')
        self.assertEqual(len(self.processes), 2)
        self.assertTrue(self.processes[0].terminated)
        self.assertTrue(self.gateway.status()['available'])

    def test_launch_failure_rolls_back_to_old_gateway(self):
        self.assertEqual(self.start(), '')
        self.exit_next_launch = True
        error = self.start('other.example.com')
        self.assertIn('已恢复旧协议服务', error)
        self.assertEqual(len(self.processes), 3)  # old, failed new, rollback
        self.assertTrue(self.gateway.status()['available'])
        self.assertEqual(self.gateway.status()['domain'], 'proxy.example.com')

    def test_crash_restarts_automatically(self):
        self.assertEqual(self.start(), '')
        self.processes[0].crash()
        self.assertTrue(self.wait_for(lambda: len(self.processes) == 2))
        self.assertTrue(self.wait_for(lambda: self.gateway.status()['available']))
        self.assertEqual(self.gateway.status()['error'], '')

    def test_intentional_stop_does_not_resurrect(self):
        self.assertEqual(self.start(), '')
        self.gateway.stop()
        time.sleep(0.3)
        self.assertEqual(len(self.processes), 1)
        self.assertFalse(self.gateway.status()['available'])
        self.assertFalse(self.gateway.status()['restarting'])

    def test_failed_start_during_pending_restart_still_retries(self):
        self.gateway._RESTART_DELAYS = (0.2, 0.05)
        self.assertEqual(self.start(), '')
        self.processes[0].crash()
        self.assertTrue(self.wait_for(
            lambda: not self.gateway.status()['available']))
        self.exit_next_launch = True
        self.assertNotEqual(self.start(), '')
        # Pending crash-restart hands over; a later retry succeeds.
        self.assertTrue(self.wait_for(lambda: len(self.processes) >= 3))
        self.assertTrue(self.wait_for(lambda: self.gateway.status()['available']))

    def test_same_config_relaunches_when_process_dead(self):
        self.gateway._RESTART_DELAYS = (30.0,)
        self.assertEqual(self.start(), '')
        self.processes[0].crash()
        self.assertTrue(self.wait_for(
            lambda: not self.gateway.status()['available']))
        self.assertEqual(self.start(), '')
        self.assertEqual(len(self.processes), 2)
        self.assertTrue(self.gateway.status()['available'])


if __name__ == '__main__':
    unittest.main()
