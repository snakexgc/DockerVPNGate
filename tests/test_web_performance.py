from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from collections import OrderedDict
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vpngate_app import logging_utils, web_api


class LogPollTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "logs").mkdir()
        self.path = root / "logs" / "2026-12-27.json"
        self.enterContext(patch.object(logging_utils, "DATA_DIR", root))
        self.enterContext(patch.object(logging_utils, "_log_pages", OrderedDict()))

    @staticmethod
    def line(message: str, level: str = "INFO") -> bytes:
        return (json.dumps({"level": level, "message": message}, ensure_ascii=False) + "\n").encode()

    def test_poll_reads_only_appended_lines_and_preserves_limit_and_order(self) -> None:
        self.path.write_bytes(self.line("old", "ERROR") + self.line("ignored") * 5000)
        read = logging_utils.read_log_entries
        self.assertEqual(read(level="ERROR", search="missing"), [])
        with patch.object(logging_utils.json, "loads", wraps=json.loads) as loads:
            self.assertEqual(read(level="error", search="MISSING"), [])
            self.assertEqual(loads.call_count, 0)
            with self.path.open("ab") as stream:
                stream.write(self.line("missing 代理", "ERROR") + self.line("missing"))
            matches = read(level="ERROR", search="missing")
            self.assertEqual([m["message"] for m in matches], ["missing 代理"])
            self.assertEqual(loads.call_count, 2)
        matches[0]["message"] = "mutated copy"
        self.assertEqual(read(level="ERROR", search="missing")[0]["message"], "missing 代理")
        self.assertEqual(len(read(limit=2, level="ERROR")), 2)
        with self.path.open("ab") as stream:
            stream.write(self.line("latest", "ERROR"))
        self.assertEqual([x["message"] for x in read(limit=2, level="ERROR")], ["missing 代理", "latest"])

    def test_log_rotation_truncation_and_incomplete_lines(self) -> None:
        def messages() -> list[str]:
            return [entry["message"] for entry in logging_utils.read_log_entries()]

        self.path.write_bytes(self.line("old") + self.line("incomplete")[:-5])
        self.assertEqual(messages(), ["old"])
        with self.path.open("ab") as stream:
            stream.write(self.line("incomplete")[-5:])
        self.assertEqual(messages(), ["old", "incomplete"])
        self.path.write_bytes(self.line("reset"))
        self.assertEqual(messages(), ["reset"])
        self.path.write_bytes(self.line("new contents after a larger rewrite"))
        self.assertEqual(messages(), ["new contents after a larger rewrite"])
        tomorrow = self.path.with_name("2026-12-28.json")
        tomorrow.write_bytes(self.line("new day"))
        self.assertEqual(messages(), ["new contents after a larger rewrite", "new day"])
        self.path.unlink()
        self.assertEqual(messages(), ["new day"])

    def test_log_cache_is_bounded(self) -> None:
        self.path.write_bytes(self.line("sample"))
        for i in range(20):
            logging_utils.read_log_entries(search=str(i))
        self.assertLessEqual(len(logging_utils._log_pages), 8)


class ConditionalPollTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = SimpleNamespace(
            load_ui_config=lambda: {"secret_path": "test", "password": "test"},
            lock=threading.RLock(),
            active_sessions={"valid": time.time() + 60},
            proxy_slot_index=lambda slot: int(slot) - 1,
            public_nodes_for_slot=Mock(return_value=[{"id": "node"}]),
            public_nodes_revision=Mock(return_value=(1, 1, ())),
            parse_int=int,
            read_log_entries=Mock(return_value=[{"message": "test"}]),
        )
        self.enterContext(patch.object(web_api, "APP", self.backend, create=True))
        self.enterContext(patch.object(web_api.Handler, "log_message"))
        self.server = HTTPServer(("127.0.0.1", 0), web_api.Handler)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path: str, etag: str = "", session: str = "valid") -> tuple[int, str, bytes]:
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        try:
            headers = {"Cookie": f"session={session}"}
            if etag:
                headers["If-None-Match"] = etag
            conn.request("GET", f"/test/api/{path}", headers=headers)
            response = conn.getresponse()
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            return response.status, response.getheader("ETag", ""), response.read()
        finally:
            conn.close()

    def test_node_revision_skips_projection_and_still_requires_session(self) -> None:
        status, tag, body = self.get("nodes?slot=1")
        self.assertEqual(status, 200)
        self.assertTrue(tag)
        self.assertEqual(json.loads(body), {"ok": True, "slot": 1, "nodes": [{"id": "node"}]})
        self.assertEqual(self.get("nodes?slot=1", tag), (304, tag, b""))
        self.assertEqual(self.get("nodes?slot=1", tag, session="invalid")[0], 401)
        self.backend.public_nodes_for_slot.assert_called_once_with(0)
        self.assertEqual(self.get("nodes?slot=2", tag)[0], 200)
        self.backend.public_nodes_revision.return_value = (1, 2, ())
        self.assertEqual(self.get("nodes?slot=1", tag)[0], 200)

    def test_logs_and_legacy_node_backend_use_content_validators(self) -> None:
        del self.backend.public_nodes_revision
        for path, getter in (
            ("logs?limit=1000", self.backend.read_log_entries),
            ("nodes", self.backend.public_nodes_for_slot),
        ):
            status, tag, _ = self.get(path)
            self.assertEqual(status, 200)
            self.assertTrue(tag)
            self.assertEqual(self.get(path, "W/" + tag), (304, tag, b""))
            getter.return_value = []
            self.assertEqual(self.get(path, tag)[0], 200)
