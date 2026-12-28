from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import vpngate_manager as manager
from vpngate_app import node_testing, storage


def node(index):
    return {
        "id": f"n{index}", "country": "Canada", "config_text": f"config{index}",
        "latency_ms": index + 1, "latency_source": manager.LATENCY_SOURCE,
        "probe_status": "available", "probed_at": 100,
    }


class TemporaryPool(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "nodes.json"
        self.progress = self.root / "nodes.progress.jsonl"
        for module in (storage, manager, node_testing):
            self.enterContext(patch.object(module, "NODES_FILE", self.path))
        for module in (storage, manager):
            self.enterContext(patch.object(module, "DATA_DIR", self.root))
        for module in (manager, node_testing):
            self.enterContext(patch.object(module, "CONFIG_DIR", self.root / "configs"))
        self.enterContext(patch.object(manager, "STATE_FILE", self.root / "state.json"))
        for attr in ("_nodes_cache", "_nodes_by_id", "_nodes_cache_signature", "_nodes_flat", "_nodes_revision"):
            self.enterContext(patch.object(storage, attr, getattr(storage, attr)))
        storage.write_json(self.path, [node(i) for i in range(5)])


class StorageTests(TemporaryPool):
    def test_only_new_results_are_checkpointed_and_replayed_once(self):
        original = self.path.read_bytes()
        revision = storage.nodes_revision()
        storage.checkpoint_node_results({"n1": {"latency_ms": 33, "config_text": "wrong"}})
        storage.checkpoint_node_results({"n2": {"probe_status": "unavailable", "latency_ms": 0}})
        self.assertEqual(self.path.read_bytes(), original)
        self.assertNotIn(b"config_text", self.progress.read_bytes())
        self.assertNotIn(b"n1", self.progress.read_bytes().splitlines()[1])
        self.assertGreater(storage.nodes_revision(), revision)
        # Emulate a process dying partway through the last append.
        with self.progress.open("ab") as stream:
            stream.write(b'{"base":[')
        storage._nodes_cache = None
        restored = storage.read_nodes()
        self.assertEqual(restored[1]["latency_ms"], 33)
        self.assertEqual(restored[1]["config_text"], "config1")
        self.assertEqual(restored[2]["probe_status"], "unavailable")
        self.assertEqual(storage.cached_node_count(), 5)
        storage.write_json(self.path, restored)
        self.assertFalse(self.progress.exists())
        self.assertEqual(json.loads(self.path.read_text()), restored)

    def test_replaced_file_does_not_inherit_progress(self):
        storage.checkpoint_node_results({"n0": {"latency_ms": 999}})
        previous = storage.nodes_revision()
        replacement = self.root / "new.json"
        replacement.write_text(json.dumps([node(0)]))
        replacement.replace(self.path)
        self.assertGreater(storage.nodes_revision(), previous)
        self.assertEqual(storage.read_nodes(), [node(0)])

    def test_read_error_does_not_publish_empty_or_partial_cache(self):
        storage.checkpoint_node_results({"n0": {"latency_ms": 100}})
        storage._nodes_cache = None
        with patch.object(Path, "read_text", side_effect=PermissionError("busy")):
            with self.assertRaises(PermissionError):
                storage.read_nodes()
        self.assertEqual(storage.read_nodes()[0]["latency_ms"], 100)
        storage._nodes_cache = None
        original = Path.open

        def read(path, *args, **kwargs):
            if path == self.progress:
                raise OSError("checkpoint temporarily inaccessible")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", read):
            with self.assertRaises(OSError):
                storage.read_nodes()
        self.assertEqual(storage.read_nodes()[0]["latency_ms"], 100)

    def test_nested_values_never_alias_callers(self):
        rows = [dict(node(0), tags=[{"a": 1}])]
        storage.write_json(self.path, rows)
        rows[0]["tags"][0]["a"] = 2
        copy = storage.read_nodes()
        copy[0]["tags"][0]["a"] = 3
        self.assertEqual(storage.read_nodes()[0]["tags"], [{"a": 1}])

    def test_node_revision_covers_runtime_and_batch_changes(self):
        runtime = dict(manager.proxy_slots_runtime[0], active_node_id="n0")
        self.enterContext(patch.object(manager, "proxy_slots_runtime", [runtime]))
        running = self.enterContext(patch.object(manager, "slot_process_running", return_value=False))
        initial = manager.public_nodes_revision(0)
        self.assertEqual(initial, manager.public_nodes_revision(0))
        running.return_value = True
        connected = manager.public_nodes_revision(0)
        self.assertNotEqual(initial, connected)
        self.addCleanup(node_testing.clear_batch_probe_statuses)
        node_testing.set_batch_probe_status("n1", "testing")
        testing = manager.public_nodes_revision(0)
        self.assertNotEqual(connected, testing)
        node_testing.clear_batch_probe_statuses()
        self.assertNotEqual(testing, manager.public_nodes_revision(0))


class NodePoolWorkflowTests(TemporaryPool):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.multiple(
            manager, proxy_slots_runtime=[dict(slot) for slot in manager.proxy_slots_runtime],
            maintenance_lock=threading.Lock(), initial_node_pool_test_done=True,
            maintenance_pool=None, maintenance_failures={}, maintenance_error="",
            reserved_node_slots={}, active_proxy_connection_operations=0,
        ))
        self.enterContext(patch.object(manager, "log_to_json"))

    def test_refresh_applies_latest_policy_to_all_candidates_after_probing(self):
        storage.update_ui_config(lambda c: c.update(region_node_limit=1, max_scan_rows=300))
        candidates = [dict(node(i), country="Canada" if i % 2 == 0 else "Japan") for i in range(255)]
        batch = manager.test_multiple_nodes

        def probe(row, cancel):
            index = int(row["id"][1:])
            if index >= 240:
                return dict(node(index), probe_status="unavailable", latency_ms=0)
            return node(index)

        def switch_during_batch(ids, workers):
            self.assertEqual(len(ids), 255)
            self.assertEqual(len(storage.read_nodes()), 255)
            storage.update_ui_config(lambda c: c.update(node_pool_mode="global"))
            batch(ids, workers)
            manager._record_node_failure("n0", "live timeout")
            manager.reserved_node_slots["n238"] = 0
            for slot, fixed in ((1, "n239"), (2, "n253")):
                storage.update_ui_config(lambda c: c["proxy_slots"][slot].update(
                    switch_mode="fixed", last_node_id=fixed,
                ))

        with patch.object(manager, "fetch_candidates", return_value=candidates) as fetch, \
             patch.object(manager, "test_multiple_nodes", side_effect=switch_during_batch), \
             patch.object(node_testing, "_probe_batch_node", side_effect=probe), \
             patch.object(node_testing.vpn_utils, "enrich_ip_info"):
            manager.multi_maintain_nodes(force=True)
        fetch.assert_called_once_with(300)
        rows = storage.read_nodes()
        self.assertEqual({n["id"] for n in rows}, {f"n{i}" for i in range(1, 199)} | {"n238", "n239", "n253"})
        self.assertTrue(all("_pool_origin" not in n for n in rows))
        self.assertFalse(self.progress.exists())
        dashboard = manager.multi_dashboard_state()
        self.assertEqual(dashboard["available_node_count"], 200)
        self.assertEqual(dashboard["node_cache_count"], 201)
        self.assertEqual(dashboard["node_cache_size"], 200)
        self.assertEqual(dashboard["last_fetch_candidate_count"], 255)
        self.assertEqual(manager.get_state()["node_pool_mode"], "global")

    def test_resize_waits_for_latest_settings_and_pending_nodes_finish(self):
        rows = storage.read_nodes()
        rows[-1].update(probe_status="queued", latency_ms=0)
        storage.write_json(self.path, rows)
        storage.update_ui_config(lambda c: c.update(region_node_limit=1))
        with patch.object(manager, "wait_for_proxy_connections", side_effect=lambda:
                          storage.update_ui_config(lambda c: c.update(node_pool_mode="global", global_node_limit=3))):
            manager.resize_node_cache_when_idle()
        self.assertEqual({n["id"] for n in storage.read_nodes()}, {"n0", "n1", "n2", "n4"})
        with patch.object(node_testing, "_probe_batch_node", return_value=dict(node(4), latency_ms=1)), \
             patch.object(node_testing.vpn_utils, "enrich_ip_info"):
            manager.continue_pending_node_tests()
        self.assertEqual({n["id"] for n in storage.read_nodes()}, {"n0", "n1", "n4"})
        storage.update_ui_config(lambda c: c.update(node_pool_mode="region"))
        manager.resize_node_cache_when_idle()
        self.assertEqual(len(storage.read_nodes()), 1)

    def test_global_refresh_failure_and_cancellation_keep_local_nodes(self):
        storage.update_ui_config(lambda c: c.update(node_pool_mode="global", global_node_limit=2))
        before = storage.read_nodes()
        for response in ([], RuntimeError("offline"), [node(7)]):
            with self.subTest(response=response), \
                 patch.object(manager, "fetch_candidates", side_effect=[response]), \
                 patch.object(manager, "test_multiple_nodes") as batch:
                if response == [node(7)]:
                    batch.side_effect = manager.NodeTestCancelled("cancel")
                manager.multi_maintain_nodes(force=True)
                self.assertEqual(storage.read_nodes(), before)
                self.assertFalse(manager.maintenance_lock.locked())


class SlotSchedulerTests(TemporaryPool):
    def setUp(self):
        super().setUp()
        self.slots = [dict(item) for item in manager.proxy_slots_runtime]
        self.enterContext(patch.multiple(
            manager, proxy_slots_runtime=self.slots, initial_node_pool_test_done=True,
            maintenance_pool=None, maintenance_failures={}, exit_check_backoff={}, reserved_node_slots={},
            maintenance_lock=threading.Lock(), active_proxy_connection_operations=0,
        ))
        for attr in ("log_to_json", "setup_slot_policy_routing", "cleanup_slot_policy_routing",
                     "sample_traffic_slot", "stop_process"):
            self.enterContext(patch.object(manager, attr))
        self.enterContext(patch.object(manager, "slot_process_running",
                                       side_effect=lambda i: self.slots[i].get("process") is not None))
        self.start = self.enterContext(patch.object(manager, "run_openvpn_until_ready",
                                                   side_effect=lambda *a, **kw: (True, "ready", object())))
        self.ip = self.enterContext(patch.object(manager, "check_proxy_slot_health",
                                                return_value={"ok": True, "ip": "192.0.2.1"}))
        self.latency = self.enterContext(patch.object(manager, "measure_proxy_http_latency",
                                                     return_value=(True, 99, "ok")))
        self.invalidate = self.enterContext(patch.object(manager.proxy_server, "invalidate_dns_cache"))
        self.config = manager.load_ui_config()

    def test_same_stale_snapshot_does_not_reconnect_failed_nodes(self):
        rows = [node(i) for i in range(3)]
        storage.write_json(self.path, rows)
        self.start.side_effect = lambda *a, **kw: (False, "failure", None)
        with patch("builtins.print"):
            for i in range(5):
                manager.ensure_proxy_slot(i, rows, self.config)
        self.assertEqual(self.start.call_count, 3)
        self.assertEqual({n["probe_status"] for n in storage.read_nodes()}, {"unavailable"})
        self.assertEqual(manager.reserved_node_slots, {})
        self.assertEqual(manager.active_proxy_connection_operations, 0)

    def test_transient_exit_service_failure_has_bounded_retry_and_manual_override(self):
        rows = [node(0)]
        storage.write_json(self.path, rows)
        self.ip.return_value = {"ok": False, "error": "ip timeout"}
        with patch("builtins.print"):
            for i in range(5):
                manager.ensure_proxy_slot(i, rows, self.config)
        self.assertEqual(self.ip.call_count, 1)
        self.assertEqual(storage.read_nodes()[0]["probe_status"], "available")
        self.assertFalse(self.slots[2]["waiting_node_refresh"])
        manager.exit_check_backoff["n0"] = time.monotonic() - 1
        with self.assertRaisesRegex(RuntimeError, "ip timeout"):
            manager.connect_proxy_slot(0, "n0")
        self.ip.return_value = {"ok": True}
        manager.connect_proxy_slot(0, "n0", update_preference=True)
        self.assertEqual(self.ip.call_count, 3)
        self.assertFalse(manager.exit_check_backoff)

    def test_disjoint_handshakes_overlap_and_keep_selections(self):
        barrier = threading.Barrier(5, timeout=3)

        def start(path, **kwargs):
            index = int(kwargs["dev"][3:])
            self.assertEqual(Path(path).read_text(), f"config{index}")
            barrier.wait()
            return True, "ready", object()

        self.start.side_effect = start
        with ThreadPoolExecutor(5) as pool:
            futures = [pool.submit(manager.connect_proxy_slot, i, f"n{i}") for i in range(5)]
            for future in futures:
                future.result(timeout=5)
        self.assertEqual(manager.reserved_node_slots, {})
        self.assertEqual([slot["last_node_id"] for slot in manager.load_ui_config()["proxy_slots"]],
                         [f"n{i}" for i in range(5)])
        for interface in manager.PROXY_INTERFACES:
            self.assertEqual(sum(call.args == (interface,) for call in self.invalidate.call_args_list), 2)

    def test_no_duplicate_reservation_even_for_unconfirmed_shared_node(self):
        entered, release = threading.Event(), threading.Event()

        def slow(*_args, **_kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return True, "ok", object()

        self.start.side_effect = slow
        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(manager.connect_proxy_slot, 0, "n0")
            try:
                self.assertTrue(entered.wait(2))
                for allow_shared in (False, True):
                    with self.assertRaises(manager.CandidateChanged):
                        manager.connect_proxy_slot(1, "n0", allow_shared=allow_shared)
            finally:
                release.set()
            task.result(timeout=3)
        self.start.side_effect = lambda *a, **kw: (True, "ready", object())
        manager.connect_proxy_slot(1, "n0", allow_shared=True)
        self.assertEqual(self.slots[1]["active_node_id"], "n0")

    def test_disable_while_handshaking_does_not_reenable_slot(self):
        def disable(*args, **kwargs):
            storage.update_ui_config(lambda c: c["proxy_slots"][0].update(enabled=False))
            return True, "ready", object()

        self.start.side_effect = disable
        with self.assertRaisesRegex(RuntimeError, "停用"):
            manager.connect_proxy_slot(0, "n0")
        self.assertFalse(manager.load_ui_config()["proxy_slots"][0]["enabled"])
        self.assertIsNone(self.slots[0]["process"])
        self.assertFalse(manager.reserved_node_slots)

    def test_fixed_selection_changed_during_handshake_is_not_overwritten(self):
        def select(*args, **kwargs):
            storage.update_ui_config(lambda c: c["proxy_slots"][0].update(switch_mode="fixed", last_node_id="n2"))
            return True, "ready", object()

        self.start.side_effect = select
        with self.assertRaises(manager.CandidateChanged):
            manager.connect_proxy_slot(0, "n0")
        self.assertEqual(storage.load_ui_config()["proxy_slots"][0]["last_node_id"], "n2")
        self.assertIsNone(self.slots[0]["process"])

    def test_stale_monitor_tick_cannot_stop_manual_replacement(self):
        self.config["proxy_slots"][0].update(switch_mode="fixed", last_node_id="n0")
        storage.save_ui_config(self.config)
        self.slots[0].update(active_node_id="n0", process=object(), connecting=False,
                             last_google204_check=0, connection_generation=1)
        replacement = object()

        def replace(_index):
            storage.update_ui_config(lambda c: c["proxy_slots"][0].update(last_node_id="n1"))
            self.slots[0].update(active_node_id="n1", process=replacement, connection_generation=2)
            return False, 0, "timeout", 2

        with patch.object(manager, "measure_active_proxy_google204", side_effect=replace):
            manager._monitor_slot(0, storage.read_nodes(), self.config)
        self.assertIs(self.slots[0]["process"], replacement)
        manager.stop_process.assert_not_called()
        self.start.assert_not_called()

    def test_all_five_health_checks_overlap_during_maintenance_without_piling_up(self):
        for i, slot in enumerate(self.slots):
            slot.update(active_node_id=f"n{i}", process=object(), connecting=False, last_google204_check=0)
        started = [threading.Event() for _ in self.slots]
        release = threading.Event()

        def measure(index):
            started[index].set()
            release.wait(timeout=4)
            return True, 80, "ok"

        ticks = 0

        def tick(_seconds):
            nonlocal ticks
            ticks += 1
            if ticks == 1:
                for event in started:
                    self.assertTrue(event.wait(2))
                return
            release.set()
            raise SystemExit

        self.latency.side_effect = measure
        clock = Mock(wraps=time)
        clock.sleep.side_effect = tick
        with manager.maintenance_lock, patch.object(manager, "time", clock), \
                patch.object(manager, "mutate_cached_node") as mutate:
            with self.assertRaises(SystemExit):
                manager.multi_proxy_monitor()
            mutate.assert_not_called()
        self.assertEqual(self.latency.call_count, 5)
        self.assertEqual([s["proxy_latency_ms"] for s in self.slots], [80] * 5)

    def test_maintenance_failover_uses_only_previous_pool_and_keeps_fresh_results(self):
        self.slots[0].update(active_node_id="n0", process=object(), connecting=False,
                             last_google204_check=0, google204_timeout_failures=4)
        manager.maintenance_lock.acquire()
        try:
            previous = manager._begin_pool_maintenance()
            staged = [dict(node(8), latency_ms=1), *[dict(n, probe_status="queued") for n in previous]]
            storage.write_json(self.path, staged)
            with patch.object(manager, "measure_active_proxy_google204", return_value=(False, 0, "timeout", 2)):
                manager._monitor_slot(0, previous, self.config)
            self.assertEqual(self.slots[0]["active_node_id"], "n1")
            self.assertEqual(storage.read_nodes(), staged)
            self.assertIn("n0", manager.maintenance_failures)
            manager._record_node_failure("n2", "another failure")
            staged[3].update(probed_at=time.time() + 10, probe_status="available")
            storage.write_json(self.path, staged)
        finally:
            manager._release_maintenance(True)
        status = {n["id"]: n["probe_status"] for n in storage.read_nodes()}
        self.assertEqual(status["n0"], "unavailable")
        self.assertEqual(status["n2"], "available")
        self.assertIsNone(manager.maintenance_pool)

    def test_fixed_slot_never_switches_after_repeated_timeouts(self):
        storage.update_ui_config(lambda c: c["proxy_slots"][0].update(switch_mode="fixed", last_node_id="n0"))
        self.slots[0].update(active_node_id="n0", process=object(), connecting=False,
                             last_google204_check=0, google204_timeout_failures=4)
        with manager.maintenance_lock, patch.object(
            manager, "measure_active_proxy_google204", return_value=(False, 0, "timeout", 2)
        ):
            manager._monitor_slot(0, storage.read_nodes(), manager.load_ui_config())
        self.assertEqual(self.slots[0]["active_node_id"], "n0")
        self.start.assert_not_called()
        self.assertIn("固定", self.slots[0]["error"])

    def test_checkpoint_error_rolls_back_staging_and_releases_locks(self):
        previous = storage.read_nodes()
        with patch.object(manager, "fetch_candidates", return_value=[node(8)]), \
             patch.object(node_testing, "validate_node_tunnel_latency", return_value=(False, 0, "mock")), \
             patch.object(node_testing, "NODE_TEST_PERSIST_BATCH_SIZE", 1), \
             patch.object(node_testing, "checkpoint_node_results", side_effect=OSError("disk error")), \
             patch.object(manager, "configured_node_test_workers", return_value=1):
            with self.assertRaisesRegex(OSError, "disk error"):
                manager.multi_maintain_nodes(force=True)
        self.assertFalse(manager.maintenance_lock.locked())
        self.assertFalse(manager.node_test_batch_active)
        self.assertIsNone(manager.maintenance_pool)
        self.assertEqual(previous, storage.read_nodes())
        self.assertFalse(self.progress.exists())

    def test_live_failure_precedes_region_trim(self):
        storage.update_ui_config(lambda cfg: cfg.update(region_node_limit=1))
        storage.write_json(self.path, [node(0)])

        def test_batch(*_):
            storage.write_json(self.path, [node(0), node(1)])
            manager._record_node_failure("n0", "active timeout")

        with patch.object(manager, "fetch_candidates", return_value=[node(1)]), \
             patch.object(manager, "test_multiple_nodes", side_effect=test_batch):
            manager.multi_maintain_nodes(force=True)
        self.assertEqual([n["id"] for n in storage.read_nodes()], ["n1"])

    def test_pending_report_clears_even_if_status_disk_is_unwritable(self):
        with patch.object(manager, "test_cached_node_pool", side_effect=OSError("disk full")), \
             patch.object(manager, "set_state", side_effect=OSError("disk full")), \
             patch.object(manager, "maintenance_error", ""), patch("builtins.print"):
            manager.node_test_start_pending.set()
            manager._scheduled_cached_node_test()
            self.assertIn("disk full", manager.multi_dashboard_state()["maintenance_error"])
            self.assertFalse(manager.node_test_start_pending.is_set())
