#!/usr/bin/env python3
from __future__ import annotations

import base64
import csv
import json
import os
import queue
import re
import select
import shlex
import signal
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor

# Prefer IPv4 resolution to avoid slow AAAA DNS timeouts (e.g. in WSL),
# but fall back to system default (IPv6) if IPv4 resolution fails.
# This ensures pure-IPv6 VPS (with NAT64/clatd) can still function.
_orig_getaddrinfo = socket.getaddrinfo
def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if family == 0:
        if isinstance(host, str) and ":" in host:
            return _orig_getaddrinfo(host, port, socket.AF_INET6, type, proto, flags)
        # Try IPv4 first for speed; fall back to system default (allows IPv6/NAT64)
        try:
            results = _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
            if results:
                return results
        except socket.gaierror:
            pass
        return _orig_getaddrinfo(host, port, 0, type, proto, flags)
    return _orig_getaddrinfo(host, port, family, type, proto, flags)
socket.getaddrinfo = _ipv4_getaddrinfo

class DualStackHTTPServer(ThreadingHTTPServer):
    def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True):
        host, port = server_address
        if ":" in host or host == "":
            self.address_family = socket.AF_INET6
        else:
            self.address_family = socket.AF_INET
        
        try:
            super().__init__(server_address, RequestHandlerClass, bind_and_activate)
        except OSError as e:
            if self.address_family == socket.AF_INET6:
                fallback_host = "0.0.0.0" if host in ("::", "") else "127.0.0.1"
                print(f"[警告] 绑定 Web 管理后台 IPv6 {host}:{port} 失败 ({e})，正在尝试回退至 IPv4 {fallback_host} ...", flush=True)
                # 关闭第一次失败时可能已创建的 socket
                try:
                    self.socket.close()
                except Exception:
                    pass
                self.address_family = socket.AF_INET
                super().__init__((fallback_host, port), RequestHandlerClass, bind_and_activate)
            else:
                raise e

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            try:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except OSError:
                pass
        super().server_bind()

import vpn_utils
import proxy_server
from vpngate_app.web_api import create_handler

from vpngate_app.config import (
    API_URL, AUTH_FILE, BLACKLIST_FILE, CHECK_INTERVAL_SECONDS, CONFIG_DIR, DATA_DIR,
    DEFAULT_GLOBAL_NODE_LIMIT, DEFAULT_MAX_SCAN_ROWS, DEFAULT_NODE_AUTO_RETEST_SECONDS_PER_NODE,
    DEFAULT_NODE_POOL_MODE, DEFAULT_NODE_TEST_WORKERS, DEFAULT_REGION_NODE_LIMIT, INITIAL_CONNECT_TEST_LIMIT,
    INVALID_BACKOFF_SECONDS, LOCAL_PROXY_HOST, MANUAL_TEST_NODE_LIMIT,
    MAX_GLOBAL_NODE_LIMIT, MAX_NODE_AUTO_RETEST_SECONDS_PER_NODE, MAX_NODE_TEST_WORKERS,
    MAX_REGION_NODE_LIMIT, MAX_SCAN_ROWS_LIMIT, MIN_GLOBAL_NODE_LIMIT,
    MIN_NODE_AUTO_RETEST_SECONDS_PER_NODE, MIN_NODE_TEST_WORKERS,
    MIN_REGION_NODE_LIMIT, MIN_SCAN_ROWS, NODE_POOL_MODES, NODES_FILE,
    OPENVPN_AUTH_PASS, OPENVPN_AUTH_USER, OPENVPN_CMD, OPENVPN_TEST_TIMEOUT_SECONDS,
    PROXY_INTERFACES, PROXY_PORTS, ROOT_DIR, STATE_FILE, UI_HOST, UI_PORT,
    UPSTREAM_PROXY_AUTH_FILE, WEB_DIR, env_int,
)
from vpngate_app.logging_io import Tee
from vpngate_app.logging_utils import log_to_json, read_log_entries
from vpngate_app.storage import (
    cached_node_count, load_ui_config, nodes_revision, read_json, read_nodes, update_ui_config, write_json,
)
from vpngate_app.traffic import TrafficMonitor
from vpngate_app.node_testing import (
    LATENCY_SOURCE, NODE_STATUS_AVAILABLE, NODE_STATUS_NOT_CHECKED, NODE_STATUS_QUEUED,
    NODE_STATUS_TESTING, NODE_STATUS_UNAVAILABLE, NodeTestCancelled, cancel_active_node_tests,
    configure_backend as configure_node_testing, country_matches,
    batch_probe_revision, batch_probe_statuses,
    measure_proxy_http_latency, migrate_legacy_node_latencies,
    node_test_is_active, normalized_country_name,
    sort_all_nodes, test_multiple_nodes, test_node_by_id,
)
from vpngate_app.openvpn_runtime import (
    configure_state_writer as configure_openvpn_state_writer,
    ensure_dirs, kill_existing_openvpn_processes, run_openvpn_until_ready, stop_process,
)
from vpngate_app.policy_routing import cleanup_policy_routing, setup_policy_routing
from vpngate_app.common import parse_int, safe_name
from vpngate_app.vpngate_source import (
    cached_nodes, configure_state_writer, fetch_api_text, fetch_candidates,
    load_blacklist, row_to_node,
)

lock = threading.RLock()
maintenance_lock = threading.Lock()
active_sessions: dict[str, float] = {}
proxy_connection_condition = threading.Condition()
active_proxy_connection_operations = 0

traffic_monitor = TrafficMonitor(PROXY_INTERFACES)
sample_traffic_slot = traffic_monitor.sample_slot
reset_traffic_stats = traffic_monitor.reset
traffic_slot_payload = traffic_monitor.slot_payload
traffic_state_payload = traffic_monitor.snapshot
traffic_collector_loop = traffic_monitor.run

proxy_slot_locks = [threading.Lock() for _ in PROXY_PORTS]
reserved_node_slots: dict[str, int] = {}
proxy_slots_runtime: list[dict[str, Any]] = [
    {
        "process": None,
        "active_node_id": "",
        "connecting": False,
        "connected_at": 0.0,
        "latency_ms": 0,
        "proxy_ok": False,
        "proxy_ip": "-",
        "proxy_latency_ms": 0,
        "error": "",
        "using_fallback": False,
        "degradation": {},
        "waiting_node_refresh": False,
        "degraded_retry_at": 0.0,
        "switch_country": "",
        "last_health_check": 0.0,
        "last_google204_check": 0.0,
        "google204_timeout_failures": 0,
        "connection_generation": 0,
    }
    for _ in PROXY_PORTS
]

last_collector_heartbeat = 0.0
initial_node_pool_test_done = False
server_start_time = time.time()
# While a batch rewrites the staging file, only the previous verified pool is
# eligible for failover. Its rows are shared read-only across the five slots.
maintenance_pool: list[dict[str, Any]] | None = None
maintenance_failures: dict[str, dict[str, Any]] = {}
maintenance_error = ""
exit_check_backoff: dict[str, float] = {}
EXIT_CHECK_RETRY_SECONDS = 15
shutdown_requested = threading.Event()
PENDING_NODE_TEST_RETRY_SECONDS = env_int("PENDING_NODE_TEST_RETRY_SECONDS", 10, 1, 300)
ACTIVE_PROXY_GOOGLE204_INTERVAL_SECONDS = env_int("ACTIVE_PROXY_GOOGLE204_INTERVAL_SECONDS", 30, 1, 3600)
ACTIVE_PROXY_GOOGLE204_TIMEOUT_LIMIT = env_int("ACTIVE_PROXY_GOOGLE204_TIMEOUT_LIMIT", 5, 1, 100)
# 自动切换所有降级均失败后进入“等待节点刷新”状态的冷却间隔；
# 冷却期内不重复计算降级链，避免 1 秒级守护循环过度重试。
DEGRADED_RETRY_SECONDS = env_int("DEGRADED_RETRY_SECONDS", 60, 5, 3600)
PENDING_NODE_PROBE_STATUSES = (None, NODE_STATUS_QUEUED, NODE_STATUS_NOT_CHECKED, NODE_STATUS_TESTING)
node_test_state_lock = threading.Lock()
node_test_process_lock = threading.Lock()
node_test_batch_active = False
node_test_cancel_event: threading.Event | None = None
node_test_pending_queue: queue.Queue[dict[str, Any]] | None = None
active_node_test_processes: set[subprocess.Popen[str]] = set()
node_refresh_pending = threading.Event()
node_test_start_pending = threading.Event()


def configured_node_pool(config: dict[str, Any]) -> tuple[str, int]:
    if config.get("node_pool_mode") == "global":
        return "global", int(config.get("global_node_limit", DEFAULT_GLOBAL_NODE_LIMIT))
    return "region", int(config.get("region_node_limit", DEFAULT_REGION_NODE_LIMIT))


def node_pool_payload(config: dict[str, Any], region_count: int) -> dict[str, Any]:
    mode, limit = configured_node_pool(config)
    return {
        "node_pool_mode": mode,
        "region_node_limit": int(config.get("region_node_limit", DEFAULT_REGION_NODE_LIMIT)),
        "global_node_limit": int(config.get("global_node_limit", DEFAULT_GLOBAL_NODE_LIMIT)),
        "node_cache_size": limit if mode == "global" else limit * region_count,
    }


def configured_node_test_workers(config: dict[str, Any] | None = None) -> int:
    config = config or load_ui_config()
    return int(config.get("node_test_workers", DEFAULT_NODE_TEST_WORKERS))


def configured_max_scan_rows(config: dict[str, Any] | None = None) -> int:
    config = config or load_ui_config()
    return int(config.get("max_scan_rows", DEFAULT_MAX_SCAN_ROWS))


def configured_node_retest_seconds(config: dict[str, Any] | None = None) -> int:
    config = config or load_ui_config()
    return int(
        config.get(
            "node_auto_retest_seconds_per_node",
            DEFAULT_NODE_AUTO_RETEST_SECONDS_PER_NODE,
        )
    )


def set_state(**updates: Any) -> None:
    # set_state is called by the collector, node workers, OpenVPN readers and
    # HTTP handlers. Keep the complete read/modify/write transaction serialized.
    with lock:
        state = get_state()
        state.update(updates)
        write_json(STATE_FILE, state)

configure_state_writer(set_state)
configure_openvpn_state_writer(set_state)
configure_node_testing(sys.modules[__name__])

def get_state() -> dict[str, Any]:
    state = read_json(STATE_FILE, {})
    config = load_ui_config()
    state.pop("password", None)
    state["maintenance_running"] = (
        maintenance_lock.locked()
        or node_refresh_pending.is_set()
        or node_test_start_pending.is_set()
        or node_test_batch_active
    )
    state["api_url"] = API_URL
    state["fetch_interval_seconds"] = node_pool_retest_interval_seconds(
        seconds_per_node=configured_node_retest_seconds(config)
    )
    state.setdefault("check_interval_seconds", CHECK_INTERVAL_SECONDS)
    state["proxy_ports"] = list(PROXY_PORTS)
    state.setdefault("last_fetch_status", "not_started")
    state.setdefault("last_check_message", "")
    return state


WEB_DIR = ROOT_DIR / "web"


def load_web_asset(filename: str) -> str:
    path = WEB_DIR / filename
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Unable to load Web UI asset: {path}") from exc


LOGIN_HTML = load_web_asset("login.html")
INDEX_HTML = load_web_asset("index.html")







def proxy_slot_index(value: Any) -> int:
    try:
        index = int(value) - 1
    except (TypeError, ValueError):
        raise ValueError("代理编号必须是 1 到 5")
    if index < 0 or index >= len(PROXY_PORTS):
        raise ValueError("代理编号必须是 1 到 5")
    return index


def slot_process_running(index: int) -> bool:
    process = proxy_slots_runtime[index].get("process")
    return isinstance(process, subprocess.Popen) and process.poll() is None


def cleanup_slot_policy_routing(index: int) -> None:
    interface = PROXY_INTERFACES[index]
    table = 100 + index
    cleanup_policy_routing(interface, table, 20000 + index)


def setup_slot_policy_routing(index: int) -> None:
    interface = PROXY_INTERFACES[index]
    table = 100 + index
    setup_policy_routing(interface, table, 20000 + index)


def _stop_proxy_slot_locked(index: int, reason: str = "", *, replacing: bool = False) -> None:
    runtime = proxy_slots_runtime[index]
    sample_traffic_slot(index)
    stop_process(runtime.get("process"))
    proxy_server.invalidate_dns_cache(PROXY_INTERFACES[index])
    cleanup_slot_policy_routing(index)
    runtime.update(
        process=None,
        active_node_id="",
        connecting=replacing,
        connected_at=0.0,
        latency_ms=0,
        proxy_ok=False,
        proxy_ip="-",
        proxy_latency_ms=0,
        error=reason,
        using_fallback=False,
        switch_country=runtime.get("switch_country", "") if replacing else "",
        health_failures=0,
        last_google204_check=0.0,
        google204_timeout_failures=0,
        connection_generation=int(runtime.get("connection_generation") or 0) + 1,
    )


def stop_proxy_slot(index: int, reason: str = "") -> None:
    with proxy_slot_locks[index]:
        _stop_proxy_slot_locked(index, reason)


def stop_all_proxy_slots() -> None:
    for index in range(len(PROXY_PORTS)):
        stop_proxy_slot(index, "服务停止")


def node_for_runtime(index: int, nodes: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    node_id = str(proxy_slots_runtime[index].get("active_node_id") or "")
    if not node_id:
        return None
    source = nodes if nodes is not None else read_nodes()
    return next((node for node in source if node.get("id") == node_id), None)


def mutate_cached_node(node_id: str, mutator: Any) -> dict[str, Any] | None:
    """Update one node against the latest file snapshot without stale overwrites."""
    with lock:
        nodes = read_nodes()
        node = next((item for item in nodes if str(item.get("id") or "") == node_id), None)
        if node is None:
            return None
        changed = mutator(node)
        if changed is not False:
            write_json(NODES_FILE, sort_all_nodes(nodes))
        return dict(node)


def _begin_pool_maintenance() -> list[dict[str, Any]]:
    global maintenance_pool, maintenance_error
    maintenance_error = ""
    wait_for_proxy_connections()
    with lock:
        previous = read_nodes()
        if initial_node_pool_test_done:
            maintenance_pool = previous
        return previous


def _apply_maintenance_failures(rows: list[dict[str, Any]]) -> bool:
    """Merge newer live failures before ranking or publishing a batch, under lock."""
    changed = False
    for row in rows:
        failure = maintenance_failures.get(str(row.get("id") or ""))
        if failure and failure["probed_at"] >= _node_timestamp(row, "probed_at", default=0):
            if any(row.get(key) != value for key, value in failure.items()):
                row.update(failure)
                changed = True
    return changed


def _end_pool_maintenance(completed: bool) -> None:
    global maintenance_pool
    with lock:
        maintenance_pool = None
        if completed:
            for runtime in proxy_slots_runtime:
                runtime["waiting_node_refresh"] = False
        if maintenance_failures:
            try:
                rows = read_nodes()
                if _apply_maintenance_failures(rows):
                    write_json(NODES_FILE, sort_all_nodes(rows))
            finally:
                maintenance_failures.clear()


def _record_node_failure(node_id: str, message: str) -> None:
    changes = dict(
        probe_status=NODE_STATUS_UNAVAILABLE, probe_message=message,
        latency_ms=0, latency_source=LATENCY_SOURCE, probed_at=time.time(),
    )
    with lock:
        if maintenance_pool is not None:
            maintenance_failures[node_id] = changes
        else:
            mutate_cached_node(node_id, lambda row: row.update(changes))


def _unavailable_for_retry() -> set[str]:
    with lock:
        now = time.monotonic()
        for node_id, deadline in list(exit_check_backoff.items()):
            if now >= deadline:
                del exit_check_backoff[node_id]
        return maintenance_failures.keys() | exit_check_backoff.keys()


def begin_proxy_connection(allow_during_maintenance: bool = False) -> None:
    global active_proxy_connection_operations
    with proxy_connection_condition:
        if shutdown_requested.is_set():
            raise RuntimeError("服务正在停止")
        maintenance_pending = (
            maintenance_lock.locked()
            or node_refresh_pending.is_set()
            or node_test_start_pending.is_set()
            or node_test_batch_active
        )
        if maintenance_pending and not (allow_during_maintenance and maintenance_pool is not None):
            raise RuntimeError("节点维护或测试正在运行，请完成后再连接代理")
        active_proxy_connection_operations += 1


def end_proxy_connection() -> None:
    global active_proxy_connection_operations
    with proxy_connection_condition:
        active_proxy_connection_operations = max(0, active_proxy_connection_operations - 1)
        proxy_connection_condition.notify_all()


def wait_for_proxy_connections() -> None:
    with proxy_connection_condition:
        while active_proxy_connection_operations:
            proxy_connection_condition.wait(timeout=0.5)


def used_node_ids(exclude_index: int | None = None) -> set[str]:
    active = {
        str(runtime.get("active_node_id"))
        for index, runtime in enumerate(proxy_slots_runtime)
        if index != exclude_index and runtime.get("active_node_id") and slot_process_running(index)
    }
    with lock:
        active.update(node_id for node_id, index in reserved_node_slots.items() if index != exclude_index)
    return active


def configured_fixed_node_ids(config: dict[str, Any] | None = None) -> set[str]:
    config = config or load_ui_config()
    return {
        str(slot.get("last_node_id"))
        for slot in config.get("proxy_slots", [])
        if slot.get("switch_mode") == "fixed" and slot.get("last_node_id")
    }


def node_matches_ip_type(node: dict[str, Any], ip_type: str) -> bool:
    if ip_type == "residential":
        return node.get("ip_type") in ("residential", "mobile")
    if ip_type == "hosting":
        return node.get("ip_type") == "hosting"
    return True


def slot_node_falls_back(node: dict[str, Any], preferred_country: str, ip_type: str) -> bool:
    """当前节点是否未完全满足“首选地区 + IP 类型”配置（处于降级状态）。"""
    preferred_country = str(preferred_country or "").strip()
    ip_type = str(ip_type or "all")
    if not preferred_country and ip_type == "all":
        return False
    if preferred_country and not country_matches(node.get("country"), preferred_country):
        return True
    return not node_matches_ip_type(node, ip_type)


def verified_available(node: dict[str, Any]) -> bool:
    return (
        node.get("probe_status") == NODE_STATUS_AVAILABLE
        and node.get("latency_source") == LATENCY_SOURCE
        and parse_int(node.get("latency_ms")) > 0
    )


def slot_candidates(
    index: int,
    country_filter: str = "",
    nodes: list[dict[str, Any]] | None = None,
    config: dict[str, Any] | None = None,
    ip_type: str = "",
    allow_used: bool = False,
) -> list[dict[str, Any]]:
    """返回槽位候选节点。

    - ip_type 为空时使用槽位配置的 IP 类型；传 "all" 表示忽略 IP 类型限制。
    - allow_used=True 时允许选择已被其他代理端口占用的节点
      （降级级 c：允许重复连接）；排序优先未占用节点，其次延迟最低。
    """
    slot_config = (config or load_ui_config())["proxy_slots"][index]
    if not ip_type:
        ip_type = str(slot_config.get("routing_ip_type") or "all")
    used = used_node_ids(index)
    excluded = _unavailable_for_retry()
    nodes = read_nodes() if nodes is None else nodes
    used_countries = {
        normalized_country_name(node.get("country"))
        for node in nodes
        if str(node.get("id") or "") in used and node.get("country")
    }
    candidates = []
    for node in nodes:
        node_id = str(node.get("id") or "")
        if node_id in excluded or (not allow_used and node_id in used) or not verified_available(node):
            continue
        if not node_matches_ip_type(node, ip_type):
            continue
        if country_filter and not country_matches(node.get("country"), country_filter):
            continue
        candidates.append(node)

    def preference(node: dict[str, Any]) -> int:
        if allow_used:
            # 降级级 c：未被占用的节点优先，尽量避免不必要的重复连接
            return 0 if str(node.get("id") or "") not in used else 1
        return (
            0 if country_filter or normalized_country_name(node.get("country")) not in used_countries else 1
        )

    candidates.sort(
        key=lambda node: (
            preference(node),
            parse_int(node.get("latency_ms")) or 999999,
            -parse_int(node.get("score")),
        )
    )
    return candidates


def slot_connection_plan(
    index: int,
    target_country: str,
    nodes: list[dict[str, Any]],
    config: dict[str, Any],
    ip_type: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """按降级链逐级放宽候选条件，返回 (候选节点列表, 降级追踪信息)。

    等级 0：地区 + IP 类型（用户完整选项，无降级，plan 为 None）。
    降级一：保留地区要求（若配置了地区），放松其他非地区限制（忽略 IP 类型）。
    降级二：在满足地区要求的基础上，按“延迟最低且当前未连接”择优。
    降级三：允许重复连接，可复用已被其他端口占用的节点，保证端口可用。
    最终状态：以上全部失败返回空列表并标记 abnormal，由调用方进入等待节点刷新状态。
    仅配置 IP 类型而未配置地区时（target_country 为空），不做地区限定，
    直接全局按“IP 类型 → 延时最低 → 节点复用 → 等待刷新”降级。

    plan["steps"] 记录每一级降级的触发条件与调整内容，便于追踪与排查。
    所有降级步骤都是纯内存筛选，不涉及网络等待。
    """
    scope_label = normalized_country_name(target_country) if target_country else "全部地区"
    in_scope = "该地区" if target_country else "全局"
    steps: list[dict[str, Any]] = []

    def build_plan(tier: Any, adjustment: str) -> dict[str, Any]:
        return {"tier": tier, "adjustment": adjustment, "steps": steps}

    # 等级 0：地区 + IP 类型（用户明确选择的完整选项，最高优先级）
    candidates = slot_candidates(index, target_country, nodes, config, ip_type=ip_type)
    if candidates:
        return candidates, None
    steps.append({
        "tier": 0,
        "outcome": "无候选",
        "trigger": f"{scope_label} 内没有同时满足 IP 类型 {ip_type} 的可用节点",
    })

    # 降级一：保留地区要求（若配置了地区），放松其他非地区限制（忽略 IP 类型）
    steps.append({
        "tier": 1,
        "adjustment": "忽略 IP 类型，" + ("保留地区要求" if target_country else "不限地区"),
        "trigger": f"{scope_label} 内没有满足 IP 类型 {ip_type} 的节点",
    })
    candidates = slot_candidates(index, target_country, nodes, config, ip_type="all")
    if candidates:
        steps.append({
            "tier": 2,
            "adjustment": f"选择{in_scope}延迟最低且当前未连接的节点",
            "outcome": f"候选 {len(candidates)} 个",
        })
        return candidates, build_plan(
            2,
            f"降级为{'仅保留地区要求' if target_country else '不限地区'}，选择{in_scope}延迟最低且当前未连接的节点",
        )
    steps.append({
        "tier": 2,
        "outcome": "无候选",
        "trigger": f"{scope_label} 内没有可用的未连接节点",
    })

    # 降级三：允许重复连接，复用已被其他端口占用的节点
    steps.append({
        "tier": 3,
        "adjustment": "允许重复连接（节点可被多个端口复用）",
        "trigger": f"{scope_label} 内可用节点不足",
    })
    candidates = slot_candidates(index, target_country, nodes, config, ip_type="all", allow_used=True)
    if candidates:
        steps.append({
            "tier": 3,
            "outcome": f"候选 {len(candidates)} 个（含已占用节点）",
        })
        return candidates, build_plan(
            3,
            "允许重复连接：复用已被其他端口占用的节点以保证端口可用",
        )

    # 最终状态：系统异常，等待节点重新获取后再尝试连接
    steps.append({
        "tier": "abnormal",
        "adjustment": "进入等待节点刷新状态",
        "trigger": f"{scope_label} 在全部降级后仍无任何可用节点",
    })
    return [], build_plan("abnormal", "等待节点池刷新后重新连接")


class CandidateChanged(RuntimeError):
    """Another slot reserved or invalidated a candidate after selection."""


def connect_proxy_slot(
    index: int,
    node_id: str,
    update_preference: bool = False,
    allow_during_maintenance: bool = False,
    allow_shared: bool = False,
    degradation: dict[str, Any] | None = None,
) -> str:
    """建立代理槽位连接。

    - allow_shared=True 表示允许重复连接（降级级 c）：跳过“节点已被其他端口占用”的独占检查，
      用于节点池不足时保证每个端口都能建立有效访问。
    - degradation 为本次连接所采用的降级追踪信息（plan），用于 UI 展示与日志追踪。
    """
    node_id = str(node_id or "").strip()
    if not node_id:
        raise ValueError("节点 ID 不能为空")
    begin_proxy_connection(allow_during_maintenance)
    if not proxy_slot_locks[index].acquire(blocking=False):
        end_proxy_connection()
        raise RuntimeError(f"代理 {index + 1} 正在执行连接任务")
    runtime = proxy_slots_runtime[index]
    runtime["connecting"] = True
    runtime["error"] = ""
    reserved = False
    started_new_process = False
    switch_country = runtime.get("switch_country", "")
    try:
        # Reserve atomically, then release the global lock before network I/O.
        # Explicit requests may still select an untested node.
        with lock:
            if not update_preference:
                latest = load_ui_config()["proxy_slots"][index]
                if not latest.get("enabled", True) or (
                    latest.get("switch_mode") == "fixed" and latest.get("last_node_id") != node_id
                ):
                    raise CandidateChanged("代理配置已更新")
            nodes = maintenance_pool if maintenance_pool is not None else read_nodes()
            node = next((item for item in nodes if item.get("id") == node_id), None)
            if node is None:
                raise ValueError(f"找不到节点: {node_id}")
            if not update_preference and (
                node.get("probe_status") != NODE_STATUS_AVAILABLE or node_id in _unavailable_for_retry()
            ):
                raise CandidateChanged("候选节点已不可用或正在等待重试")
            if node_id in reserved_node_slots:
                raise CandidateChanged("候选节点正在连接")
            if not allow_shared and node_id in used_node_ids(index):
                raise CandidateChanged("该节点已被其他代理端口占用，请选择不同节点")
            reserved_node_slots[node_id] = index
            reserved = True

        _stop_proxy_slot_locked(index, replacing=True)
        config_path = CONFIG_DIR / f"proxy_{index + 1}.ovpn"
        CONFIG_DIR.mkdir(exist_ok=True, parents=True)
        config_path.write_text(str(node.get("config_text") or ""), encoding="utf-8")
        ok, message, process = run_openvpn_until_ready(
            str(config_path),
            keep_alive=True,
            route_nopull=True,
            timeout=OPENVPN_TEST_TIMEOUT_SECONDS,
            dev=PROXY_INTERFACES[index],
            cancel_event=shutdown_requested,
        )
        if not ok or process is None:
            if not shutdown_requested.is_set():
                _record_node_failure(node_id, message)
            raise RuntimeError(message)
        try:
            setup_slot_policy_routing(index)
        except Exception:
            stop_process(process)
            raise
        proxy_server.invalidate_dns_cache(PROXY_INTERFACES[index])
        sample_traffic_slot(index)
        runtime.update(
            process=process, active_node_id=node_id, connecting=True, connected_at=time.time(),
            proxy_ok=False, proxy_ip="-", proxy_latency_ms=0,
        )
        started_new_process = True

        slot_config = load_ui_config()["proxy_slots"][index]
        preferred_country = (
            str(node.get("country") or "").strip()
            if update_preference else str(slot_config.get("preferred_country") or "").strip()
        )
        ip_type = str(slot_config.get("routing_ip_type") or "all")
        latency = parse_int(node.get("latency_ms")) if node.get("latency_source") == LATENCY_SOURCE else 0
        runtime.update(
            process=process,
            active_node_id=node_id,
            connecting=True,
            latency_ms=latency,
            proxy_ok=False,
            error="",
            using_fallback=slot_node_falls_back(node, preferred_country, ip_type),
            health_failures=0,
            google204_timeout_failures=0,
            last_google204_check=0.0,
        )
        health = check_proxy_slot_health(index)
        if not health.get("ok"):
            # A shared IP lookup outage is not evidence of a bad VPN profile.
            with lock:
                exit_check_backoff[node_id] = time.monotonic() + EXIT_CHECK_RETRY_SECONDS
            raise RuntimeError(str(health.get("error") or "出口检测失败"))
        latency_ok, latency, latency_message = measure_proxy_http_latency(index)
        if not latency_ok:
            _record_node_failure(node_id, latency_message)
            raise RuntimeError(latency_message)
        with lock:
            exit_check_backoff.pop(node_id, None)
            if maintenance_pool is None and node.get("probe_status") != NODE_STATUS_AVAILABLE:
                mutate_cached_node(node_id, lambda current: current.update(probe_status=NODE_STATUS_AVAILABLE))

        def persist_slot_selection(config: dict[str, Any]) -> None:
            persisted_slot = config["proxy_slots"][index]
            if not update_preference and not persisted_slot.get("enabled", True):
                raise RuntimeError("已在面板中停用")
            if (not update_preference and persisted_slot.get("switch_mode") == "fixed"
                    and persisted_slot.get("last_node_id") != node_id):
                raise CandidateChanged("固定节点配置已更新")
            if update_preference:
                persisted_slot["preferred_country"] = str(node.get("country") or "").strip()
            persisted_slot["last_node_id"] = node_id
            persisted_slot["enabled"] = True

        config = update_ui_config(persist_slot_selection)
        preferred_country = str(config["proxy_slots"][index].get("preferred_country") or "").strip()
        ip_type = str(config["proxy_slots"][index].get("routing_ip_type") or "all")
        current_degradation = degradation or {}
        runtime.update(
            proxy_ok=True,
            proxy_ip=health.get("ip", "-"),
            proxy_latency_ms=latency,
            google204_timeout_failures=0,
            last_google204_check=time.time(),
            switch_country="",
            using_fallback=slot_node_falls_back(node, preferred_country, ip_type) or bool(current_degradation),
            degradation=current_degradation,
            waiting_node_refresh=False,
        )
        runtime["connecting"] = False
        log_to_json(
            "INFO", f"Proxy{index + 1}",
            f"已连接 {node_id}，接口 {PROXY_INTERFACES[index]}，端口 {PROXY_PORTS[index]}"
            + (f"，降级等级 {degradation.get('tier')}" if degradation else ""),
        )
        return f"代理 {index + 1} 已连接 {normalized_country_name(node.get('country'))} 节点"
    except Exception as exc:
        if started_new_process:
            _stop_proxy_slot_locked(index, str(exc))
            runtime["switch_country"] = switch_country
        else:
            runtime["connecting"] = False
            runtime["error"] = str(exc)
        raise
    finally:
        if reserved:
            with lock:
                if reserved_node_slots.get(node_id) == index:
                    reserved_node_slots.pop(node_id, None)
        proxy_slot_locks[index].release()
        end_proxy_connection()


def check_proxy_slot_health(index: int) -> dict[str, Any]:
    runtime = proxy_slots_runtime[index]
    if not slot_process_running(index):
        return {"ok": False, "error": "OpenVPN 进程未运行"}
    interface = PROXY_INTERFACES[index]
    if sys.platform.startswith("linux") and not Path(f"/sys/class/net/{interface}").exists():
        return {"ok": False, "error": f"虚拟网卡 {interface} 不存在"}
    command = [
        "curl", "-sS", "-w", "\n%{time_total} %{http_code}",
        "-x", f"socks5h://127.0.0.1:{PROXY_PORTS[index]}",
        "http://api.ipify.org", "--max-time", "8",
    ]
    username, password = proxy_server.get_proxy_credentials()
    if username is not None and password is not None:
        command.extend(["--proxy-user", f"{username}:{password}"])
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        lines = result.stdout.strip().splitlines()
        if result.returncode == 0 and len(lines) >= 2:
            timing, status = lines[-1].split()
            if status == "200" and lines[0].strip():
                return {"ok": True, "ip": lines[0].strip(), "latency_ms": int(float(timing) * 1000)}
        return {"ok": False, "error": result.stderr.strip() or "出口 IP 检测失败"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def test_proxy_slot_health(index: int) -> dict[str, Any]:
    """Run a manual health check without applying a result to a newer tunnel."""
    if maintenance_lock.locked() or node_refresh_pending.is_set() or node_test_batch_active:
        raise RuntimeError("节点维护或测试正在运行，请完成后再检测代理")
    runtime = proxy_slots_runtime[index]
    process = runtime.get("process")
    generation = int(runtime.get("connection_generation") or 0)
    node_id = str(runtime.get("active_node_id") or "")
    result = check_proxy_slot_health(index)
    if not proxy_slot_locks[index].acquire(blocking=False):
        raise RuntimeError("代理连接正在变化，本次检测结果已丢弃")
    try:
        if (
            runtime.get("process") is not process
            or int(runtime.get("connection_generation") or 0) != generation
            or str(runtime.get("active_node_id") or "") != node_id
        ):
            raise RuntimeError("代理连接已切换，本次检测结果已丢弃")
        runtime.update(
            proxy_ok=bool(result.get("ok")),
            proxy_ip=result.get("ip", "-") if result.get("ok") else "-",
            proxy_latency_ms=result.get("latency_ms", 0),
            error="" if result.get("ok") else str(result.get("error") or "检测失败"),
        )
        return result
    finally:
        proxy_slot_locks[index].release()


def node_probe_progress_text(nodes: list[dict[str, Any]] | None = None) -> str:
    nodes = read_nodes() if nodes is None else nodes
    live_statuses = batch_probe_statuses()
    tracked_nodes = [node for node in nodes if node.get("id")]
    total = len(tracked_nodes)
    if not total:
        return "正在获取节点列表..."

    queued = 0
    testing = 0
    available = 0
    unavailable = 0
    for node in tracked_nodes:
        status = live_statuses.get(str(node.get("id") or ""), node.get("probe_status"))
        if status == NODE_STATUS_TESTING:
            testing += 1
        elif status == NODE_STATUS_AVAILABLE:
            available += 1
        elif status == NODE_STATUS_UNAVAILABLE:
            unavailable += 1
        else:
            queued += 1

    completed = available + unavailable
    pending = queued + testing
    percent = int(completed * 100 / total) if total else 0
    return (
        f"已完成 {completed}/{total}（{percent}%），"
        f"剩余 {pending}，检测中 {testing}，等待测试 {queued}，"
        f"可用 {available}，不可用 {unavailable}"
    )


def auto_proxy_connection_wait_reason() -> str:
    with node_test_state_lock:
        if not initial_node_pool_test_done:
            wait_kind = "正在进行初次节点池测试"
        elif node_refresh_pending.is_set():
            wait_kind = "正在更新节点池"
        elif node_test_start_pending.is_set() or node_test_batch_active:
            wait_kind = "正在进行节点连接测试"
        else:
            wait_kind = ""
    if wait_kind:
        return f"{wait_kind}：{node_probe_progress_text()}。"
    return ""


def ensure_proxy_slot(
    index: int,
    nodes: list[dict[str, Any]] | None = None,
    config: dict[str, Any] | None = None,
    allow_during_maintenance: bool = False,
) -> None:
    if proxy_slots_runtime[index].get("connecting"):
        return
    ui_config = config or load_ui_config()
    slot_config = ui_config["proxy_slots"][index]
    if not slot_config.get("enabled", True):
        if slot_process_running(index):
            stop_proxy_slot(index, "已在面板中停用")
        return
    nodes = read_nodes() if nodes is None else nodes
    current = node_for_runtime(index, nodes)
    wait_reason = "" if allow_during_maintenance else auto_proxy_connection_wait_reason()
    if wait_reason:
        if not slot_process_running(index):
            proxy_slots_runtime[index]["error"] = wait_reason
        return
    switch_mode = str(slot_config.get("switch_mode") or "auto")
    if switch_mode == "fixed":
        fixed_node_id = str(slot_config.get("last_node_id") or "")
        if slot_process_running(index) and current and current.get("id") == fixed_node_id:
            proxy_slots_runtime[index]["using_fallback"] = False
            return
        if slot_process_running(index):
            stop_proxy_slot(index, "切换到固定节点模式")
        if not fixed_node_id:
            proxy_slots_runtime[index]["error"] = "固定选中模式尚未选择节点"
            return
        fixed_node = next((node for node in nodes if node.get("id") == fixed_node_id), None)
        if fixed_node is None:
            proxy_slots_runtime[index]["error"] = "固定节点不在缓存池中，请重新选择"
            return
        if fixed_node.get("probe_status") != NODE_STATUS_AVAILABLE:
            proxy_slots_runtime[index]["error"] = "固定节点当前不可用，已停止自动切换"
            return
        if fixed_node_id in _unavailable_for_retry():
            return
        if fixed_node_id in used_node_ids(index):
            proxy_slots_runtime[index]["error"] = "固定节点已被其他代理占用"
            return
        try:
            connect_proxy_slot(
                index,
                fixed_node_id,
                **({"allow_during_maintenance": True} if allow_during_maintenance else {}),
            )
        except Exception as exc:
            proxy_slots_runtime[index]["error"] = f"固定节点连接失败，未切换其他节点：{exc}"
            print(f"[代理 {index + 1}] 固定节点 {fixed_node_id} 连接失败: {exc}", flush=True)
        return

    preferred_country = str(slot_config.get("preferred_country") or "").strip()
    ip_type = str(slot_config.get("routing_ip_type") or "all")
    current_matches = bool(
        current
        and (not preferred_country or country_matches(current.get("country"), preferred_country))
        and node_matches_ip_type(current, ip_type)
    )
    if slot_process_running(index) and current_matches:
        # 当前节点完全符合用户选项：恢复/保持最高连接质量，清除降级状态
        proxy_slots_runtime[index]["using_fallback"] = False
        proxy_slots_runtime[index]["degradation"] = {}
        proxy_slots_runtime[index]["waiting_node_refresh"] = False
        return

    switch_country = str(proxy_slots_runtime[index].get("switch_country") or "").strip()
    current_country = str(current.get("country") or "").strip() if current else ""
    if preferred_country:
        # 用户明确配置了地区：降级链严格保留该地区要求，在地区内逐级降级
        target_country = preferred_country
    elif ip_type != "all":
        # 仅配置了 IP 类型、未配置地区：不做地区限定，全局按
        # “IP 类型 → 延时最低 → 节点复用 → 等待刷新”降级
        target_country = ""
    else:
        # 未配置任何选项：沿用失效节点/当前节点地区作为连续性目标
        target_country = switch_country or current_country
    runtime = proxy_slots_runtime[index]
    scope_label = normalized_country_name(target_country) if target_country else "全部地区"

    # 最终状态冷却期：所有降级均失败后等待节点池刷新，冷却期内不重复计算降级链
    if runtime.get("waiting_node_refresh") and (
        time.time() - float(runtime.get("degraded_retry_at") or 0) < DEGRADED_RETRY_SECONDS
    ):
        return

    candidates, plan = slot_connection_plan(index, target_country, nodes, ui_config, ip_type)
    if not candidates:
        with lock:
            if any(
                node.get("id") in exit_check_backoff and
                (not target_country or country_matches(node.get("country"), target_country))
                for node in nodes
            ):
                runtime["error"] = "出口检测暂时失败，稍后重试"
                return
        # 最终状态：判定为系统异常，等待触发节点重新获取机制后再尝试连接
        runtime["waiting_node_refresh"] = True
        runtime["degraded_retry_at"] = time.time()
        runtime["degradation"] = plan or {}
        runtime["using_fallback"] = True
        runtime["error"] = (
            f"{scope_label} 当前没有任何可用节点，已进入等待节点刷新状态；"
            "节点池刷新后将自动重试连接"
        )
        log_to_json(
            "WARNING", f"Proxy{index + 1}",
            f"自动切换进入等待节点刷新状态: {scope_label} 在全部降级后无可用节点",
        )
        return

    runtime["waiting_node_refresh"] = False
    if slot_process_running(index) and current and candidates and candidates[0].get("id") == current.get("id"):
        # 当前节点仍是降级后的最优选择，保持连接并记录降级状态
        runtime["using_fallback"] = bool(plan)
        runtime["degradation"] = plan or {}
        return

    if plan:
        log_to_json(
            "INFO", f"Proxy{index + 1}",
            f"自动切换降级生效（等级 {plan.get('tier')}）: {plan.get('adjustment')}",
        )
    last_error = "没有可用节点"
    for candidate in candidates[:3]:
        try:
            connect_kwargs: dict[str, Any] = {}
            if allow_during_maintenance:
                connect_kwargs["allow_during_maintenance"] = True
            if plan and plan.get("tier") == 3:
                connect_kwargs["allow_shared"] = True
            if plan:
                connect_kwargs["degradation"] = plan
            connect_proxy_slot(index, str(candidate.get("id") or ""), **connect_kwargs)
            return
        except CandidateChanged as exc:
            last_error = str(exc)
            # Recompute against the next snapshot instead of trying a stale
            # region/priority order or racing another slot's reservation.
            break
        except Exception as exc:
            last_error = str(exc)
            print(f"[代理 {index + 1}] 节点 {candidate.get('id')} 连接失败: {exc}", flush=True)
    proxy_slots_runtime[index]["error"] = last_error


def proxy_slot_payload(index: int, nodes: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    runtime = proxy_slots_runtime[index]
    slot_config = config["proxy_slots"][index]
    node = node_for_runtime(index, nodes)
    running = slot_process_running(index)
    if not slot_config.get("enabled", True):
        status = "disabled"
    elif runtime.get("connecting"):
        status = "connecting"
    elif running and runtime.get("proxy_ok", True):
        status = "connected"
    elif running:
        status = "degraded"
    else:
        status = "disconnected"
    country = normalized_country_name(node.get("country")) if node else "未连接"
    return {
        "id": index + 1,
        "port": PROXY_PORTS[index],
        "interface": PROXY_INTERFACES[index],
        "status": status,
        "active_node_id": runtime.get("active_node_id", ""),
        "node_ip": (node.get("ip") or node.get("remote_host") or "") if node else "",
        "node_port": node.get("remote_port", "") if node else "",
        "node_protocol": str(node.get("proto") or "").upper() if node else "",
        "ip": runtime.get("proxy_ip", "-"),
        "country": country,
        "country_code": node.get("country_short", "") if node else "",
        "location": node.get("location", "") if node else "",
        "latency_ms": runtime.get("proxy_latency_ms") or 0,
        "node_latency_ms": (
            parse_int(node.get("latency_ms"))
            if node and node.get("latency_source") == LATENCY_SOURCE else 0
        ),
        "owner": (node.get("owner") or node.get("as_name") or "") if node else "",
        "ip_type": node.get("ip_type", "") if node else "",
        "protocols": ["HTTP", "SOCKS5"],
        "preferred_country": slot_config.get("preferred_country", ""),
        "routing_ip_type": slot_config.get("routing_ip_type", "all"),
        "switch_mode": slot_config.get("switch_mode", "auto"),
        "enabled": slot_config.get("enabled", True),
        "using_fallback": bool(runtime.get("using_fallback")),
        "degradation": runtime.get("degradation") or {},
        "waiting_node_refresh": bool(runtime.get("waiting_node_refresh")),
        "connected_seconds": int(time.time() - runtime["connected_at"]) if running and runtime.get("connected_at") else 0,
        "traffic": traffic_slot_payload(index),
        "error": runtime.get("error", ""),
    }


def country_choice_payloads(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    known_aliases: dict[str, set[str]] = {}
    for alias, translated in vpn_utils.COUNTRY_TRANSLATIONS.items():
        label = normalized_country_name(translated)
        if alias != label:
            known_aliases.setdefault(label, set()).add(alias)
    countries: dict[str, dict[str, Any]] = {}
    for node in nodes:
        country = str(node.get("country") or "").strip()
        if country:
            label = normalized_country_name(country)
            choice = countries.setdefault(
                label,
                {"value": label, "label": label, "count": 0, "aliases": set(known_aliases.get(label, set()))},
            )
            choice["count"] += 1
            if country != label:
                choice["aliases"].add(country)
    country_choices = []
    for choice in sorted(countries.values(), key=lambda item: item["label"]):
        if not choice["aliases"]:
            choice.pop("aliases")
        else:
            choice["aliases"] = sorted(choice["aliases"])
        country_choices.append(choice)
    return country_choices


def multi_dashboard_state() -> dict[str, Any]:
    nodes = read_nodes()
    config = load_ui_config()
    state = read_json(STATE_FILE, {})
    country_choices = country_choice_payloads(nodes)
    node_test_workers = configured_node_test_workers(config)
    max_scan_rows = configured_max_scan_rows(config)
    node_retest_seconds = configured_node_retest_seconds(config)
    return {
        "slots": [proxy_slot_payload(index, nodes, config) for index in range(len(PROXY_PORTS))],
        "countries": country_choices,
        "node_count": len(nodes),
        **node_pool_payload(config, len(country_choices)),
        "node_cache_count": len(nodes),
        "fetch_interval_seconds": node_pool_retest_interval_seconds(len(nodes), node_retest_seconds),
        "last_fetch_at": state.get("last_fetch_at", 0),
        "last_fetch_candidate_count": state.get("last_fetch_candidate_count", 0),
        "available_node_count": sum(map(verified_available, nodes)),
        "maintenance_running": (
            maintenance_lock.locked()
            or node_refresh_pending.is_set()
            or node_test_start_pending.is_set()
            or node_test_batch_active
        ),
        "node_test_running": node_test_is_active(),
        "maintenance_error": maintenance_error,
        "node_test_workers": node_test_workers,
        "max_scan_rows": max_scan_rows,
        "node_auto_retest_seconds_per_node": node_retest_seconds,
        "node_refresh_pending": node_refresh_pending.is_set(),
        "username": config.get("username", ""),
        "secret_path": config.get("secret_path", ""),
        "proxy_username": config.get("proxy_username", ""),
        "proxy_password_set": bool(config.get("proxy_password")),
        "proxy_auth_enabled": bool(config.get("proxy_username") or config.get("proxy_password")),
        "uptime_seconds": int(time.time() - server_start_time),
        "last_check_message": state.get("last_check_message", ""),
    }


def public_nodes_revision(index: int) -> tuple[Any, ...]:
    active = tuple(
        runtime.get("active_node_id") if slot_process_running(i) else None
        for i, runtime in enumerate(proxy_slots_runtime)
    )
    return index, nodes_revision(), batch_probe_revision(), active


def public_nodes_for_slot(index: int) -> list[dict[str, Any]]:
    active_by_node = {
        str(runtime.get("active_node_id")): slot_index + 1
        for slot_index, runtime in enumerate(proxy_slots_runtime)
        if runtime.get("active_node_id") and slot_process_running(slot_index)
    }
    live_statuses = batch_probe_statuses()
    result = []
    for node in read_nodes():
        public = {key: value for key, value in node.items() if key not in ("config_text", "config_file")}
        node_id = str(node.get("id") or "")
        if node_id in live_statuses:
            public["probe_status"] = live_statuses[node_id]
        public["active_proxy"] = active_by_node.get(str(node.get("id")), 0)
        public["country_label"] = normalized_country_name(node.get("country"))
        result.append(public)
    return result


NODE_RUNTIME_FIELDS = (
    "latency_ms", "latency_source", "probe_status", "probe_message", "probed_at", "owner",
    "asn", "as_name", "location", "ip_type", "quality",
)


def _node_timestamp(node: dict[str, Any], *keys: str, default: float) -> float:
    for key in keys:
        try:
            value = float(node.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return default


def stage_fetched_node_candidates(
    existing_nodes: list[dict[str, Any]],
    fetched_nodes: list[dict[str, Any]],
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Build an untrimmed old/new union so every candidate can be tested first."""
    now = now or time.time()
    staged: dict[str, dict[str, Any]] = {}
    for source in existing_nodes:
        node_id = str(source.get("id") or "")
        if not node_id:
            continue
        node = dict(source)
        node["_pool_origin"] = "existing"
        staged[node_id] = node
    for source in fetched_nodes:
        node_id = str(source.get("id") or "")
        if not node_id:
            continue
        previous = staged.get(node_id)
        node = dict(source)
        if previous:
            for key in NODE_RUNTIME_FIELDS:
                if key in previous:
                    node[key] = previous[key]
            node["first_fetched_at"] = _node_timestamp(
                previous, "first_fetched_at", "fetched_at", default=now
            )
            node["_pool_origin"] = "existing"
        else:
            node["_pool_origin"] = "new"
        staged[node_id] = node
    return sort_all_nodes(list(staged.values()))


def _select_global_nodes(
    nodes: list[dict[str, Any]], limit: int, protected_ids: set[str],
) -> list[dict[str, Any]]:
    # Offline fixed/active nodes stay reconnectable without using a verified slot.
    protected = {str(n["id"]) for n in nodes if n.get("active")} | protected_ids
    available = [n for n in nodes if verified_available(n)]
    available.sort(key=lambda n: (
        parse_int(n.get("latency_ms")), -parse_int(n.get("score")), str(n["id"]),
    ))
    remaining = limit - sum(str(n["id"]) in protected for n in available)
    kept = []
    for node in available:
        if str(node["id"]) not in protected:
            if remaining <= 0:
                continue
            remaining -= 1
        kept.append(node)
    kept.extend(n for n in nodes if str(n["id"]) in protected and not verified_available(n))
    return kept


def _select_regional_nodes(
    merged: list[dict[str, Any]], region_limit: int, active_node_ids: set[str],
    existing_ids: set[str], new_ids: set[str], now: float,
) -> tuple[list[dict[str, Any]], int]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for node in merged:
        region = normalized_country_name(node.get("country")) or str(node.get("country_short") or "未知地区")
        groups.setdefault(region, []).append(node)

    kept: list[dict[str, Any]] = []
    for region_nodes in groups.values():
        protected = [
            node for node in region_nodes
            if str(node.get("id") or "") in active_node_ids or node.get("active")
        ]
        protected_ids = {str(node.get("id") or "") for node in protected}
        selectable = [node for node in region_nodes if str(node.get("id") or "") not in protected_ids]
        available = [node for node in selectable if node.get("probe_status") == NODE_STATUS_AVAILABLE]
        available_sort_key = lambda node: (
            # A tested new node consumes replacement quota first; among the
            # remaining old nodes, the slowest one is therefore displaced.
            0 if str(node.get("id") or "") in new_ids else 1,
            parse_int(node.get("latency_ms")) or 999999,
            -parse_int(node.get("score")),
        )
        available.sort(key=available_sort_key)
        slots_left = max(0, region_limit - len(protected))
        residential_target = (region_limit + 1) // 2
        protected_residential = sum(
            1 for node in protected if node.get("ip_type") in ("residential", "mobile")
        )
        residential_slots = min(
            slots_left,
            max(0, residential_target - protected_residential),
        )
        # 先为住宅/移动类型保留至多一半名额（奇数向上取整），用可用住宅/移动节点填
        residential_available = [
            node for node in available if node.get("ip_type") in ("residential", "mobile")
        ]
        selected = residential_available[:residential_slots]
        selected_ids = {str(node.get("id") or "") for node in selected}
        # 可用住宅/移动节点不足时，用本地区其他类型（机房）的可用节点补足，
        # 保证地区池尽量满额（默认 10）且池内节点优先可用
        remaining_available = [
            node for node in available if str(node.get("id") or "") not in selected_ids
        ]
        selected.extend(remaining_available[:max(0, slots_left - len(selected))])
        slots_left -= len(selected)
        if slots_left:
            has_available = any(node.get("probe_status") == NODE_STATUS_AVAILABLE for node in region_nodes)
            selected_ids.update(str(node.get("id") or "") for node in selected)
            fallback = [node for node in selectable if str(node.get("id") or "") not in selected_ids]
            fallback.sort(key=lambda node: (
                # When an entire region failed, rotate in the newly fetched snapshot.
                (0 if str(node.get("id") or "") in new_ids else 1)
                if not has_available else
                (0 if str(node.get("id") or "") in existing_ids else 1),
                0 if node.get("probe_status") in PENDING_NODE_PROBE_STATUSES else 1,
                -_node_timestamp(node, "last_fetched_at", "fetched_at", default=now),
                -parse_int(node.get("score")),
            ))
            current_residential = protected_residential + sum(
                1 for node in selected if node.get("ip_type") in ("residential", "mobile")
            )
            fallback_residential_slots = min(
                slots_left,
                max(0, residential_target - current_residential),
            )
            residential_fallback = [
                node for node in fallback if node.get("ip_type") in ("residential", "mobile")
            ]
            chosen_residential_fallback = residential_fallback[:fallback_residential_slots]
            selected.extend(chosen_residential_fallback)
            selected_ids.update(str(node.get("id") or "") for node in selected)
            fallback = [
                node for node in fallback if str(node.get("id") or "") not in selected_ids
            ]
            slots_left -= len(chosen_residential_fallback)
            selected.extend(fallback[:slots_left])
        kept.extend(protected + selected)
    return sort_all_nodes(kept), len(groups)


def merge_node_cache(
    existing_nodes: list[dict[str, Any]],
    fetched_nodes: list[dict[str, Any]],
    capacity: int,
    active_node_ids: set[str] | None = None,
    now: float | None = None,
    *,
    mode: str = DEFAULT_NODE_POOL_MODE,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Apply one retention policy to an already tested API/cache union."""
    now = now or time.time()
    if mode not in NODE_POOL_MODES:
        raise ValueError("无效的节点池保留模式")
    active_node_ids = {str(node_id) for node_id in (active_node_ids or set()) if node_id}
    merged_by_id: dict[str, dict[str, Any]] = {}
    existing_ids: set[str] = set()

    for source in existing_nodes:
        node_id = str(source.get("id") or "")
        if not node_id:
            continue
        existing_ids.add(node_id)
        node = dict(source)
        last_fetched_at = _node_timestamp(node, "last_fetched_at", "fetched_at", default=now)
        first_fetched_at = _node_timestamp(node, "first_fetched_at", "fetched_at", default=last_fetched_at)
        node["first_fetched_at"] = first_fetched_at
        node["last_fetched_at"] = last_fetched_at
        node["fetched_at"] = last_fetched_at
        merged_by_id[node_id] = node

    for source in fetched_nodes:
        node_id = str(source.get("id") or "")
        if not node_id:
            continue
        node = dict(source)
        previous = merged_by_id.get(node_id)
        last_fetched_at = _node_timestamp(node, "last_fetched_at", "fetched_at", default=now)
        if previous:
            for key in NODE_RUNTIME_FIELDS:
                if key in previous:
                    node[key] = previous[key]
            first_fetched_at = _node_timestamp(
                previous, "first_fetched_at", "fetched_at", default=last_fetched_at
            )
        else:
            first_fetched_at = _node_timestamp(
                node, "first_fetched_at", "fetched_at", default=last_fetched_at
            )
        node["first_fetched_at"] = first_fetched_at
        node["last_fetched_at"] = last_fetched_at
        node["fetched_at"] = last_fetched_at
        merged_by_id[node_id] = node

    merged = list(merged_by_id.values())
    fetched_ids = {str(node.get("id") or "") for node in fetched_nodes if node.get("id")}
    existing_ids.update(
        str(node.get("id") or "") for node in merged if node.get("_pool_origin") == "existing"
    )
    tagged_new_ids = {
        str(node.get("id") or "") for node in merged if node.get("_pool_origin") == "new"
    }
    new_ids = tagged_new_ids or (fetched_ids - existing_ids)
    if mode == "global":
        limit = max(MIN_GLOBAL_NODE_LIMIT, min(MAX_GLOBAL_NODE_LIMIT, int(capacity)))
        kept = _select_global_nodes(merged, limit, active_node_ids)
        region_count = len({normalized_country_name(n.get("country")) for n in kept if n.get("country")})
    else:
        limit = max(MIN_REGION_NODE_LIMIT, min(MAX_REGION_NODE_LIMIT, int(capacity)))
        kept, region_count = _select_regional_nodes(
            merged, limit, active_node_ids, existing_ids, new_ids, now,
        )

    kept_ids = {str(node.get("id") or "") for node in kept}
    evicted = [node for node in merged if str(node.get("id") or "") not in kept_ids]
    for node in kept:
        node.pop("_pool_origin", None)
    stats = {
        "capacity": limit if mode == "global" else limit * region_count,
        "region_limit": limit if mode == "region" else 0,
        "region_count": region_count,
        "available_count": sum(map(verified_available, kept)),
        "fetched_count": len(fetched_nodes),
        "new_count": len(new_ids),
        "updated_count": len(fetched_ids & existing_ids),
        "evicted_count": len(evicted),
        "evicted_unavailable": sum(1 for node in evicted if node.get("probe_status") == NODE_STATUS_UNAVAILABLE),
        "evicted_slow": sum(
            1 for node in evicted
            if node.get("probe_status") == NODE_STATUS_AVAILABLE and parse_int(node.get("latency_ms")) > 0
        ),
        "replaced_old": sum(1 for node in evicted if str(node.get("id") or "") in existing_ids),
        "pool_size": len(kept),
    }
    return kept, stats


def _store_node_pool(
    existing: list[dict[str, Any]], fetched: list[dict[str, Any]], config: dict[str, Any],
    capacity: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Select and publish under lock so a reserved or active slot cannot be evicted."""
    mode, limit = configured_node_pool(config)
    protected_ids = used_node_ids() | configured_fixed_node_ids(config)
    if mode == "global":
        # An interrupted batch must be allowed to finish before its rows compete.
        protected_ids.update(
            str(n["id"]) for group in (existing, fetched) for n in group
            if n.get("id") and node_probe_is_pending(n)
        )
    selected, stats = merge_node_cache(
        existing, fetched, limit if capacity is None else capacity, protected_ids, mode=mode,
    )
    if fetched or selected != existing:
        write_json(NODES_FILE, selected)
    return selected, stats


def _pool_state(config: dict[str, Any], stats: dict[str, int]) -> dict[str, Any]:
    return {
        **node_pool_payload(config, stats["region_count"]),
        "node_cache_size": stats["capacity"],
        "node_cache_count": stats["pool_size"],
    }


def merge_fetched_nodes(fetched: list[dict[str, Any]], capacity: int | None = None) -> list[dict[str, Any]]:
    with lock:
        config = load_ui_config()
        merged, stats = _store_node_pool(read_nodes(), fetched, config, capacity)
    set_state(
        **_pool_state(config, stats),
        last_fetch_candidate_count=stats["fetched_count"],
        last_cache_new_count=stats["new_count"],
        last_cache_evicted_count=stats["evicted_count"],
        last_cache_evicted_unavailable=stats["evicted_unavailable"],
        last_cache_evicted_slow=stats["evicted_slow"],
    )
    return merged


def resize_node_cache(capacity: int | None = None) -> dict[str, int]:
    with lock:
        config = load_ui_config()
        _, stats = _store_node_pool(read_nodes(), [], config, capacity)
    set_state(**_pool_state(config, stats))
    return stats


def resize_node_cache_when_idle() -> None:
    try:
        with maintenance_lock:
            wait_for_proxy_connections()
            # A long-running refresh may have outlived several settings changes.
            resize_node_cache()
    except Exception as exc:
        _report_maintenance_error(exc)


def node_pool_retest_interval_seconds(
    node_count: int | None = None,
    seconds_per_node: int = DEFAULT_NODE_AUTO_RETEST_SECONDS_PER_NODE,
) -> int:
    if node_count is None:
        try:
            node_count = cached_node_count()
        except Exception:
            node_count = 0
    return max(1, int(node_count or 0)) * max(1, int(seconds_per_node))


def google204_failure_is_timeout(message: Any) -> bool:
    text = str(message or "").lower()
    return any(
        marker in text
        for marker in (
            "timeout",
            "timed out",
            "operation timed out",
            "connection timed out",
            "超时",
        )
    )


def measure_active_proxy_google204(index: int) -> tuple[bool, int, str, int]:
    ok, latency, message = measure_proxy_http_latency(index)
    if ok:
        return True, latency, message, 0
    if not google204_failure_is_timeout(message):
        return False, 0, message, 0

    retry_ok, retry_latency, retry_message = measure_proxy_http_latency(index)
    if retry_ok:
        return True, retry_latency, retry_message, 0
    combined_message = f"{message}；二次确认: {retry_message}"
    if google204_failure_is_timeout(retry_message):
        return False, 0, combined_message, 2
    return False, 0, combined_message, 0


def mark_active_node_unavailable(index: int, message: str, node_id: str = "") -> None:
    node_id = node_id or str(proxy_slots_runtime[index].get("active_node_id") or "")
    if not node_id:
        return
    _record_node_failure(node_id, message)


def update_active_node_latency(index: int, latency: int, message: str, node_id: str = "") -> None:
    node_id = node_id or str(proxy_slots_runtime[index].get("active_node_id") or "")
    if not node_id:
        return

    def repair_missing_latency(node: dict[str, Any]) -> bool:
        # Pool latencies must remain from the same batch test so candidates stay
        # comparable. The active slot's live latency only lives in runtime state.
        if verified_available(node):
            return False
        node.update(
            latency_ms=latency,
            latency_source=LATENCY_SOURCE,
            probe_status=NODE_STATUS_AVAILABLE,
            probe_message=message,
            probed_at=time.time(),
        )
        return True

    mutate_cached_node(node_id, repair_missing_latency)


def node_probe_is_pending(node: dict[str, Any]) -> bool:
    return node.get("probe_status") in PENDING_NODE_PROBE_STATUSES


def pending_probe_count_from_nodes(nodes: list[dict[str, Any]]) -> int:
    return sum(1 for node in nodes if node_probe_is_pending(node))


def pending_probe_count() -> int:
    return pending_probe_count_from_nodes(read_nodes())


def _node_probed_age_seconds(node: dict[str, Any], now: float) -> float:
    try:
        probed_at = float(node.get("probed_at") or 0)
    except (TypeError, ValueError):
        probed_at = 0.0
    return now - probed_at


def probe_candidate_node_ids(
    nodes: list[dict[str, Any]],
    preferred: list[str],
    *,
    full_pool: bool = False,
    include_unavailable_backoff: bool = False,
) -> list[str]:
    now = time.time()
    candidates: list[dict[str, Any]] = []
    for node in nodes:
        if not node.get("id"):
            continue
        status = node.get("probe_status")
        if full_pool or status in PENDING_NODE_PROBE_STATUSES:
            candidates.append(node)
        elif (
            include_unavailable_backoff
            and status == NODE_STATUS_UNAVAILABLE
            and _node_probed_age_seconds(node, now) >= INVALID_BACKOFF_SECONDS
        ):
            candidates.append(node)

    candidates.sort(
        key=lambda node: (
            0 if any(country and country_matches(node.get("country"), country) for country in preferred) else 1,
            -parse_int(node.get("score")),
            parse_int(node.get("ping")) or 999999,
        )
    )
    return [str(node.get("id")) for node in candidates if node.get("id")]


def _tested_nodes_for_commit() -> list[dict[str, Any]]:
    """Close admission from the old pool under lock. Reservations cover in-flight handshakes."""
    global maintenance_pool
    maintenance_pool = None
    tested = read_nodes()
    _apply_maintenance_failures(tested)
    return tested


def continue_pending_node_tests(wait: bool = False) -> str:
    global initial_node_pool_test_done
    if not maintenance_lock.acquire(blocking=wait):
        return "节点维护任务正在运行"
    completed = False
    try:
        nodes = _begin_pool_maintenance()
        if node_refresh_pending.is_set():
            return "节点更新任务正在等待执行，暂不续测排队节点"

        config = load_ui_config()
        worker_count = configured_node_test_workers(config)
        preferred = [str(slot.get("preferred_country") or "") for slot in config["proxy_slots"]]
        node_ids = probe_candidate_node_ids(nodes, preferred)
        if not node_ids:
            message = "没有需要续测的排队节点"
            set_state(last_check_message=message)
            if pending_probe_count_from_nodes(nodes) == 0:
                initial_node_pool_test_done = True
            return message

        set_state(last_check_message=f"发现 {len(node_ids)} 个排队节点，继续使用 {worker_count} 线程检测...")
        test_multiple_nodes(node_ids, worker_count)
        with lock:
            current_nodes = _tested_nodes_for_commit()
            remaining = pending_probe_count_from_nodes(current_nodes)
            config = load_ui_config()
            if not remaining and config.get("node_pool_mode") == "global":
                current_nodes, stats = _store_node_pool(current_nodes, [], config)
                set_state(**_pool_state(config, stats))
        completed = True
        if remaining:
            message = (
                f"排队节点续测阶段完成：本轮检测 {len(node_ids)} 个，"
                f"仍有 {remaining} 个节点等待下一轮续测"
            )
        else:
            initial_node_pool_test_done = True
            message = f"排队节点续测完成，本轮检测 {len(node_ids)} 个，当前缓存 {len(current_nodes)} 个节点"
        set_state(last_check_message=message)
        return message
    except NodeTestCancelled:
        message = "排队节点续测已取消，等待更新节点"
        set_state(last_check_message=message)
        return message
    finally:
        _release_maintenance(completed)


def _release_maintenance(completed: bool) -> None:
    try:
        _end_pool_maintenance(completed)
    finally:
        maintenance_lock.release()


def multi_maintain_nodes(force: bool = False, wait: bool = False) -> str:
    global last_collector_heartbeat, initial_node_pool_test_done
    if not maintenance_lock.acquire(blocking=wait):
        return "节点维护任务正在运行"
    completed = False
    try:
        existing_snapshot = _begin_pool_maintenance()
        last_collector_heartbeat = time.time()
        config = load_ui_config()
        worker_count = configured_node_test_workers(config)
        max_scan_rows = configured_max_scan_rows(config)
        set_state(last_check_message="正在获取 VPNGate 节点列表，新旧节点全部测试后将按当前设置更新节点池...")
        fetched: list[dict[str, Any]] = []
        fetch_error: Exception | None = None
        try:
            fetched = fetch_candidates(max_scan_rows)
        except Exception as exc:
            fetch_error = exc
            if not existing_snapshot:
                raise
            log_to_json("WARNING", "NodePool", f"节点拉取失败，保留本地节点池并继续启动检测: {exc}")
            set_state(last_check_message=f"节点拉取失败，保留 {len(existing_snapshot)} 个本地节点并进行连接测试...")
        staged_refresh = bool(fetched)
        if staged_refresh:
            nodes = stage_fetched_node_candidates(existing_snapshot, fetched)
            with lock:
                write_json(NODES_FILE, nodes)
            set_state(
                last_fetch_candidate_count=len(fetched),
                last_check_message=(
                    f"已暂存 {len(existing_snapshot)} 个本地节点和 {len(fetched)} 个拉取结果，"
                    f"正在对 {len(nodes)} 个去重节点进行 Google 204 测试..."
                ),
            )
        else:
            nodes = existing_snapshot
        preferred = [str(slot.get("preferred_country") or "") for slot in config["proxy_slots"]]
        full_pool_test = staged_refresh or force or not initial_node_pool_test_done
        node_ids = probe_candidate_node_ids(
            nodes,
            preferred,
            full_pool=full_pool_test,
            include_unavailable_backoff=not full_pool_test,
        )
        if node_ids:
            test_multiple_nodes(node_ids, worker_count)
        if staged_refresh:
            with lock:
                config = load_ui_config()
                current_nodes, stats = _store_node_pool([], _tested_nodes_for_commit(), config)
                staged_refresh = False
            set_state(
                **_pool_state(config, stats),
                last_cache_new_count=stats["new_count"],
                last_cache_evicted_count=stats["evicted_count"],
                last_cache_evicted_unavailable=stats["evicted_unavailable"],
                last_cache_evicted_slow=stats["evicted_slow"],
                last_cache_replaced_old=stats["replaced_old"],
            )
            policy = (
                f"{stats['region_count']} 个地区，每地区最多 {stats['region_limit']} 个"
                if config.get("node_pool_mode") != "global" else f"全局最多保留 {stats['capacity']} 个可用节点"
            )
            log_to_json(
                "INFO", "NodePool",
                f"节点池更新完成，{policy}，检测 {len(node_ids)} 个，保留 {stats['pool_size']} 个，"
                f"其中可用 {stats['available_count']} 个，替换旧节点 {stats['replaced_old']} 个",
            )
        else:
            current_nodes = read_nodes()
        if full_pool_test:
            initial_node_pool_test_done = True
        remaining = pending_probe_count_from_nodes(current_nodes)
        if remaining:
            message = (
                f"节点维护阶段完成：共 {len(current_nodes)} 个节点，"
                f"本轮并发检测 {len(node_ids)} 个，剩余 {remaining} 个将在后续维护中继续检测"
            )
        else:
            suffix = f"；API 拉取失败但本地池已保留 ({fetch_error})" if fetch_error else ""
            message = (
                f"节点维护完成，{worker_count} 个工作线程检测了 {len(node_ids)} 个节点，"
                f"保留 {len(current_nodes)} 个，其中可用 {sum(map(verified_available, current_nodes))} 个{suffix}"
            )
        set_state(last_check_message=message)
        completed = True
        return message
    except NodeTestCancelled:
        if 'staged_refresh' in locals() and staged_refresh:
            with lock:
                write_json(NODES_FILE, existing_snapshot)
        message = "节点测试已取消，正在切换到更新节点流程"
        set_state(last_check_message=message)
        return message
    except Exception:
        if 'staged_refresh' in locals() and staged_refresh:
            with lock:
                write_json(NODES_FILE, existing_snapshot)
        raise
    finally:
        _release_maintenance(completed)


def test_cached_node_pool() -> str:
    if not maintenance_lock.acquire(blocking=False):
        return "节点维护任务正在运行"
    completed = False
    try:
        nodes = _begin_pool_maintenance()
        if node_refresh_pending.is_set():
            return "连接测试已让路给更新节点"
        config = load_ui_config()
        worker_count = configured_node_test_workers(config)
        node_ids = [
            str(node.get("id")) for node in nodes
            if node.get("id")
        ]
        set_state(last_check_message=f"正在测试缓存池连接：共 {len(node_ids)} 个节点，{worker_count} 线程并发执行")
        if node_ids:
            test_multiple_nodes(node_ids, worker_count)
        completed = True
        current_nodes = read_nodes()
        available = sum(1 for node in current_nodes if node.get("probe_status") == NODE_STATUS_AVAILABLE)
        unavailable = sum(1 for node in current_nodes if node.get("probe_status") == NODE_STATUS_UNAVAILABLE)
        message = (
            f"缓存池连接测试完成：并发检测 {len(node_ids)} 个节点，"
            f"可用 {available} 个，不可用 {unavailable} 个"
        )
        set_state(last_check_message=message)
        return message
    except NodeTestCancelled:
        message = "缓存池连接测试已取消，等待更新节点"
        set_state(last_check_message=message)
        return message
    finally:
        _release_maintenance(completed)


def _scheduled_node_refresh() -> None:
    try:
        multi_maintain_nodes(True, wait=True)
    except Exception as exc:
        _report_maintenance_error(exc)
    finally:
        node_refresh_pending.clear()


def _scheduled_cached_node_test() -> None:
    try:
        test_cached_node_pool()
    except Exception as exc:
        _report_maintenance_error(exc)
    finally:
        node_test_start_pending.clear()


def schedule_cached_node_test() -> bool:
    with node_test_state_lock:
        if (
            node_test_batch_active
            or node_test_start_pending.is_set()
            or node_refresh_pending.is_set()
            or maintenance_lock.locked()
        ):
            return False
        node_test_start_pending.set()
    threading.Thread(target=_scheduled_cached_node_test, name="cached-node-test", daemon=True).start()
    return True


def schedule_node_refresh() -> bool:
    with node_test_state_lock:
        if node_refresh_pending.is_set():
            return False
        node_refresh_pending.set()
    threading.Thread(target=_scheduled_node_refresh, name="node-refresh", daemon=True).start()
    return True


def run_active_proxy_google204_check(index: int, nodes: list[dict[str, Any]], now: float | None = None) -> None:
    runtime = proxy_slots_runtime[index]
    if not slot_process_running(index):
        return
    process = runtime.get("process")
    generation = int(runtime.get("connection_generation") or 0)
    node_id = str(runtime.get("active_node_id") or "")
    now = time.time() if now is None else now
    last_check = float(runtime.get("last_google204_check") or 0)
    if last_check and now - last_check < ACTIVE_PROXY_GOOGLE204_INTERVAL_SECONDS:
        return

    ok, latency, message, timeout_attempts = measure_active_proxy_google204(index)
    if not proxy_slot_locks[index].acquire(blocking=False):
        return
    try:
        if (
            runtime.get("process") is not process
            or int(runtime.get("connection_generation") or 0) != generation
            or str(runtime.get("active_node_id") or "") != node_id
            or runtime.get("connecting")
        ):
            return

        checked_at = time.time()
        runtime["last_health_check"] = checked_at
        runtime["last_google204_check"] = checked_at

        if ok:
            runtime.update(
                proxy_ok=True,
                proxy_latency_ms=latency,
                error="",
                health_failures=0,
                google204_timeout_failures=0,
            )
            # A batch owns its test results. A live sample cannot turn a
            # queued/tested staging row into an available connection.
            with lock:
                if not maintenance_lock.locked() and not node_test_batch_active:
                    update_active_node_latency(index, latency, message, node_id)
            return

        runtime["proxy_ok"] = False
        runtime["error"] = str(message or "Google 204 检测失败")
        runtime["health_failures"] = int(runtime.get("health_failures") or 0) + 1

        if not timeout_attempts:
            runtime["google204_timeout_failures"] = 0
            return

        timeout_failures = int(runtime.get("google204_timeout_failures") or 0) + timeout_attempts
        runtime["google204_timeout_failures"] = timeout_failures
        runtime["error"] = f"Google 204 连续超时 {timeout_failures} 次: {message}"

        config = load_ui_config()["proxy_slots"][index]
        if timeout_failures >= ACTIVE_PROXY_GOOGLE204_TIMEOUT_LIMIT:
            if str(config.get("switch_mode") or "auto") == "auto":
                switch_message = (
                    f"Google 204 连续超时 {timeout_failures} 次，"
                    "已标记当前节点不可用并自动切换"
                )
                failed_node = next(
                    (node for node in nodes if str(node.get("id") or "") == node_id),
                    None,
                )
                switch_country = str(failed_node.get("country") or "").strip() if failed_node else ""
                mark_active_node_unavailable(index, switch_message, node_id)
                _stop_proxy_slot_locked(index, switch_message)
                runtime["switch_country"] = switch_country
            else:
                runtime["error"] = (
                    f"Google 204 连续超时 {timeout_failures} 次，"
                    "固定选中模式不自动切换"
                )
    finally:
        proxy_slot_locks[index].release()


def _report_maintenance_error(exc: Exception) -> None:
    global maintenance_error
    maintenance_error = f"节点维护失败: {exc}"
    print(f"[多代理节点维护] {exc}", flush=True)
    try:
        set_state(last_check_message=maintenance_error)
    except OSError:
        # Failure to write status must not terminate the scheduler.
        pass


def multi_collector_loop() -> None:
    first_run = True
    while True:
        try:
            has_pending_nodes = pending_probe_count() > 0
            if (
                not first_run
                and has_pending_nodes
                and not node_refresh_pending.is_set()
                and not node_test_start_pending.is_set()
                and not maintenance_lock.locked()
            ):
                continue_pending_node_tests(False)
            elif not (node_refresh_pending.is_set() or node_test_start_pending.is_set() or maintenance_lock.locked()):
                multi_maintain_nodes(force=not first_run)
                first_run = False
            config = load_ui_config()
            delay = (
                PENDING_NODE_TEST_RETRY_SECONDS
                if pending_probe_count()
                else node_pool_retest_interval_seconds(
                    seconds_per_node=configured_node_retest_seconds(config)
                )
            )
        except Exception as exc:
            _report_maintenance_error(exc)
            delay = PENDING_NODE_TEST_RETRY_SECONDS
        time.sleep(delay)


def _monitor_slot(index: int, nodes: list[dict[str, Any]], config: dict[str, Any]) -> None:
    try:
        runtime = proxy_slots_runtime[index]
        if shutdown_requested.is_set() or runtime.get("connecting"):
            return
        running = slot_process_running(index)
        if running:
            generation = runtime.get("connection_generation")
            checked = runtime.get("last_google204_check")
            run_active_proxy_google204_check(index, nodes)
            if runtime.get("connecting") or shutdown_requested.is_set():
                return
            if generation != runtime.get("connection_generation") and slot_process_running(index):
                # A manual switch has already replaced the tunnel while this
                # check was waiting. Its old configuration must not stop it.
                return
            if checked != runtime.get("last_google204_check"):
                config = load_ui_config()
        if maintenance_lock.locked() or node_refresh_pending.is_set() or node_test_start_pending.is_set() or node_test_batch_active:
            # During a batch, keep serving working tunnels. Only disconnected
            # slots can fail over, using the last committed selection.
            stable = maintenance_pool
            if stable is not None and not slot_process_running(index):
                ensure_proxy_slot(index, stable, load_ui_config(), allow_during_maintenance=True)
            return
        if running and not slot_process_running(index):
            nodes, config = read_nodes(), load_ui_config()
        ensure_proxy_slot(index, nodes, config)
    except Exception as exc:
        print(f"[代理 {index + 1} 守护] {exc}", flush=True)


def multi_proxy_monitor() -> None:
    # One in-flight job per port. A slow handshake or a second timeout check
    # must not keep the other four ports from meeting their own deadlines.
    pending = {}
    with ThreadPoolExecutor(max_workers=len(PROXY_PORTS), thread_name_prefix="proxy-slot") as workers:
        while not shutdown_requested.is_set():
            try:
                idle = [i for i in range(len(PROXY_PORTS)) if i not in pending or pending[i].done()]
                if idle:
                    stable = maintenance_pool
                    nodes = stable if stable is not None else read_nodes()
                    config = load_ui_config()
                    for index in idle:
                        pending[index] = workers.submit(_monitor_slot, index, nodes, config)
            except Exception as exc:
                print(f"[多代理守护] {exc}", flush=True)
            time.sleep(1)



def main() -> None:
    ensure_dirs()
    log_file = DATA_DIR / "vpngate.log"
    tee = Tee(str(log_file))
    sys.stdout = tee
    sys.stderr = tee
    kill_existing_openvpn_processes()

    try:
        migrated_latency_records = migrate_legacy_node_latencies()
    except (OSError, ValueError) as exc:
        _report_maintenance_error(exc)
        migrated_latency_records = 0
    if migrated_latency_records:
        print(f"[节点延时] 已清除 {migrated_latency_records} 条旧入口延时记录，等待 Google 204 隧道重测", flush=True)

    def shutdown_handler(signum: int, frame: Any) -> None:
        shutdown_requested.set()
        print(f"[系统] 收到信号 {signum}，正在关闭 5 个代理隧道...", flush=True)
        stop_all_proxy_slots()
        raise SystemExit(0)

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, shutdown_handler)
        signal.signal(signal.SIGINT, shutdown_handler)

    ui_config = load_ui_config()
    worker_count = configured_node_test_workers(ui_config)
    node_retest_seconds = configured_node_retest_seconds(ui_config)
    proxy_server.set_proxy_credentials(
        str(ui_config.get("proxy_username") or ""),
        str(ui_config.get("proxy_password") or ""),
    )
    write_json(
        STATE_FILE,
        {
            "api_url": API_URL,
            "proxy_ports": list(PROXY_PORTS),
            "fetch_interval_seconds": node_pool_retest_interval_seconds(0, node_retest_seconds),
            "check_interval_seconds": CHECK_INTERVAL_SECONDS,
            "last_fetch_status": "starting",
            "last_check_message": f"服务已启动，正在获取并使用 {worker_count} 个工作线程检测 VPN 节点...",
        },
    )

    for port, interface in zip(PROXY_PORTS, PROXY_INTERFACES):
        threading.Thread(
            target=proxy_server.start_proxy_server,
            args=(LOCAL_PROXY_HOST, port, interface),
            daemon=True,
        ).start()

    ready_ports: set[int] = set()
    for _ in range(30):
        for port in PROXY_PORTS:
            if port in ready_ports:
                continue
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    ready_ports.add(port)
            except OSError:
                pass
        if len(ready_ports) == len(PROXY_PORTS):
            break
        time.sleep(0.5)
    if len(ready_ports) != len(PROXY_PORTS):
        print(f"[警告] 仅有这些代理端口启动成功: {sorted(ready_ports)}", flush=True)

    threading.Thread(target=traffic_collector_loop, name="traffic-collector", daemon=True).start()
    threading.Thread(target=multi_collector_loop, daemon=True).start()
    threading.Thread(target=multi_proxy_monitor, daemon=True).start()

    print(f"UI: http://{UI_HOST}:{UI_PORT}/", flush=True)
    print(f"Proxy ports: {', '.join(str(port) for port in PROXY_PORTS)}", flush=True)
    DualStackHTTPServer((UI_HOST, UI_PORT), create_handler(sys.modules[__name__])).serve_forever()


if __name__ == "__main__":
    main()
