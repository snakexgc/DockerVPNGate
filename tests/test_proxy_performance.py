"""Offline regression tests for tunnel DNS, bidirectional I/O and listener limits."""
from __future__ import annotations

import select
import socket
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import proxy_server as proxy


class ProxyDNSTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(proxy, "dns_cache", {}))
        self.enterContext(patch.object(proxy, "_dns_lookups", {}))

    def test_concurrent_cache_misses_share_one_chain_and_failures_expire(self):
        for answer in ("192.0.2.1", None):
            with self.subTest(answer=answer):
                proxy.invalidate_dns_cache("tun0")
                gate = threading.Barrier(32, timeout=5)

                def lookup(i):
                    gate.wait()
                    host = "LOOKUP.TEST." if i % 2 else "lookup.test"
                    return proxy.resolve_dns_over_interface(host, "tun0")

                def upstream(*args):
                    time.sleep(0.005)
                    return answer

                with (
                    patch.object(proxy, "doh_query_over_interface", side_effect=upstream) as doh,
                    patch.object(proxy, "dns_query_over_interface", side_effect=upstream) as udp,
                    ThreadPoolExecutor(32) as pool,
                ):
                    self.assertEqual(list(pool.map(lookup, range(32))), [answer] * 32)
                    self.assertEqual(proxy.resolve_dns_over_interface("lookup.test", "tun0"), answer)
                    self.assertEqual((doh.call_count, udp.call_count), (1, 0) if answer else (6, 6))
                    later = time.monotonic() + proxy.DNS_FAILURE_TTL_SECONDS + 0.1
                    with patch.object(proxy.time, "monotonic", return_value=later):
                        proxy.resolve_dns_over_interface("lookup.test", "tun0")
                    self.assertEqual(doh.call_count, 1 if answer else 12)
                    self.assertFalse(proxy._dns_lookups)

    def test_tunnel_replacement_wakes_waiters_and_discards_late_results(self):
        started, release, waiting = threading.Event(), threading.Event(), threading.Event()
        lookup = proxy.resolve_dns_over_interface

        def upstream(*args):
            if args[-1] == "tun1":
                return "192.0.2.3"
            if not started.is_set():
                started.set()
                self.assertTrue(release.wait(5))
                return "192.0.2.1"
            return "192.0.2.2"

        with (
            patch.object(proxy, "doh_query_over_interface", side_effect=upstream) as doh,
            ThreadPoolExecutor(2) as pool,
        ):
            old = pool.submit(lookup, "lookup.test", "tun0")
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(lookup("lookup.test", "tun1"), "192.0.2.3")
                self.assertIsNone(lookup("lookup.test", "tun0", timeout=0.01))
                event = proxy._dns_lookups[("tun0", "lookup.test")].done
                wait = event.wait

                def signal_wait(timeout):
                    waiting.set()
                    return wait(timeout)

                with patch.object(event, "wait", signal_wait):
                    follower = pool.submit(lookup, "lookup.test", "tun0")
                    self.assertTrue(waiting.wait(2))
                    proxy.invalidate_dns_cache("tun0")
                    self.assertIsNone(follower.result(timeout=2))
                self.assertEqual(lookup("lookup.test", "tun0"), "192.0.2.2")
            finally:
                release.set()
            self.assertIsNone(old.result(timeout=2))
            self.assertEqual(lookup("lookup.test", "tun0"), "192.0.2.2")
            self.assertEqual(lookup("lookup.test", "tun1"), "192.0.2.3")
            self.assertEqual(doh.call_count, 3)

    def test_unexpected_exception_does_not_leave_an_inflight_lookup(self):
        with patch.object(proxy, "doh_query_over_interface", side_effect=[RuntimeError, "192.0.2.1"]):
            with self.assertRaises(RuntimeError):
                proxy.resolve_dns_over_interface("lookup.test", "tun0")
            self.assertFalse(proxy._dns_lookups)
            self.assertEqual(proxy.resolve_dns_over_interface("lookup.test", "tun0"), "192.0.2.1")

    def test_exhausted_deadlines_still_give_fallback_resolvers_a_turn(self):
        calls = []
        now = 0.0

        def slow(*args):
            nonlocal now
            calls.append(args[2])
            now += args[-2]
            return None

        with (
            patch.object(proxy.time, "monotonic", lambda: now),
            patch.object(proxy, "doh_query_over_interface", slow),
            patch.object(proxy, "dns_query_over_interface", slow),
            patch.object(proxy.socket, "socket", side_effect=AssertionError("unexpected TCP")),
        ):
            with self.assertRaisesRegex(OSError, "ERR_TUN_DNS_FAILED"):
                proxy.create_connection(("lookup.test", 443), "tun0", timeout=20)
        self.assertEqual(calls, [url for url, _ in proxy.DOH_RESOLVERS] + list(proxy.PLAIN_DNS_RESOLVERS))
        self.assertAlmostEqual(now, proxy.DNS_RESOLUTION_TIMEOUT_SECONDS)
        self.assertLess(now, 8)

    def test_connect_uses_only_the_time_remaining_after_dns(self):
        sock = Mock()
        with (
            patch.object(proxy.time, "monotonic", side_effect=[10.0, 12.0]),
            patch.object(proxy, "resolve_dns_over_interface", return_value="192.0.2.1") as resolve,
            patch.object(proxy.socket, "socket", return_value=sock),
            patch.object(proxy.socket, "SO_BINDTODEVICE", 25, create=True),
        ):
            self.assertIs(proxy.create_connection(("lookup.test", 443), "tun0", timeout=3), sock)
        resolve.assert_called_once_with("lookup.test", "tun0", 3)
        self.assertEqual([c.args[0] for c in sock.settimeout.call_args_list], [1.0, 3])
        sock.setsockopt.assert_called_once_with(socket.SOL_SOCKET, 25, b"tun0")
        sock.connect.assert_called_once_with(("192.0.2.1", 443))

    def test_doh_reuses_verified_context_and_shares_one_io_deadline(self):
        raw, tls = Mock(), Mock()
        tls.recv.side_effect = [b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\nx", b"partial"]
        with (
            patch.object(proxy, "_doh_context", None),
            patch.object(proxy.ssl, "create_default_context") as create,
            patch.object(proxy.socket, "socket", return_value=raw),
            patch.object(proxy, "bind_socket_to_interface", return_value=True) as bind,
            patch.object(proxy, "parse_dns_answer", return_value="192.0.2.1"),
            patch.object(proxy.time, "monotonic", side_effect=[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]),
        ):
            create.return_value.wrap_socket.return_value = tls
            args = ("lookup.test", 1, *proxy.DOH_RESOLVERS[0], 5, "tun0")
            self.assertEqual(proxy.doh_query_over_interface(*args), "192.0.2.1")
            self.assertIsNone(proxy.doh_query_over_interface(*args))
        create.assert_called_once_with()
        self.assertEqual(bind.call_count, 2)
        self.assertEqual(tls.close.call_count, 2)
        self.assertEqual([c.args[0] for c in raw.settimeout.call_args_list], [4, 3, 4, 3])
        self.assertEqual([c.args[0] for c in tls.settimeout.call_args_list], [2, 1, 2, 1])
        create.return_value.wrap_socket.assert_called_with(raw, server_hostname="dns.cloudflare.com")

    def test_udp_send_and_receive_share_one_deadline(self):
        udp = Mock()
        with (
            patch.object(proxy.socket, "socket", return_value=udp),
            patch.object(proxy, "bind_socket_to_interface", return_value=True) as bind,
            patch.object(proxy.time, "monotonic", side_effect=[0, 1, 2]),
        ):
            self.assertIsNone(proxy.dns_query_over_interface("lookup.test", 1, "192.0.2.1", 2, "tun0"))
        bind.assert_called_once_with(udp, "tun0")
        udp.settimeout.assert_called_once_with(1)
        udp.sendto.assert_called_once()
        udp.recvfrom.assert_not_called()
        udp.close.assert_called_once()


class ProxyRelayTests(unittest.TestCase):
    def start_relay(self, timeout=3.0):
        client, left = socket.socketpair()
        right, server = socket.socketpair()
        for endpoint in (client, server, left, right):
            self.addCleanup(endpoint.close)
            endpoint.settimeout(3)
        right.settimeout(timeout)
        right.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        worker = threading.Thread(target=proxy.relay, args=(left, right), daemon=True)
        worker.start()
        return client, server, worker

    def test_upload_backpressure_does_not_stall_response_or_lose_bytes_on_fin(self):
        client, server, worker = self.start_relay()
        payload = bytes(range(256)) * 4096

        def upload():
            client.sendall(payload)
            client.shutdown(socket.SHUT_WR)

        with ThreadPoolExecutor(1) as pool:
            done = pool.submit(upload)
            self.assertTrue(select.select([server], [], [], 2)[0])
            server.sendall(b"r")
            self.assertTrue(select.select([client], [], [], 1)[0])
            self.assertEqual(client.recv(1), b"r")
            self.assertEqual(proxy.recv_exact(server, len(payload)), payload)
            self.assertEqual(server.recv(1), b"")
            done.result(timeout=2)
        server.sendall(b"final")
        server.shutdown(socket.SHUT_WR)
        self.assertEqual(proxy.recv_exact(client, 5), b"final")
        self.assertEqual(client.recv(1), b"")
        worker.join(2)
        self.assertFalse(worker.is_alive())

    def test_idle_relay_returns(self):
        with patch.object(proxy, "RELAY_IDLE_SECONDS", 0.05):
            _, _, worker = self.start_relay()
            worker.join(2)
            self.assertFalse(worker.is_alive())

    def test_http_and_socks5_dispatch_over_local_socket_pairs(self):
        for method in ("CONNECT", "SOCKS5", "GET"):
            client, downstream = socket.socketpair()
            upstream, server = socket.socketpair()
            with (
                self.subTest(method=method),
                client, downstream, upstream, server,
                patch.object(proxy, "configured_proxy_credentials", (None, None)),
                patch.object(proxy, "create_connection", return_value=upstream) as connect,
            ):
                for endpoint in (client, server, upstream):
                    endpoint.settimeout(2)
                worker = threading.Thread(
                    target=proxy.proxy_client, args=(downstream, ("127.0.0.1", 0), "tun0"), daemon=True,
                )
                worker.start()
                if method == "CONNECT":
                    client.sendall(b"CONNECT lookup.test:443 HTTP/1.1\r\n\r\npayload")
                    reply = b"HTTP/1.1 200 Connection Established\r\n\r\n"
                    self.assertEqual(proxy.recv_exact(client, len(reply)), reply)
                    expected = b"payload"
                elif method == "SOCKS5":
                    client.sendall(b"\x05\x01\x00")
                    self.assertEqual(proxy.recv_exact(client, 2), b"\x05\x00")
                    client.sendall(b"\x05\x01\x00\x03\x0blookup.test\x01\xbbpayload")
                    self.assertEqual(proxy.recv_exact(client, 10)[:2], b"\x05\x00")
                    expected = b"payload"
                else:
                    client.sendall(b"GET http://lookup.test/a HTTP/1.1\r\nHost: lookup.test\r\n\r\n")
                    expected = b"GET /a HTTP/1.1\r\nHost: lookup.test\r\nConnection: close\r\n\r\n"
                client.shutdown(socket.SHUT_WR)
                self.assertEqual(proxy.recv_exact(server, len(expected)), expected)
                self.assertEqual(server.recv(1), b"")
                server.sendall(b"response")
                server.shutdown(socket.SHUT_WR)
                self.assertEqual(proxy.recv_exact(client, 8), b"response")
                self.assertEqual(client.recv(1), b"")
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertEqual((upstream.fileno(), downstream.fileno()), (-1, -1))
                port = 80 if method == "GET" else 443
                connect.assert_called_once_with(("lookup.test", port), "tun0", timeout=20)

    def test_stalled_writer_releases_relay(self):
        client, server, worker = self.start_relay(timeout=0.1)
        client.setblocking(False)
        chunk = b"x" * 65536
        for _ in range(128):
            try:
                client.send(chunk)
            except BlockingIOError:
                break
        self.assertTrue(select.select([server], [], [], 1)[0])
        worker.join(2)
        self.assertFalse(worker.is_alive())

    def test_worker_start_failure_returns_permits_and_closes_clients(self):
        sem = threading.BoundedSemaphore(2)
        clients = [Mock() for _ in range(3)]
        server, worker = Mock(), Mock()
        server.accept.side_effect = [(client, ("127.0.0.1", i)) for i, client in enumerate(clients)] + [KeyboardInterrupt]
        worker.start.side_effect = RuntimeError("worker unavailable")
        with (
            patch.object(proxy.socket, "socket", return_value=server),
            patch.object(proxy.threading, "Thread", return_value=worker),
            patch.object(proxy, "proxy_connection_sem", sem),
            patch.object(proxy.time, "sleep"),
            patch("builtins.print"),
            self.assertRaises(KeyboardInterrupt),
        ):
            proxy.start_proxy_server("127.0.0.1", 0)
        self.assertEqual(worker.start.call_count, 3)
        for client in clients:
            client.close.assert_called_once_with()
        self.assertTrue(sem.acquire(False))
        self.assertTrue(sem.acquire(False))


if __name__ == "__main__":
    unittest.main()
