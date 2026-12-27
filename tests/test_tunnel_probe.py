import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from exitweave import tunnel as tunnel_mod
from exitweave.manager import ExitWeaveManager
from exitweave.tunnel import TunnelError, TunnelManager

CONFIG = "client\ndev tun\nproto udp\nremote 203.0.113.7 1194\n"


def fake_popen(log_text):
    def popen(cmd, **kwargs):
        log_path = cmd[cmd.index("--log") + 1]
        Path(log_path).write_text(log_text, encoding="utf-8")
        process = Mock()
        process.poll.return_value = None
        return process
    return popen


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.tunnel = TunnelManager()

    def probe(self, log_text, exit_ip="203.0.113.7", node=None):
        node = node or {"id": "n1", "ip": "203.0.113.7", "config": CONFIG}
        with patch.object(tunnel_mod.subprocess, "Popen",
                          side_effect=fake_popen(log_text)), \
                patch.object(tunnel_mod, "_fetch_exit_ip",
                             return_value=exit_ip), \
                patch.object(tunnel_mod.time, "sleep", lambda s: None):
            return self.tunnel.probe_node(node)

    def test_available_requires_exit_ip_match(self):
        result = self.probe("Initialization Sequence Completed\n")
        self.assertTrue(result["ok"])
        self.assertEqual(result["exit_ip"], "203.0.113.7")

    def test_exit_ip_mismatch_is_unavailable(self):
        result = self.probe("Initialization Sequence Completed\n",
                            exit_ip="198.51.100.9")
        self.assertFalse(result["ok"])
        self.assertIn("不一致", result["message"])

    def test_no_exit_ip_is_unavailable_even_if_handshake_ok(self):
        result = self.probe("Initialization Sequence Completed\n",
                            exit_ip="")
        self.assertFalse(result["ok"])
        self.assertIn("出口 IP 验证失败", result["message"])

    def test_auth_failed_fails_fast(self):
        result = self.probe("AUTH: Received control message: AUTH_FAILED\n")
        self.assertFalse(result["ok"])
        self.assertIn("AUTH_FAILED", result["message"])

    def test_restart_after_completion_is_unavailable(self):
        result = self.probe(
            "Initialization Sequence Completed\n"
            "SIGUSR1 received, process restarting\n")
        self.assertFalse(result["ok"])

    def test_tcp_remote_unreachable_fails_without_openvpn(self):
        node = {"id": "n2", "ip": "203.0.113.8",
                "config": "client\nproto tcp\nremote 203.0.113.8 443\n"}
        with patch.object(tunnel_mod.socket, "create_connection",
                          side_effect=OSError("timed out")), \
                patch.object(tunnel_mod.subprocess, "Popen") as popen:
            result = self.tunnel.probe_node(node)
        self.assertFalse(result["ok"])
        self.assertIn("远程端口不可达", result["message"])
        popen.assert_not_called()

    def test_probe_and_connect_share_config_builder(self):
        built = tunnel_mod._build_tunnel_config(CONFIG, "tun90")
        self.assertIn("dev tun90\nroute-nopull\nconnect-timeout 10\n", built)
        # Pushed script/route options are ignored (S1 whitelist).
        self.assertIn('pull-filter ignore "route"', built)
        self.assertIn("script-security 0", built)
        # exactly one dev line (the node's own dev tun is stripped)
        self.assertEqual(built.count("\ndev "), 1)

    def test_verify_egress_strict(self):
        with patch.object(tunnel_mod, "_fetch_exit_ip", return_value=""):
            with self.assertRaises(TunnelError):
                tunnel_mod._verify_egress("tun90", "203.0.113.7")
        with patch.object(tunnel_mod, "_fetch_exit_ip",
                          return_value="203.0.113.7"):
            self.assertEqual(
                tunnel_mod._verify_egress("tun90", "203.0.113.7"),
                "203.0.113.7")


class TestResultExpiryTests(unittest.TestCase):
    def test_stale_result_not_in_snapshot(self):
        manager = ExitWeaveManager()
        manager._record_test_result("fresh", True, "ok")
        manager._test_results["stale"] = {
            "available": True, "message": "old",
            "at": time.time() - manager._test_result_ttl - 1}
        results = manager.snapshot()["test_results"]
        self.assertIn("fresh", results)
        self.assertNotIn("stale", results)

    def test_manual_test_not_blocked_by_standby_probing(self):
        manager = ExitWeaveManager()
        manager.nodes = [{"id": "n1", "hostname": "h", "config": CONFIG}]
        manager._standby_probing = True
        manager.tunnel.probe_node = lambda node: {"ok": True, "message": "ok"}
        result = manager.test_node("n1")
        self.assertEqual(result["node_id"], "n1")
        for _ in range(100):
            if manager._testing_node_id is None:
                break
            time.sleep(0.01)
        self.assertTrue(manager._test_results["n1"]["available"])


if __name__ == "__main__":
    unittest.main()
