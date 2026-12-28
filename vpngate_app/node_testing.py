from __future__ import annotations

import queue
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import proxy_server
import vpn_utils
from .common import parse_int, safe_name
from .config import (
    API_URL, CHECK_INTERVAL_SECONDS, CONFIG_DIR, FETCH_INTERVAL_SECONDS,
    MAX_NODE_TEST_WORKERS, MIN_NODE_TEST_WORKERS,
    NODES_FILE, NODE_TEST_PERSIST_BATCH_SIZE, NODE_TEST_PERSIST_INTERVAL_SECONDS,
    NODE_TEST_WORKERS, OPENVPN_TEST_TIMEOUT_SECONDS, PROXY_PORTS, STATE_FILE,
)
from .openvpn_runtime import run_openvpn_until_ready, stop_process
from .policy_routing import cleanup_policy_routing, setup_policy_routing
from .storage import checkpoint_node_results, read_json, read_nodes, write_json

APP: ModuleType


def configure_backend(backend: ModuleType) -> None:
    global APP
    APP = backend

NODE_STATUS_QUEUED = "queued"
NODE_STATUS_TESTING = "testing"
NODE_STATUS_AVAILABLE = "available"
NODE_STATUS_UNAVAILABLE = "unavailable"
NODE_STATUS_NOT_CHECKED = "not_checked"

class NodeTestCancelled(RuntimeError):
    pass


def node_test_is_active() -> bool:
    with APP.node_test_state_lock:
        return APP.node_test_batch_active


def register_node_test_process(process: subprocess.Popen[str]) -> None:
    with APP.node_test_process_lock:
        APP.active_node_test_processes.add(process)


def unregister_node_test_process(process: subprocess.Popen[str] | None) -> None:
    if process is None:
        return
    with APP.node_test_process_lock:
        APP.active_node_test_processes.discard(process)


def _cancel_batch() -> bool:
    with APP.node_test_state_lock:
        if not APP.node_test_batch_active or APP.node_test_cancel_event is None:
            return False
        APP.node_test_cancel_event.set()
        pending = APP.node_test_pending_queue
        # Snapshot before releasing the batch lock. A new batch must never
        # inherit a late cancellation from its predecessor.
        with APP.node_test_process_lock:
            processes = list(APP.active_node_test_processes)
    _terminate_processes(processes)
    if pending is not None:
        while True:
            try:
                pending.get_nowait()
                pending.task_done()
            except queue.Empty:
                break
    return True


def cancel_active_node_tests() -> bool:
    if not _cancel_batch():
        return False
    APP.set_state(last_check_message="已取消当前节点测试，正在等待更新节点")
    return True

def sort_all_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    available_nodes = sorted(
        [n for n in nodes if n.get("probe_status") == NODE_STATUS_AVAILABLE or n.get("active")],
        key=lambda n: (
            0 if n.get("ip_type") in ("residential", "mobile") else 1,
            parse_int(n.get("latency_ms")) or 999999,
            -parse_int(n.get("score"))
        )
    )
    untested_nodes = sorted(
        [
            n for n in nodes
            if n.get("probe_status") in (NODE_STATUS_QUEUED, NODE_STATUS_NOT_CHECKED, NODE_STATUS_TESTING)
            and not n.get("active")
        ],
        key=lambda n: (-parse_int(n.get("score")), parse_int(n.get("ping")))
    )
    unavailable_nodes = sorted(
        [n for n in nodes if n.get("probe_status") == NODE_STATUS_UNAVAILABLE and not n.get("active")],
        key=lambda n: (-parse_int(n.get("score")), -float(n.get("probed_at", 0)))
    )
    return available_nodes + untested_nodes + unavailable_nodes


def normalized_country_name(country: Any) -> str:
    value = str(country or "").strip()
    return vpn_utils.COUNTRY_TRANSLATIONS.get(value, value)

def country_matches(node_country: Any, target_country: Any) -> bool:
    return bool(target_country) and normalized_country_name(node_country) == normalized_country_name(target_country)






active_test_indexes = set()
test_indexes_lock = threading.Lock()
batch_probe_status_lock = threading.Lock()
batch_probe_status: dict[str, str] = {}
_batch_probe_revision = 0
single_node_test_lock = threading.Lock()
single_node_test_generation = 0
single_node_test_cancel_event: threading.Event | None = None
single_node_test_processes: set[subprocess.Popen[str]] = set()

def get_free_test_index() -> int:
    with test_indexes_lock:
        for idx in range(10, 100):
            if idx not in active_test_indexes:
                active_test_indexes.add(idx)
                return idx
        raise RuntimeError("没有可用的 OpenVPN 测试网卡编号，请稍后重试")

def release_test_index(idx: int) -> None:
    with test_indexes_lock:
        active_test_indexes.discard(idx)


def batch_probe_statuses() -> dict[str, str]:
    with batch_probe_status_lock:
        return dict(batch_probe_status)


def batch_probe_revision() -> int:
    with batch_probe_status_lock:
        return _batch_probe_revision


def set_batch_probe_status(node_id: str, status: str) -> None:
    global _batch_probe_revision
    with batch_probe_status_lock:
        if batch_probe_status.get(node_id) != status:
            batch_probe_status[node_id] = status
            _batch_probe_revision += 1


def clear_batch_probe_statuses() -> None:
    global _batch_probe_revision
    with batch_probe_status_lock:
        if batch_probe_status:
            batch_probe_status.clear()
            _batch_probe_revision += 1

def test_config_path(node_id: str) -> Path:
    safe_id = safe_name(node_id)
    return CONFIG_DIR / f".test_{safe_id}_{uuid.uuid4().hex}.ovpn"


def _terminate_processes(processes: list[subprocess.Popen[str]]) -> None:
    for process in processes:
        try:
            if process.poll() is None:
                process.terminate()
        except OSError:
            pass


def begin_single_node_test() -> tuple[int, threading.Event]:
    global single_node_test_generation, single_node_test_cancel_event, single_node_test_processes
    with single_node_test_lock:
        previous_event = single_node_test_cancel_event
        previous_processes = list(single_node_test_processes)
        if previous_event is not None:
            previous_event.set()
        single_node_test_processes = set()
        single_node_test_generation += 1
        generation = single_node_test_generation
        single_node_test_cancel_event = threading.Event()
        cancel_event = single_node_test_cancel_event
    _terminate_processes(previous_processes)
    return generation, cancel_event


def register_single_node_test_process(generation: int, process: subprocess.Popen[str]) -> None:
    should_stop = False
    with single_node_test_lock:
        if generation == single_node_test_generation:
            single_node_test_processes.add(process)
        else:
            should_stop = True
    if should_stop:
        _terminate_processes([process])


def unregister_single_node_test_process(generation: int, process: subprocess.Popen[str] | None) -> None:
    if process is None:
        return
    with single_node_test_lock:
        if generation == single_node_test_generation:
            single_node_test_processes.discard(process)


def single_node_test_is_current(generation: int, cancel_event: threading.Event) -> bool:
    with single_node_test_lock:
        return generation == single_node_test_generation and single_node_test_cancel_event is cancel_event


def finish_single_node_test(generation: int, cancel_event: threading.Event) -> None:
    global single_node_test_cancel_event, single_node_test_processes
    with single_node_test_lock:
        if generation == single_node_test_generation and single_node_test_cancel_event is cancel_event:
            single_node_test_cancel_event = None
            single_node_test_processes = set()


LATENCY_TEST_URL = "https://www.google.com/generate_204"
LATENCY_SOURCE = "google_generate_204"
LATENCY_HTTP_TIMEOUT_SECONDS = 5
LATENCY_DOH_RESOLVERS = proxy_server.DOH_RESOLVERS
LATENCY_DNS_BUDGET_SECONDS = 6.0
LATENCY_DNS_RETRY_SECONDS = 3.0
_latency_dns_lock = threading.Lock()
latency_dns_cache: dict[str, Any] = {"ips": [], "expires_at": 0.0}


def cleanup_test_policy_routing(interface: str, table: int) -> None:
    setup_priority = 21000 + (table - 1000)
    cleanup_policy_routing(interface, table, setup_priority)


def setup_test_policy_routing(interface: str, table: int) -> None:
    setup_priority = 21000 + (table - 1000)
    setup_policy_routing(interface, table, setup_priority)


def _parse_latency_curl_result(result: subprocess.CompletedProcess[str]) -> tuple[bool, int, str]:
    try:
        output = result.stdout.strip().split()
    except Exception:
        output = []
    if result.returncode != 0 or len(output) != 2:
        error = result.stderr.strip() or result.stdout.strip() or "请求失败"
        return False, 0, f"Google 204 延时测试失败: {error}"
    try:
        elapsed_ms = max(1, round(float(output[0]) * 1000))
    except (TypeError, ValueError):
        return False, 0, f"Google 204 返回了无效耗时: {result.stdout.strip()}"
    if output[1] != "204":
        return False, 0, f"Google 204 返回异常状态码: {output[1]}"
    return True, elapsed_ms, f"通过 VPN 请求 Google 204 成功，真实延时 {elapsed_ms} ms"


def resolve_latency_test_ips(cancel_event: threading.Event | None = None) -> list[str]:
    # The target is identical for all tests. Share the lookup without holding
    # APP.lock, including a short negative cache when all resolvers fail.
    deadline = time.monotonic() + LATENCY_DNS_BUDGET_SECONDS
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise NodeTestCancelled("节点测试已取消")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("等待 Google 测试地址解析超过预算")
        if _latency_dns_lock.acquire(timeout=min(remaining, 0.2) if cancel_event else remaining):
            break
    try:
        if latency_dns_cache["expires_at"] > time.monotonic():
            if latency_dns_cache["ips"]:
                return list(latency_dns_cache["ips"])
            raise RuntimeError(latency_dns_cache["error"])
        last_error = ""
        for index, (endpoint, bootstrap_ip) in enumerate(LATENCY_DOH_RESOLVERS):
            if cancel_event is not None and cancel_event.is_set():
                raise NodeTestCancelled("节点测试已取消")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                resolved_ip = proxy_server.doh_query_over_interface(
                    "www.google.com", 1, endpoint, bootstrap_ip,
                    remaining / (len(LATENCY_DOH_RESOLVERS) - index), None,
                )
            except Exception as exc:
                last_error = str(exc)
                continue
            if resolved_ip:
                latency_dns_cache.update(ips=[resolved_ip], expires_at=time.monotonic() + 600, error="")
                return [resolved_ip]
        error = f"无法通过可信 DoH 解析 Google 测试地址: {last_error or '无可用 A 记录'}"
        latency_dns_cache.update(ips=[], expires_at=time.monotonic() + LATENCY_DNS_RETRY_SECONDS, error=error)
        raise RuntimeError(error)
    finally:
        _latency_dns_lock.release()


def _latency_http_timeout_args(timeout: int) -> tuple[str, str, int]:
    max_time = max(1, int(timeout or LATENCY_HTTP_TIMEOUT_SECONDS))
    connect_timeout = min(LATENCY_HTTP_TIMEOUT_SECONDS, max_time)
    return str(connect_timeout), str(max_time), max_time + 2


def measure_tunnel_http_latency(
    interface: str,
    timeout: int = LATENCY_HTTP_TIMEOUT_SECONDS,
    cancel_event: threading.Event | None = None,
) -> tuple[bool, int, str]:
    try:
        target_ip = resolve_latency_test_ips(cancel_event)[0]
    except Exception as exc:
        return False, 0, str(exc)
    if cancel_event is not None and cancel_event.is_set():
        return False, 0, "节点测试已取消"
    connect_timeout, max_time, process_timeout = _latency_http_timeout_args(timeout)
    command = [
        "curl", "-4", "-sS", "-o", "/dev/null",
        "-w", "%{time_total} %{http_code}",
        "--interface", interface,
        "--resolve", f"www.google.com:443:{target_ip}",
        "--connect-timeout", connect_timeout,
        "--max-time", max_time,
        LATENCY_TEST_URL,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=process_timeout)
    except Exception as exc:
        return False, 0, f"Google 204 延时测试异常: {exc}"
    return _parse_latency_curl_result(result)


def measure_proxy_http_latency(index: int, timeout: int = LATENCY_HTTP_TIMEOUT_SECONDS) -> tuple[bool, int, str]:
    try:
        target_ip = resolve_latency_test_ips()[0]
    except Exception as exc:
        return False, 0, str(exc)
    connect_timeout, max_time, process_timeout = _latency_http_timeout_args(timeout)
    command = [
        "curl", "-4", "-sS", "-o", "/dev/null",
        "-w", "%{time_total} %{http_code}",
        "-x", f"socks5://127.0.0.1:{PROXY_PORTS[index]}",
        "--resolve", f"www.google.com:443:{target_ip}",
        "--connect-timeout", connect_timeout,
        "--max-time", max_time,
        LATENCY_TEST_URL,
    ]
    username, password = proxy_server.get_proxy_credentials()
    if username is not None and password is not None:
        command.extend(["--proxy-user", f"{username}:{password}"])
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=process_timeout)
    except Exception as exc:
        return False, 0, f"Google 204 延时测试异常: {exc}"
    return _parse_latency_curl_result(result)


def validate_node_tunnel_latency(
    config_file: str,
    tun_index: int,
    cancel_event: threading.Event | None = None,
    on_process_start: Any = None,
    on_process_end: Any = None,
) -> tuple[bool, int, str]:
    interface = f"tun{tun_index}"
    table = 1000 + tun_index
    process: subprocess.Popen[str] | None = None
    registered_process: subprocess.Popen[str] | None = None

    def remember_process(child: subprocess.Popen[str]) -> None:
        # Failed startups stop their process internally and return None.
        # Keep the original object for registration cleanup on every path.
        nonlocal registered_process
        registered_process = child
        if on_process_start is not None:
            on_process_start(child)

    try:
        ok, message, process = run_openvpn_until_ready(
            config_file,
            keep_alive=True,
            route_nopull=True,
            timeout=min(OPENVPN_TEST_TIMEOUT_SECONDS, 15),
            dev=interface,
            log_live=False,
            cancel_event=cancel_event,
            on_process_start=remember_process,
        )
        if cancel_event is not None and cancel_event.is_set():
            return False, 0, "节点测试已取消"
        if not ok or process is None:
            return False, 0, message
        setup_test_policy_routing(interface, table)
        if cancel_event is not None and cancel_event.is_set():
            return False, 0, "节点测试已取消"
        return measure_tunnel_http_latency(interface, cancel_event=cancel_event)
    except subprocess.CalledProcessError as exc:
        error = (exc.stderr or exc.stdout or str(exc)).strip()
        return False, 0, f"测试隧道策略路由配置失败: {error}"
    except Exception as exc:
        return False, 0, f"测试隧道异常: {exc}"
    finally:
        try:
            cleanup_test_policy_routing(interface, table)
        finally:
            try:
                stop_process(process)
            finally:
                if on_process_end is not None and registered_process is not None:
                    on_process_end(registered_process)


def migrate_legacy_node_latencies() -> int:
    nodes = read_nodes()
    changed = 0
    for node in nodes:
        if node.get("latency_source") == LATENCY_SOURCE:
            continue
        node_changed = False
        if parse_int(node.get("latency_ms")):
            node["latency_ms"] = 0
            node_changed = True
        node["latency_source"] = ""
        if node.get("probe_status") == NODE_STATUS_AVAILABLE:
            node["probe_status"] = NODE_STATUS_QUEUED
            node["probe_message"] = "已加入检测队列，等待通过 VPN 隧道请求 Google 204 重新测量真实延时"
            node_changed = True
        if node_changed:
            changed += 1
    if changed:
        write_json(NODES_FILE, sort_all_nodes(nodes))
    return changed


def test_node_by_id(node_id: str) -> dict[str, Any]:
    generation, cancel_event = begin_single_node_test()
    try:
        with APP.lock:
            nodes = read_nodes()
            node = next((item for item in nodes if item.get("id") == node_id), None)
            if not node:
                raise ValueError(f"Node not found: {node_id}")
            config_text = node.get("config_text") or ""
            h = str(node.get("remote_host") or node.get("ip"))
            p = parse_int(node.get("remote_port"))

        temp_path = test_config_path(node_id)
        idx = None
        try:
            try:
                CONFIG_DIR.mkdir(exist_ok=True, parents=True)
                temp_path.write_text(config_text, encoding="utf-8")
            except OSError as exc:
                raise RuntimeError(f"Failed to write temp config file: {exc}") from exc

            if cancel_event.is_set() or not single_node_test_is_current(generation, cancel_event):
                raise NodeTestCancelled("本次单节点检测已被新的检测请求取代")
            idx = get_free_test_index()
            ok, latency, message = validate_node_tunnel_latency(
                str(temp_path),
                idx,
                cancel_event,
                on_process_start=lambda process: register_single_node_test_process(generation, process),
                on_process_end=lambda process: unregister_single_node_test_process(generation, process),
            )
        finally:
            if idx is not None:
                release_test_index(idx)
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

        if cancel_event.is_set() or not single_node_test_is_current(generation, cancel_event):
            raise NodeTestCancelled("本次单节点检测已被新的检测请求取代")

        temp_node = {
            "id": node_id,
            "ip": h,
            "remote_host": h,
            "remote_port": p,
            "owner": "",
            "asn": "",
            "as_name": "",
            "location": "",
            "ip_type": "",
            "quality": "",
        }
        if ok:
            vpn_utils.enrich_ip_info([temp_node], cancel_event=cancel_event)

        if cancel_event.is_set() or not single_node_test_is_current(generation, cancel_event):
            raise NodeTestCancelled("本次单节点检测已被新的检测请求取代")

        with APP.lock:
            nodes = read_nodes()
            node = next((item for item in nodes if item.get("id") == node_id), None)
            if node:
                node["latency_ms"] = latency
                node["latency_source"] = LATENCY_SOURCE
                node["probe_status"] = NODE_STATUS_AVAILABLE if ok else NODE_STATUS_UNAVAILABLE
                node["probe_message"] = message
                node["probed_at"] = time.time()
                if ok:
                    node["owner"] = temp_node["owner"]
                    node["asn"] = temp_node["asn"]
                    node["as_name"] = temp_node["as_name"]
                    node["location"] = temp_node["location"]
                    node["ip_type"] = temp_node["ip_type"]
                    node["quality"] = temp_node["quality"]

                sorted_nodes = sort_all_nodes(nodes)
                write_json(NODES_FILE, sorted_nodes)
                res = next((item for item in sorted_nodes if item.get("id") == node_id), node)
                return res
            return {}
    finally:
        finish_single_node_test(generation, cancel_event)


def test_multiple_nodes(node_ids: list[str], worker_count: int | None = None) -> list[dict[str, Any]]:
    try:
        requested_workers = int(worker_count if worker_count is not None else NODE_TEST_WORKERS)
    except (TypeError, ValueError):
        requested_workers = NODE_TEST_WORKERS
    worker_count = max(MIN_NODE_TEST_WORKERS, min(MAX_NODE_TEST_WORKERS, requested_workers))
    selected_ids = {str(node_id) for node_id in node_ids if node_id}
    pending: queue.Queue[dict[str, Any]] = queue.Queue()
    cancel_event = threading.Event()
    # Reserve the batch before mutating nodes. A rejected concurrent caller
    # must not reset the running batch's completed nodes to queued.
    with APP.node_test_state_lock:
        if APP.node_test_batch_active:
            raise RuntimeError("节点测试队列已经在运行")
        APP.node_test_batch_active = True
        APP.node_test_cancel_event = cancel_event
        APP.node_test_pending_queue = pending

    try:
        results = _run_batch(selected_ids, worker_count, pending, cancel_event)
    finally:
        clear_batch_probe_statuses()
        with APP.node_test_state_lock:
            APP.node_test_batch_active = False
            APP.node_test_cancel_event = None
            APP.node_test_pending_queue = None
    if cancel_event.is_set():
        raise NodeTestCancelled("节点测试已被更新操作取消")
    return results


def _probe_batch_node(n_info: dict[str, Any], cancel_event: threading.Event) -> dict[str, Any] | None:
    if cancel_event.is_set():
        return None
    node_id = n_info["id"]
    temp_path = test_config_path(node_id)
    tun_idx = None
    try:
        temp_path.write_text(n_info.get("config_text") or "", encoding="utf-8")
        if cancel_event.is_set():
            return None
        tun_idx = get_free_test_index()
        ok, latency, message = validate_node_tunnel_latency(
            str(temp_path),
            tun_idx,
            cancel_event,
            on_process_start=register_node_test_process,
            on_process_end=unregister_node_test_process,
        )
    finally:
        if tun_idx is not None:
            release_test_index(tun_idx)
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass

    if cancel_event.is_set():
        return None
    host = str(n_info.get("remote_host") or n_info.get("ip"))
    return {
        "id": node_id,
        "ip": n_info.get("ip") or host,
        "remote_host": host,
        "remote_port": parse_int(n_info.get("remote_port")),
        "latency_ms": latency,
        "latency_source": LATENCY_SOURCE,
        "probe_status": NODE_STATUS_AVAILABLE if ok else NODE_STATUS_UNAVAILABLE,
        "probe_message": message,
        "probed_at": time.time(),
        "owner": "",
        "asn": "",
        "as_name": "",
        "location": "",
        "ip_type": "",
        "quality": "",
    }


def _run_batch(
    selected_ids: set[str],
    worker_count: int,
    pending: queue.Queue[dict[str, Any]],
    cancel_event: threading.Event,
) -> list[dict[str, Any]]:
    CONFIG_DIR.mkdir(exist_ok=True, parents=True)
    with APP.lock:
        nodes = read_nodes()
        to_test = [n for n in nodes if str(n.get("id") or "") in selected_ids]
        if not to_test:
            return []
        for node in to_test:
            node["probe_status"] = NODE_STATUS_QUEUED
            node["probe_message"] = f"已加入检测队列，等待 {worker_count} 线程工作器处理"
        write_json(NODES_FILE, sort_all_nodes(nodes))

    for node in to_test:
        if cancel_event.is_set():
            break
        set_batch_probe_status(str(node["id"]), NODE_STATUS_QUEUED)
        pending.put(node)

    results: dict[str, dict[str, Any]] = {}
    dirty: dict[str, dict[str, Any]] = {}
    errors: list[BaseException] = []
    result_lock = threading.Lock()
    persist_lock = threading.Lock()
    total = len(to_test)
    last_state_update_at = 0.0
    last_persisted_at = time.monotonic()

    def checkpoint() -> None:
        nonlocal dirty, last_persisted_at
        if not persist_lock.acquire(blocking=False):
            return
        try:
            with result_lock:
                if not dirty or len(results) == total or cancel_event.is_set():
                    return
                if (
                    len(dirty) < NODE_TEST_PERSIST_BATCH_SIZE
                    and time.monotonic() - last_persisted_at < NODE_TEST_PERSIST_INTERVAL_SECONDS
                ):
                    return
                # Transfer just the delta. New workers can fill the next one
                # while the current chunk is being written.
                batch, dirty = dirty, {}
            with APP.lock:
                checkpoint_node_results(batch)
            last_persisted_at = time.monotonic()
        finally:
            persist_lock.release()

    def fail(exc: BaseException) -> None:
        with result_lock:
            if errors:
                return
            errors.append(exc)
        _cancel_batch()

    def worker() -> None:
        nonlocal last_state_update_at
        try:
            while not cancel_event.is_set():
                try:
                    node = pending.get_nowait()
                except queue.Empty:
                    return
                try:
                    node_id = str(node["id"])
                    set_batch_probe_status(node_id, NODE_STATUS_TESTING)
                    result = _probe_batch_node(node, cancel_event)
                    if result is None or cancel_event.is_set():
                        return
                    set_batch_probe_status(node_id, result["probe_status"])
                    with result_lock:
                        results[node_id] = dirty[node_id] = result
                        completed = len(results)
                        now = time.monotonic()
                        report = completed == total or now - last_state_update_at >= 1.0
                        if report:
                            last_state_update_at = now
                    if report:
                        APP.set_state(last_check_message=(
                            f"{worker_count} 线程并发检测节点：已完成 {completed}/{total}，"
                            f"队列剩余 {pending.qsize()}"
                        ))
                    checkpoint()
                finally:
                    pending.task_done()
        except BaseException as exc:
            # Probe failures are normal results. Infrastructure failures
            # (including status/checkpoint I/O) must reach the coordinator.
            fail(exc)

    started: list[threading.Thread] = []
    try:
        count = min(worker_count, total)
        APP.set_state(last_check_message=f"已将 {total} 个节点加入队列，使用 {count} 个线程并发检测")
        for index in range(count):
            if cancel_event.is_set():
                break
            thread = threading.Thread(target=worker, name=f"node-test-{index + 1}", daemon=True)
            thread.start()
            started.append(thread)
    except BaseException as exc:
        fail(exc)
    finally:
        # This finite queue has no producers after startup. Joining workers
        # also handles partial startup and cannot wait on abandoned tasks.
        for thread in started:
            thread.join()

    if not cancel_event.is_set():
        successful = [r for r in results.values() if r["probe_status"] == NODE_STATUS_AVAILABLE]
        if successful:
            try:
                vpn_utils.enrich_ip_info(successful, cancel_event=cancel_event)
            except Exception as exc:
                print(f"[test_multiple_nodes] 批量富化 IP 失败: {exc}", flush=True)

    # Compact checkpoints and merge final metadata once, even on cancellation.
    # If storage is still unavailable, preserve the original worker exception.
    try:
        with APP.lock:
            current_nodes = read_nodes()
            for node in current_nodes:
                node_id = str(node.get("id") or "")
                if node_id in results:
                    node.update(results[node_id])
                elif (
                    cancel_event.is_set()
                    and node_id in selected_ids
                    and node.get("probe_status") in (NODE_STATUS_QUEUED, NODE_STATUS_TESTING, NODE_STATUS_NOT_CHECKED)
                ):
                    node["probe_status"] = NODE_STATUS_QUEUED
                    node["probe_message"] = "检测中断，等待重新入队" if errors else "检测被更新节点操作取消，等待重新入队"
            write_json(NODES_FILE, sort_all_nodes(current_nodes))
    except Exception as exc:
        if errors:
            raise errors[0] from exc
        raise
    if errors:
        raise errors[0]
    if cancel_event.is_set():
        APP.set_state(last_check_message="当前测试队列已取消并清空")
    return list(results.values())
