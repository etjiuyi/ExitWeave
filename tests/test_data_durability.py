import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from exitweave import nodes


def _node(node_id, ip="8.8.8.8", **extra):
    base = {"id": node_id, "hostname": node_id, "ip": ip,
            "ip_type": "unknown", "config": f"remote {ip} 1194 udp"}
    base.update(extra)
    return base


class ManualNodeTtlTests(unittest.TestCase):
    def test_manual_node_survives_pool_ttl(self):
        now = 2_000_000.0
        existing = [_node("manual_old", manual=True, last_seen=now - 30 * 86400),
                    _node("expired", last_seen=now - 73 * 3600)]
        pool = nodes.merge_node_pool(existing, [], now=now)
        self.assertEqual({n["id"] for n in pool}, {"manual_old"})

    def test_refreshed_node_keeps_manual_flag(self):
        now = 2_000_000.0
        existing = [_node("manual_x", manual=True, last_seen=now - 86400)]
        pool = nodes.merge_node_pool(existing, [_node("manual_x")], now=now)
        self.assertTrue(pool[0]["manual"])

    def test_load_pool_keeps_manual_and_skips_bad_records(self):
        now = time.time()
        data = [_node("manual_old", manual=True, last_seen=now - 30 * 86400),
                _node("expired", last_seen=now - 73 * 3600),
                _node("fresh", last_seen=now),
                {"id": "bad", "last_seen": "not-a-number"},
                "garbage", {"no_id": True}]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "node_pool.json")
            path.write_text(json.dumps(data), encoding="utf-8")
            with patch.object(nodes, "NODE_POOL_FILE", path):
                pool = nodes.load_node_pool()
        self.assertEqual({n["id"] for n in pool}, {"manual_old", "fresh"})


class AtomicWriteTests(unittest.TestCase):
    def test_save_pool_atomic_and_no_temp_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "sub", "node_pool.json")
            with patch.object(nodes, "NODE_POOL_FILE", path):
                nodes.save_node_pool([_node("a")])
                nodes.save_node_pool([_node("b")])
            self.assertEqual([n["id"] for n in json.loads(path.read_text())], ["b"])
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_failed_serialize_keeps_original_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "node_pool.json")
            path.write_text('[{"id": "keep"}]', encoding="utf-8")
            with patch.object(nodes, "NODE_POOL_FILE", path):
                nodes.save_node_pool([{"id": object()}])  # 不可序列化
            self.assertEqual(json.loads(path.read_text()), [{"id": "keep"}])
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_deleted_ids_atomic_and_robust_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "deleted_nodes.json")
            with patch.object(nodes, "DELETED_NODES_FILE", path):
                nodes.save_deleted_node_ids({"b", "a"})
                self.assertEqual(nodes.load_deleted_node_ids(), {"a", "b"})
                path.write_text('["a", 123, null, ""]', encoding="utf-8")
                self.assertEqual(nodes.load_deleted_node_ids(), {"a"})
                path.write_text('{"not": "a list"}', encoding="utf-8")
                self.assertEqual(nodes.load_deleted_node_ids(), set())


class ClassificationCacheTests(unittest.TestCase):
    def _enrich_with_cache(self, cache, node_list, query, zh=None):
        saved = {}

        def fake_save(value):
            saved.clear()
            saved.update(value)

        with (
            patch.object(nodes, "load_ip_cache", return_value=cache),
            patch.object(nodes, "save_ip_cache", side_effect=fake_save),
            patch.object(nodes, "query_public_ip", side_effect=query) as query_mock,
            patch.object(nodes, "zh_locations",
                         side_effect=zh or (lambda ips: {ip: "美国" for ip in ips})) as zh_mock,
            patch.object(nodes, "asn_category", return_value=""),
        ):
            nodes.enrich_ip_info(node_list)
        return saved, query_mock, zh_mock

    def test_failed_lookup_negative_cached(self):
        saved, query_mock, _ = self._enrich_with_cache(
            {}, [_node("a")], lambda ip: {})
        self.assertEqual(query_mock.call_count, 1)
        entry = saved["8.8.8.8"]
        self.assertTrue(entry["negative"])
        self.assertEqual(entry["retry_ttl"], nodes.FAILED_RETRY_TTL)
        # 一小时内第二轮：不再打供应商
        _, query_mock2, _ = self._enrich_with_cache(
            saved, [_node("a")], lambda ip: {})
        self.assertEqual(query_mock2.call_count, 0)

    def test_unknown_type_negative_cached_12h(self):
        report = {"ip_type": "unknown", "ip_type_reason": "network_type_unconfirmed",
                  "location": "United States", "asn": "", "owner": "ISP"}
        saved, _, _ = self._enrich_with_cache(
            {}, [_node("a")], lambda ip: dict(report))
        self.assertEqual(saved["8.8.8.8"]["retry_ttl"], nodes.UNKNOWN_RETRY_TTL)
        _, query_mock, _ = self._enrich_with_cache(
            saved, [_node("a")], lambda ip: dict(report))
        self.assertEqual(query_mock.call_count, 0)

    def test_provider_outage_keeps_previous_classification(self):
        old = {"8.8.8.8": {"classification_version": nodes.CLASSIFICATION_VERSION,
                           "cached_at": time.time() - nodes.IP_CACHE_TTL - 10,
                           "ip_type": "hosting", "location": "美国", "asn": "123"}}
        node = _node("a")
        saved, _, _ = self._enrich_with_cache(old, [node], lambda ip: {})
        self.assertEqual(node["ip_type"], "hosting")
        self.assertEqual(saved["8.8.8.8"]["retry_ttl"], nodes.FAILED_RETRY_TTL)

    def test_zh_missing_retries_location_only(self):
        cache = {"8.8.8.8": {"classification_version": nodes.CLASSIFICATION_VERSION,
                             "cached_at": time.time() - 3600, "ip_type": "hosting",
                             "location": "United States", "asn": "123",
                             "zh_missing": True,
                             "zh_checked_at": time.time() - 3600}}
        node = _node("a")
        saved, query_mock, zh_mock = self._enrich_with_cache(
            cache, [node], lambda ip: {},
            zh=lambda ips: {ip: "美国 · 加利福尼亚" for ip in ips})
        self.assertEqual(query_mock.call_count, 0)  # 不重查供应商
        self.assertEqual(zh_mock.call_count, 1)
        self.assertEqual(node["location"], "美国 · 加利福尼亚")
        self.assertFalse(saved["8.8.8.8"]["zh_missing"])

    def test_enrich_single_flight(self):
        calls = []
        cache_store = {}

        def slow_query(ip):
            calls.append(ip)
            time.sleep(0.2)
            return {"ip_type": "hosting", "location": "美国", "asn": "123"}

        def fake_save(value):
            cache_store.clear()
            cache_store.update(value)

        with (
            patch.object(nodes, "load_ip_cache", side_effect=lambda: dict(cache_store)),
            patch.object(nodes, "save_ip_cache", side_effect=fake_save),
            patch.object(nodes, "query_public_ip", side_effect=slow_query),
            patch.object(nodes, "zh_locations",
                         side_effect=lambda ips: {ip: "美国" for ip in ips}),
            patch.object(nodes, "asn_category", return_value=""),
        ):
            threads = [threading.Thread(
                target=nodes.enrich_ip_info, args=([_node(f"n{i}")],))
                for i in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(calls, ["8.8.8.8"])  # 三轮并发只查一次


if __name__ == "__main__":
    unittest.main()
