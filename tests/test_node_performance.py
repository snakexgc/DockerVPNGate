from __future__ import annotations

import copy
import io
import json
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import vpn_utils
from vpngate_app import node_testing as probes
from vpngate_app import openvpn_runtime as runtime


class BatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = SimpleNamespace(
            lock=threading.RLock(),
            node_test_state_lock=threading.Lock(),
            node_test_process_lock=threading.Lock(),
            node_test_batch_active=False,
            node_test_cancel_event=None,
            node_test_pending_queue=None,
            active_node_test_processes=set(),
            set_state=Mock(),
        )
        self.rows = [
            {"id": str(i), "ip": f"192.0.2.{i}", "probe_status": "available", "config_text": "client\n"}
            for i in range(1, 10)
        ]
        self.ids = [node["id"] for node in self.rows]
        self.config_dir = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(probes, "APP", self.app, create=True))
        self.enterContext(patch.object(probes, "CONFIG_DIR", self.config_dir))
        self.enterContext(patch.object(probes, "NODE_TEST_PERSIST_BATCH_SIZE", 2))
        self.enterContext(patch.object(probes, "NODE_TEST_PERSIST_INTERVAL_SECONDS", 60))
        self.enterContext(patch.object(probes, "read_nodes", side_effect=lambda: copy.deepcopy(self.rows)))
        self.write = self.enterContext(patch.object(probes, "write_json", side_effect=self.store))
        self.checkpoint = self.enterContext(patch.object(probes, "checkpoint_node_results"))
        self.validate = self.enterContext(patch.object(probes, "validate_node_tunnel_latency", return_value=(False, 0, "failed")))
        self.enrich = self.enterContext(patch.object(vpn_utils, "enrich_ip_info"))

    def store(self, _path, data):
        self.rows = copy.deepcopy(data)

    def assert_clean(self):
        self.assertFalse(probes.node_test_is_active())
        self.assertIsNone(self.app.node_test_cancel_event)
        self.assertIsNone(self.app.node_test_pending_queue)
        self.assertEqual(probes.batch_probe_statuses(), {})
        self.assertFalse(self.app.active_node_test_processes)
        self.assertFalse(probes.active_test_indexes)
        self.assertFalse(list(self.config_dir.iterdir()))

    def test_checkpoints_only_contain_new_results_and_final_write_merges_metadata(self):
        self.validate.return_value = True, 25, "ok"

        def enrich(nodes, *, cancel_event):
            self.assertFalse(cancel_event.is_set())
            nodes[0]["ip_type"] = "residential"

        self.enrich.side_effect = enrich
        before = probes.batch_probe_revision()
        probes.test_multiple_nodes(self.ids, 1)
        batches = [list(call.args[0]) for call in self.checkpoint.call_args_list]
        self.assertEqual(batches, [["1", "2"], ["3", "4"], ["5", "6"], ["7", "8"]])
        self.assertEqual(self.write.call_count, 2)
        self.assertEqual(self.rows[0]["ip_type"], "residential")
        self.assertTrue(all(n["latency_ms"] == 25 for n in self.rows))
        self.assertGreater(probes.batch_probe_revision(), before)
        self.assert_clean()

    def test_checkpoint_failure_aborts_queue_preserves_results_and_allows_retry(self):
        self.checkpoint.side_effect = OSError("checkpoint failed")
        with self.assertRaisesRegex(OSError, "checkpoint failed"):
            probes.test_multiple_nodes(self.ids, 1)
        self.assertEqual(self.validate.call_count, 2)
        self.assertEqual(sum(n["probe_status"] == "queued" for n in self.rows), 7)
        self.assert_clean()
        self.checkpoint.side_effect = None
        self.assertEqual(len(probes.test_multiple_nodes(self.ids, 2)), 9)
        self.assert_clean()

    def test_secondary_final_write_error_does_not_hide_first_worker_failure(self):
        self.write.side_effect = [None, OSError("final write failed")]
        self.validate.side_effect = RuntimeError("worker crashed")
        with self.assertRaisesRegex(RuntimeError, "worker crashed") as caught:
            probes.test_multiple_nodes(self.ids, 1)
        self.assertIsInstance(caught.exception.__cause__, OSError)
        self.assert_clean()

    def test_progress_failure_cancels_other_worker(self):
        entered = threading.Barrier(2, timeout=3)
        observed = threading.Event()

        def validate(path, _idx, cancel, **_kwargs):
            entered.wait()
            if Path(path).name.startswith(".test_2_") and cancel.wait(3):
                observed.set()
            return False, 0, "failed"

        self.validate.side_effect = validate
        self.app.set_state.side_effect = [None, OSError("state failed")]
        with self.assertRaisesRegex(OSError, "state failed"):
            probes.test_multiple_nodes(self.ids, 2)
        self.assertTrue(observed.is_set())
        self.assert_clean()

    def test_duplicate_submission_and_cancellation_do_not_mutate_next_batch(self):
        entered = threading.Event()

        def validate(_path, _idx, cancel, **_kwargs):
            entered.set()
            cancel.wait(3)
            return False, 0, "cancelled"

        self.validate.side_effect = validate
        with ThreadPoolExecutor(max_workers=1) as pool:
            done = pool.submit(probes.test_multiple_nodes, self.ids, 1)
            self.assertTrue(entered.wait(3))
            with self.assertRaisesRegex(RuntimeError, "队列已经在运行"):
                probes.test_multiple_nodes(self.ids, 1)
            self.assertEqual(self.write.call_count, 1)
            self.assertTrue(probes.cancel_active_node_tests())
            with self.assertRaises(probes.NodeTestCancelled):
                done.result(timeout=3)
        self.assertFalse(probes.cancel_active_node_tests())
        self.assertTrue(all(n["probe_status"] == "queued" for n in self.rows))
        self.assert_clean()

    def test_single_test_cancelled_after_config_write_removes_temporary_file(self):
        with patch.object(probes, "single_node_test_is_current", return_value=False):
            with self.assertRaises(probes.NodeTestCancelled):
                probes.test_node_by_id("1")
        self.validate.assert_not_called()
        self.assert_clean()


class LifecycleTests(unittest.TestCase):
    def test_failed_startup_unregisters_original_process(self):
        active = set()
        with TemporaryDirectory() as temp_dir:
            config = Path(temp_dir) / "mock.ovpn"
            config.write_text("client\n", encoding="utf-8")
            with (
                patch.object(runtime, "validate_openvpn_config"),
                patch.object(runtime, "openvpn_command", return_value=["mock"]),
                patch.object(runtime, "log_to_json"),
                patch.object(runtime.subprocess, "Popen") as popen,
                patch.object(probes, "cleanup_test_policy_routing"),
            ):
                for _ in range(3):
                    process = Mock(stdout=io.StringIO("AUTH_FAILED\n"))
                    process.poll.return_value = 1
                    popen.return_value = process
                    ok, _, _ = probes.validate_node_tunnel_latency(
                        str(config), 10, on_process_start=active.add, on_process_end=active.remove,
                    )
                    self.assertFalse(ok)
                    self.assertTrue(process.stdout.closed)
                    self.assertFalse(active)

    def test_unexpected_handshake_error_stops_child(self):
        process = Mock(stdout=io.StringIO())
        process.poll.return_value = None
        with (
            patch.object(Path, "read_text", return_value="client\n"),
            patch.object(runtime, "validate_openvpn_config"),
            patch.object(runtime, "openvpn_command", return_value=["mock"]),
            patch.object(runtime.subprocess, "Popen", return_value=process),
            patch.object(runtime, "_wait_for_startup", side_effect=OSError("state write failed")),
        ):
            with self.assertRaisesRegex(OSError, "state write failed"):
                runtime.run_openvpn_until_ready("mock.ovpn", keep_alive=True, route_nopull=True)
        process.terminate.assert_called_once()
        self.assertTrue(process.stdout.closed)

    def test_simultaneous_auth_and_version_reads_share_work(self):
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "auth"
            with (
                patch.object(runtime, "UPSTREAM_PROXY_AUTH_FILE", target),
                patch.object(vpn_utils, "get_upstream_proxy_auth", return_value=("user", "one")) as credentials,
                patch.object(runtime.os, "replace", wraps=os.replace) as replace,
                patch.object(runtime, "_openvpn_version", None),
                patch.object(runtime, "_version_retry_after", 0.0),
                patch.object(runtime.subprocess, "run", return_value=SimpleNamespace(stdout="OpenVPN 2.7.0")) as version,
                ThreadPoolExecutor(max_workers=8) as pool,
            ):
                paths = list(pool.map(lambda _: runtime.upstream_proxy_auth_file(), range(24)))
                self.assertEqual(set(paths), {str(target)})
                replace.assert_called_once()
                self.assertEqual(target.read_text(), "user\none\n")
                credentials.return_value = ("user", "two")
                runtime.upstream_proxy_auth_file()
                self.assertEqual(replace.call_count, 2)
                self.assertEqual(target.read_text(), "user\ntwo\n")
                self.assertEqual(list(target.parent.iterdir()), [target])
                self.assertEqual(set(pool.map(lambda _: runtime.get_openvpn_version(), range(24))), {(2, 7)})
                version.assert_called_once()


class LookupTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(probes, "latency_dns_cache", {"ips": [], "expires_at": 0.0}))

    def test_cold_cache_shares_one_lookup_across_workers(self):
        start = threading.Barrier(8, timeout=3)

        def lookup(_):
            start.wait()
            return probes.resolve_latency_test_ips()

        def query(*args):
            time.sleep(0.02)
            return "192.0.2.1"

        with (
            patch.object(probes.proxy_server, "doh_query_over_interface", side_effect=query) as doh,
            ThreadPoolExecutor(max_workers=8) as pool,
        ):
            self.assertEqual(list(pool.map(lookup, range(8))), [["192.0.2.1"]] * 8)
        doh.assert_called_once()

    def test_failure_backoff_expires_and_resolvers_share_one_budget(self):
        clock = [100.0]
        elapsed = []

        def query(*args):
            elapsed.append(args[4])
            clock[0] += args[4]
            return None

        with (
            patch.object(probes.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(probes.proxy_server, "doh_query_over_interface", side_effect=query) as doh,
        ):
            for _ in range(16):
                with self.assertRaises(RuntimeError):
                    probes.resolve_latency_test_ips()
            self.assertEqual(doh.call_count, len(probes.LATENCY_DOH_RESOLVERS))
            self.assertAlmostEqual(sum(elapsed), probes.LATENCY_DNS_BUDGET_SECONDS)
            clock[0] += probes.LATENCY_DNS_RETRY_SECONDS + 0.1
            doh.side_effect = None
            doh.return_value = "192.0.2.10"
            self.assertEqual(probes.resolve_latency_test_ips(), ["192.0.2.10"])

    def test_metadata_enrichment_keeps_healthy_chunks_and_resets_failure_counter(self):
        calls = []

        def fetch(request, timeout):
            ips = json.loads(request.data)
            calls.append((len(ips), timeout))
            if len(calls) in (1, 3):
                raise TimeoutError("mock timeout")
            return io.BytesIO(json.dumps([{"query": ip, "status": "success"} for ip in ips]).encode())

        nodes = [{"ip": f"192.0.{i // 250}.{i % 250 + 1}"} for i in range(401)]
        with (
            patch.object(vpn_utils, "load_ip_cache", return_value={}),
            patch.object(vpn_utils, "save_ip_cache"),
            patch.object(vpn_utils.urllib.request, "urlopen", side_effect=fetch),
            patch("builtins.print"),
        ):
            vpn_utils.enrich_ip_info(nodes)
        self.assertEqual(calls, [(100, 5)] * 4 + [(1, 5)])
        self.assertEqual(nodes[-1]["ip_type"], "residential")

    def test_metadata_enrichment_stops_on_cancel_or_consecutive_errors(self):
        nodes = [{"ip": f"192.0.{i // 250}.{i % 250 + 1}"} for i in range(401)]
        event = threading.Event()

        def cancel(*_args, **_kwargs):
            event.set()
            return io.BytesIO(b"[]")

        with (
            patch.object(vpn_utils, "load_ip_cache", return_value={}),
            patch.object(vpn_utils.urllib.request, "urlopen", side_effect=TimeoutError) as fetch,
            patch("builtins.print"),
        ):
            vpn_utils.enrich_ip_info(nodes)
            self.assertEqual(fetch.call_count, 2)
            fetch.reset_mock()
            fetch.side_effect = cancel
            vpn_utils.enrich_ip_info(nodes, cancel_event=event)
            fetch.assert_called_once()
