from __future__ import annotations

import copy
import json
import os
import random
import string
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import (
    DATA_DIR, DEFAULT_GLOBAL_NODE_LIMIT, DEFAULT_MAX_SCAN_ROWS, DEFAULT_NODE_AUTO_RETEST_SECONDS_PER_NODE,
    DEFAULT_NODE_POOL_MODE, DEFAULT_NODE_TEST_WORKERS, DEFAULT_REGION_NODE_LIMIT,
    MAX_GLOBAL_NODE_LIMIT, MAX_NODE_AUTO_RETEST_SECONDS_PER_NODE, MAX_NODE_TEST_WORKERS,
    MAX_REGION_NODE_LIMIT, MAX_SCAN_ROWS_LIMIT, MIN_GLOBAL_NODE_LIMIT,
    MIN_NODE_AUTO_RETEST_SECONDS_PER_NODE, MIN_NODE_TEST_WORKERS, MIN_REGION_NODE_LIMIT,
    MIN_SCAN_ROWS, NODE_POOL_MODES, NODES_FILE, PROXY_INTERFACES, PROXY_PORTS, UI_HOST, UI_PORT,
)

storage_lock = threading.RLock()
# A slow pool write must not serialize login, settings and state file reads.
_nodes_lock = threading.RLock()
_nodes_cache_signature: tuple[int, int, int, int] | None = None
_nodes_cache: list[dict[str, Any]] | None = None
_nodes_by_id: dict[str, dict[str, Any]] = {}
_nodes_flat = True
_nodes_revision = 0


def _pool_signature() -> tuple[int, int, int, int]:
    stat = NODES_FILE.stat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


def _progress_path() -> Path:
    return NODES_FILE.with_suffix(".progress.jsonl")


def _install_pool(data: Any, signature: tuple[int, int, int, int] | None) -> None:
    global _nodes_cache, _nodes_by_id, _nodes_flat, _nodes_cache_signature, _nodes_revision
    rows = [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []
    # Normal profiles are flat. Keep the same isolation for legacy nested fields.
    _nodes_flat = not any(isinstance(v, (dict, list, tuple)) for row in rows for v in row.values())
    _nodes_cache = [row.copy() for row in rows] if _nodes_flat else copy.deepcopy(rows)
    _nodes_by_id = {str(row["id"]): row for row in _nodes_cache if row.get("id")}
    _nodes_cache_signature = signature
    _nodes_revision += 1


def _apply_results(results: dict[str, Any]) -> None:
    global _nodes_revision
    for node_id, changes in results.items():
        row = _nodes_by_id.get(node_id)
        if row is None or not isinstance(changes, dict):
            continue
        # Progress is scalar metadata only, never an OpenVPN profile or identity.
        for key, value in changes.items():
            if key in _RESULT_FIELDS and isinstance(value, (str, int, float, bool, type(None))):
                row[key] = value
    _nodes_revision += 1


_RESULT_FIELDS = frozenset((
    "probe_status", "probe_message", "probed_at", "latency_ms", "latency_source",
    "owner", "asn", "as_name", "location", "ip_type", "quality",
))


def _load_pool() -> list[dict[str, Any]]:
    """Called under _nodes_lock. The returned objects never escape the lock."""
    try:
        signature = _pool_signature()
    except FileNotFoundError:
        if _nodes_cache is None or _nodes_cache_signature is not None:
            _install_pool([], None)
        return []
    if _nodes_cache is not None and signature == _nodes_cache_signature:
        return _nodes_cache
    # Never publish an empty replacement on a transient I/O error. A caller
    # doing a read/modify/write must not overwrite a pool it couldn't read.
    raw = json.loads(NODES_FILE.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("节点池文件格式错误")
    recovered = {}
    # Only replay complete checkpoints that belong to this exact base file.
    # A crash after replace but before unlink cannot resurrect stale results.
    try:
        with _progress_path().open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(record, dict) and record.get("base") == list(signature)
                        and isinstance(record.get("results"), dict)):
                    for node_id, delta in record["results"].items():
                        if isinstance(delta, dict):
                            recovered.setdefault(node_id, {}).update(delta)
    except FileNotFoundError:
        pass
    _install_pool(raw, signature)
    if recovered:
        _apply_results(recovered)
    return _nodes_cache or []


def checkpoint_node_results(results: dict[str, dict[str, Any]]) -> None:
    """Persist a batch of completed probes without copying unchanged profiles."""
    if not results:
        return
    with _nodes_lock:
        _load_pool()
        if _nodes_cache_signature is None:
            raise FileNotFoundError(NODES_FILE)
        changes = {
            node_id: {k: v for k, v in result.items() if k in _RESULT_FIELDS}
            for node_id, result in results.items() if node_id in _nodes_by_id
        }
        record = {"base": _nodes_cache_signature, "results": changes}
        payload = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with _progress_path().open("ab") as stream:
            stream.write(payload.encode("utf-8") + b"\n")
        _apply_results(changes)


def nodes_revision() -> int:
    with _nodes_lock:
        _load_pool()
        return _nodes_revision


def cached_node_count() -> int:
    with _nodes_lock:
        return len(_load_pool())


def write_json(path: Path, data: Any) -> None:
    with _nodes_lock if path == NODES_FILE else storage_lock:
        path.parent.mkdir(exist_ok=True, parents=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        if path == NODES_FILE:
            # nodes.json embeds complete OpenVPN profiles and is rewritten during
            # maintenance. Compact encoding materially reduces serialization,
            # disk traffic, and the cost of every subsequent read.
            payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        else:
            payload = json.dumps(data, ensure_ascii=False, indent=2)
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(path)
        if path == NODES_FILE:
            try:
                signature = _pool_signature()
            except OSError:
                signature = None
            _install_pool(data, signature)
            try:
                _progress_path().unlink(missing_ok=True)
            except OSError:
                # Already invalidated by the new base file signature.
                pass


def read_json(path: Path, default: Any) -> Any:
    with storage_lock:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return default


def _random_credential() -> str:
    chars = string.ascii_letters + string.digits
    while True:
        value = "".join(random.choices(chars, k=12))
        if any(c.islower() for c in value) and any(c.isupper() for c in value) and any(c.isdigit() for c in value):
            return value


def generate_random_password() -> str:
    return _random_credential()


def generate_random_username() -> str:
    while True:
        value = _random_credential()
        if value[0].isalpha():
            return value


def default_proxy_slot(index: int) -> dict[str, Any]:
    return {
        "id": index + 1,
        "port": PROXY_PORTS[index],
        "interface": PROXY_INTERFACES[index],
        "preferred_country": "",
        "routing_ip_type": "all",
        "switch_mode": "auto",
        "enabled": True,
        "last_node_id": "",
    }


def normalize_proxy_slots(value: Any, legacy_country: str = "") -> list[dict[str, Any]]:
    source = value if isinstance(value, list) else []
    normalized: list[dict[str, Any]] = []
    for index in range(len(PROXY_PORTS)):
        slot = default_proxy_slot(index)
        if index < len(source) and isinstance(source[index], dict):
            incoming = source[index]
            slot["preferred_country"] = str(incoming.get("preferred_country") or "").strip()
            ip_type = str(incoming.get("routing_ip_type") or "all").strip()
            slot["routing_ip_type"] = ip_type if ip_type in ("all", "residential", "hosting") else "all"
            switch_mode = str(incoming.get("switch_mode") or "auto").strip()
            slot["switch_mode"] = switch_mode if switch_mode in ("auto", "fixed") else "auto"
            slot["enabled"] = bool(incoming.get("enabled", True))
            slot["last_node_id"] = str(incoming.get("last_node_id") or "").strip()
        elif index == 0 and legacy_country:
            slot["preferred_country"] = legacy_country
        normalized.append(slot)
    return normalized


def load_ui_config() -> dict[str, Any]:
    with storage_lock:
        auth_file = DATA_DIR / "ui_auth.json"
        config = {
            "username": "", "secret_path": "EJsW2EeBo9lY", "password": "",
            "host": UI_HOST, "port": UI_PORT,
            "proxy_username": os.environ.get("LOCAL_PROXY_USER") or os.environ.get("LOCAL_PROXY_USERNAME") or "",
            "proxy_password": os.environ.get("LOCAL_PROXY_PASS") or os.environ.get("LOCAL_PROXY_PASSWORD") or "",
            "node_pool_mode": DEFAULT_NODE_POOL_MODE,
            "region_node_limit": DEFAULT_REGION_NODE_LIMIT,
            "global_node_limit": DEFAULT_GLOBAL_NODE_LIMIT,
            "node_test_workers": DEFAULT_NODE_TEST_WORKERS,
            "max_scan_rows": DEFAULT_MAX_SCAN_ROWS,
            "node_auto_retest_seconds_per_node": DEFAULT_NODE_AUTO_RETEST_SECONDS_PER_NODE,
            "proxy_slots": normalize_proxy_slots(None),
        }
        updated = False
        data: dict[str, Any] = {}
        if auth_file.exists():
            try:
                loaded = json.loads(auth_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
                    config.update(data)
            except Exception:
                updated = True
        if not config.get("username"):
            config["username"] = generate_random_username(); updated = True
        if not config.get("password"):
            config["password"] = generate_random_password(); updated = True
        if config.get("port") != UI_PORT:
            config["port"] = UI_PORT; updated = True
        if config.get("host") != UI_HOST:
            config["host"] = UI_HOST; updated = True
        legacy_country = str(data.get("force_country") or "").strip() if data.get("routing_mode") == "fixed_region" else ""
        slot_source = config.get("proxy_slots") if "proxy_slots" in data else None
        normalized_slots = normalize_proxy_slots(slot_source, legacy_country)
        if "proxy_slots" not in data or normalized_slots != config.get("proxy_slots"):
            config["proxy_slots"] = normalized_slots; updated = True
        for key in ("proxy_username", "proxy_password"):
            if key not in data:
                updated = True
            config[key] = str(config.get(key) or "")
        if "api_url" in config:
            config.pop("api_url", None)
            updated = True
        if "api_ssl_verify" in config:
            config.pop("api_ssl_verify", None)
            updated = True
        legacy_cache_size = config.pop("node_cache_size", None)
        if legacy_cache_size is not None:
            updated = True
        if data.get("node_pool_mode") not in NODE_POOL_MODES:
            config["node_pool_mode"] = DEFAULT_NODE_POOL_MODE
            updated = True
        numeric_settings = (
            ("region_node_limit", DEFAULT_REGION_NODE_LIMIT, MIN_REGION_NODE_LIMIT, MAX_REGION_NODE_LIMIT),
            ("global_node_limit", DEFAULT_GLOBAL_NODE_LIMIT, MIN_GLOBAL_NODE_LIMIT, MAX_GLOBAL_NODE_LIMIT),
            ("node_test_workers", DEFAULT_NODE_TEST_WORKERS, MIN_NODE_TEST_WORKERS, MAX_NODE_TEST_WORKERS),
            ("max_scan_rows", DEFAULT_MAX_SCAN_ROWS, MIN_SCAN_ROWS, MAX_SCAN_ROWS_LIMIT),
            (
                "node_auto_retest_seconds_per_node",
                DEFAULT_NODE_AUTO_RETEST_SECONDS_PER_NODE,
                MIN_NODE_AUTO_RETEST_SECONDS_PER_NODE,
                MAX_NODE_AUTO_RETEST_SECONDS_PER_NODE,
            ),
        )
        for key, default, minimum, maximum in numeric_settings:
            try:
                value = int(str(config.get(key, default)))
            except ValueError:
                value = default
            if not minimum <= value <= maximum:
                value = default
            if type(data.get(key)) is not int or config.get(key) != value:
                config[key] = value
                updated = True
        for key in ("proxy_port", "routing_mode", "force_country", "routing_ip_type", "connection_enabled", "fixed_node_id", "favorite_node_ids", "fav_fail_fallback"):
            if key in config:
                config.pop(key, None); updated = True
        if not auth_file.exists() or updated:
            try:
                write_json(auth_file, config)
            except Exception:
                pass
        return config


def save_ui_config(config: dict[str, Any]) -> None:
    write_json(DATA_DIR / "ui_auth.json", config)


def update_ui_config(mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """Serialize a complete UI-config read/modify/write transaction."""
    with storage_lock:
        config = load_ui_config()
        mutator(config)
        save_ui_config(config)
        return copy.deepcopy(config)


def read_nodes() -> list[dict[str, Any]]:
    with _nodes_lock:
        rows = _load_pool()
        return [row.copy() for row in rows] if _nodes_flat else copy.deepcopy(rows)
