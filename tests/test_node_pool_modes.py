from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch

import vpngate_manager as manager
from vpngate_app import storage, web_api


class NodePoolModeTests(unittest.TestCase):
    @staticmethod
    def node(node_id: str, country: str, latency: int, **changes) -> dict:
        return {
            "id": node_id,
            "country": country,
            "probe_status": manager.NODE_STATUS_AVAILABLE,
            "latency_source": manager.LATENCY_SOURCE,
            "latency_ms": latency,
            "ip_type": "hosting",
            "score": 100,
            **changes,
        }

    def test_default_region_mode_keeps_per_country_quotas_and_residential_reservation(self):
        nodes = [
            self.node("jp-fast", "Japan", 10),
            self.node("jp-home", "Japan", 300, ip_type="residential"),
            self.node("ca-down", "Canada", 0, probe_status=manager.NODE_STATUS_UNAVAILABLE),
        ]
        default, _ = manager.merge_node_cache([], nodes, 1)
        regional, _ = manager.merge_node_cache([], nodes, 1, mode="region")
        self.assertEqual({n["id"] for n in default}, {"jp-home", "ca-down"})
        self.assertEqual([n["id"] for n in default], [n["id"] for n in regional])

    def test_global_limit_ranks_by_latency_then_score_across_countries(self):
        existing = [
            self.node("jp-fast", "Japan", 10, score=1),
            self.node("ca-low", "Canada", 20, score=50),
            self.node("jp-high", "Japan", 20, score=500),
        ]
        fetched = [self.node("new-home", "Canada", 80, score=1000, ip_type="residential")]
        selected, _ = manager.merge_node_cache(existing, fetched, 2, mode="global")
        self.assertCountEqual([n["id"] for n in selected], ["jp-fast", "jp-high"])

    def test_global_shortage_never_fills_with_unmeasured_or_failed_nodes(self):
        nodes = [
            self.node("ok", "Japan", 100),
            self.node("legacy", "Japan", 1, latency_source="ping"),
            self.node("zero", "Canada", 0),
            self.node("negative", "Canada", -1),
            self.node("down", "Canada", 1, probe_status=manager.NODE_STATUS_UNAVAILABLE),
            self.node("pending", "Japan", 1, probe_status=manager.NODE_STATUS_QUEUED),
        ]
        selected, _ = manager.merge_node_cache([], nodes, 20, mode="global")
        self.assertEqual([n["id"] for n in selected], ["ok"])
        empty, _ = manager.merge_node_cache([], nodes[1:], 20, mode="global")
        self.assertEqual(empty, [])

    def test_global_protected_usable_nodes_count_towards_limit_and_offline_nodes_are_extra(self):
        nodes = [
            self.node("active", "Japan", 500, active=True),
            self.node("fixed", "Canada", 400),
            self.node("fixed-down", "Canada", 0, probe_status=manager.NODE_STATUS_UNAVAILABLE),
            self.node("fast", "Japan", 10),
            self.node("second", "Canada", 20),
        ]
        selected, _ = manager.merge_node_cache([], nodes, 3, {"fixed", "fixed-down"}, mode="global")
        self.assertCountEqual([n["id"] for n in selected], ["active", "fixed", "fixed-down", "fast"])

    def test_global_deduplicates_ids_before_counting_slots(self):
        existing = [self.node("shared", "Japan", 10)]
        fetched = [self.node("shared", "Japan", 10), self.node("other", "Canada", 20)]
        selected, _ = manager.merge_node_cache(existing, fetched, 2, mode="global")
        self.assertCountEqual([n["id"] for n in selected], ["shared", "other"])

    def test_global_protection_can_exceed_target_and_ignores_stale_ids(self):
        nodes = [self.node(str(i), "Japan", i) for i in range(1, 5)]
        selected, stats = manager.merge_node_cache([], nodes, 1, {"2", "4", "absent"}, mode="global")
        self.assertEqual([n["id"] for n in selected], ["2", "4"])
        self.assertEqual(stats["capacity"], 1)
        self.assertEqual(stats["available_count"], 2)
        selected, _ = manager.merge_node_cache([], nodes, 1, {"absent"}, mode="global")
        self.assertEqual([n["id"] for n in selected], ["1"])

    def test_global_empty_pool_still_has_a_target(self):
        selected, stats = manager.merge_node_cache([], [], 200, mode="global")
        self.assertEqual(selected, [])
        self.assertEqual(stats["capacity"], 200)
        self.assertEqual(stats["available_count"], 0)

    def test_global_limit_can_exceed_maximum_regional_limit(self):
        nodes = [self.node(str(i), "Japan", i) for i in range(1, 204)]
        selected, _ = manager.merge_node_cache([], nodes, 201, mode="global")
        self.assertEqual(len(selected), 201)
        self.assertEqual(max(n["latency_ms"] for n in selected), 201)


class NodePoolConfigTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(storage, "DATA_DIR", directory))
        self.path = directory / "ui_auth.json"

    def assert_settings(self, mode: str, region: int, total: int) -> None:
        loaded = storage.load_ui_config()
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        for config in (loaded, saved):
            self.assertEqual(config["node_pool_mode"], mode)
            self.assertEqual(config["region_node_limit"], region)
            self.assertEqual(config["global_node_limit"], total)
            self.assertNotIn("node_cache_size", config)

    def test_new_and_legacy_configs_default_to_region(self):
        self.assert_settings("region", 10, 200)
        storage.save_ui_config({"node_cache_size": 555, "region_node_limit": 19})
        self.assert_settings("region", 19, 200)

    def test_switching_modes_preserves_both_limits_including_boundaries(self):
        for region, total in ((1, 1), (200, 2000)):
            with self.subTest(region=region, total=total):
                storage.update_ui_config(lambda config: config.update(
                    node_pool_mode="global", region_node_limit=region, global_node_limit=total,
                ))
                self.assert_settings("global", region, total)
                storage.update_ui_config(lambda config: config.update(node_pool_mode="region"))
                self.assert_settings("region", region, total)

    def test_invalid_mode_and_limits_are_normalized_on_disk(self):
        storage.save_ui_config({"node_pool_mode": "unknown", "region_node_limit": 12, "global_node_limit": 800})
        self.assert_settings("region", 12, 800)
        for region, total in ((0, 0), (201, 2001), ("bad", None)):
            with self.subTest(region=region, total=total):
                storage.save_ui_config({
                    "node_pool_mode": "global", "region_node_limit": region, "global_node_limit": total,
                })
                self.assert_settings("global", 10, 200)


class NodePoolSettingsAPITests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(storage, "DATA_DIR", directory))
        self.enterContext(patch.object(manager, "STATE_FILE", directory / "state.json"))
        self.enterContext(patch.object(manager, "active_sessions", {"test": time.time() + 60}))
        self.enterContext(patch.object(manager.proxy_server, "set_proxy_credentials"))
        self.enterContext(patch.object(manager, "read_nodes", return_value=[
            NodePoolModeTests.node("a", "Japan", 12),
            NodePoolModeTests.node("b", "Canada", 0, probe_status="unavailable"),
        ]))
        self.resized = threading.Event()
        self.enterContext(patch.object(manager, "resize_node_cache_when_idle", self.resized.set))
        storage.update_ui_config(lambda c: c.update(username="tester", secret_path="test-api"))
        self.enterContext(patch.object(web_api, "APP", manager, create=True))
        self.enterContext(patch.object(web_api.Handler, "log_message"))
        server = self.enterContext(HTTPServer(("127.0.0.1", 0), web_api.Handler))
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)

    def request(self, endpoint="settings", status=200, **changes):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        body = json.dumps(dict(username="tester", secret_path="test-api", **changes)) if changes else None
        try:
            connection.request("POST" if changes else "GET", "/test-api/api/" + endpoint,
                               body=body, headers={"Cookie": "session=test"})
            response = connection.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, status, result.get("error"))
            return result
        finally:
            connection.close()

    def test_switch_roundtrip_counts_and_legacy_save(self):
        self.assertEqual(self.request()["node_cache_size"], 20)
        self.request(global_node_limit=123)
        self.assertFalse(self.resized.is_set())
        result = self.request(node_pool_mode="global")
        self.assertEqual(result["global_node_limit"], 123)
        self.assertTrue(self.resized.wait(2))
        self.resized.clear()
        self.request(region_node_limit=5)
        self.assertFalse(self.resized.is_set())
        for endpoint in ("settings", "dashboard"):
            data = self.request(endpoint)
            self.assertEqual(data["node_pool_mode"], "global")
            self.assertEqual(data["region_node_limit"], 5)
            self.assertEqual(data["global_node_limit"], 123)
            self.assertEqual(data["node_cache_size"], 123)
            self.assertEqual(data["node_cache_count"], 2)
            self.assertEqual(data["available_node_count"], 1)
        self.request(node_pool_mode="region")
        self.assertTrue(self.resized.wait(2))
        self.assertEqual(self.request()["node_cache_size"], 10)
        self.assertEqual(self.request()["global_node_limit"], 123)

    def test_invalid_pool_settings_fail_without_persisting_or_resizing(self):
        before = storage.load_ui_config()
        for key, invalid in (
            ("node_pool_mode", ["", None, "invalid", []]),
            ("global_node_limit", [0, 2001, "bad", None, 1.5, True]),
            ("region_node_limit", [0, 201, "bad"]),
        ):
            for value in invalid:
                with self.subTest(key=key, value=value):
                    self.assertFalse(self.request(status=400, **{key: value})["ok"])
        self.assertEqual(storage.load_ui_config(), before)
        self.assertFalse(self.resized.is_set())
