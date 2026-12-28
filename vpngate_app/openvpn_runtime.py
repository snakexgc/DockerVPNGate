from __future__ import annotations

import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import vpn_utils
from .config import (
    AUTH_FILE, CONFIG_DIR, DATA_DIR, OPENVPN_AUTH_PASS, OPENVPN_AUTH_USER,
    OPENVPN_CMD, OPENVPN_TEST_TIMEOUT_SECONDS, ROOT_DIR, UPSTREAM_PROXY_AUTH_FILE,
)
from .logging_utils import log_to_json
from .openvpn_config import UnsafeOpenVPNConfig, validate_openvpn_config

_state_writer: Callable[..., None] | None = None
_proxy_auth_lock = threading.Lock()
_version_lock = threading.Lock()


def configure_state_writer(writer: Callable[..., None]) -> None:
    global _state_writer
    _state_writer = writer


def _set_state(**updates: Any) -> None:
    if _state_writer is not None:
        _state_writer(**updates)

def ensure_dirs() -> None:
    DATA_DIR.mkdir(exist_ok=True, parents=True)
    CONFIG_DIR.mkdir(exist_ok=True, parents=True)
    if not AUTH_FILE.exists():
        AUTH_FILE.write_text(f"{OPENVPN_AUTH_USER}\n{OPENVPN_AUTH_PASS}\n", encoding="utf-8")
        try:
            AUTH_FILE.chmod(0o600)
        except OSError:
            pass

def upstream_proxy_auth_file() -> str | None:
    username, password = vpn_utils.get_upstream_proxy_auth()
    if username is None:
        return None
    credentials = f"{username}\n{password or ''}\n".encode("utf-8")
    try:
        with _proxy_auth_lock:
            target = UPSTREAM_PROXY_AUTH_FILE
            target.parent.mkdir(exist_ok=True, parents=True)
            try:
                if target.read_bytes() == credentials:
                    if os.name != "nt" and target.stat().st_mode & 0o077:
                        target.chmod(0o600)
                    return str(target)
            except FileNotFoundError:
                pass
            # A child process reads this path after Popen returns. Replacing a
            # closed, private file keeps concurrent readers off partial writes.
            tmp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
            try:
                with tmp:
                    tmp.write(credentials)
                os.replace(tmp.name, target)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        return str(UPSTREAM_PROXY_AUTH_FILE)
    except Exception as exc:
        print(f"[上游代理认证] 写入认证文件失败: {exc}", flush=True)
        return None

_openvpn_version: tuple[int, int] | None = None
_version_retry_after = 0.0

def split_openvpn_command() -> list[str]:
    try:
        return shlex.split(OPENVPN_CMD, posix=(os.name != "nt")) or ["openvpn"]
    except ValueError as exc:
        raise RuntimeError(f"OPENVPN_CMD 配置无法解析: {exc}") from exc

def get_openvpn_version() -> tuple[int, int]:
    global _openvpn_version, _version_retry_after
    with _version_lock:
        if _openvpn_version is not None:
            return _openvpn_version
        if time.monotonic() < _version_retry_after:
            return (2, 4)
        try:
            cmd = split_openvpn_command()
            res = subprocess.run(cmd + ["--version"], capture_output=True, text=True, timeout=2)
            match = re.search(r"OpenVPN\s+(\d+)\.(\d+)", res.stdout or res.stderr)
            if match:
                _openvpn_version = (int(match[1]), int(match[2]))
                return _openvpn_version
        except (OSError, subprocess.SubprocessError):
            pass
        _version_retry_after = time.monotonic() + 1.0
    # Preserve the legacy fallback but retry detection after transient failures.
    return (2, 4)

def openvpn_command(config_file: str, route_nopull: bool, dev: str = "tun0") -> list[str]:
    command = split_openvpn_command()
    command.extend(
        [
            "--config",
            config_file,
            "--dev",
            dev,
            "--dev-type",
            "tun",
            "--pull-filter",
            "ignore",
            "route-ipv6",
            "--pull-filter",
            "ignore",
            "ifconfig-ipv6",
            "--route-delay",
            "2",
            "--connect-retry-max",
            "1",
            "--connect-timeout",
            "15",
            "--auth-user-pass",
            str(AUTH_FILE),
            "--auth-nocache",
        ]
    )

    version = get_openvpn_version()
    cipher_option = "--data-ciphers" if version >= (2, 5) else "--ncp-ciphers"
    command.extend([cipher_option, "AES-128-CBC:AES-256-GCM:AES-128-GCM:CHACHA20-POLY1305"])

    command.extend(["--verb", "3"])
    # Level 1 allows OpenVPN's built-in ip/route helpers but forbids downloaded
    # profiles from invoking user-defined programs. The profile is allowlisted
    # again immediately before process creation.
    command.extend(["--script-security", "1"])

    if os.path.exists("/etc/ssl/certs"):
        command.extend(["--capath", "/etc/ssl/certs"])

    try:
        content = Path(config_file).read_text(encoding="utf-8", errors="replace")
        if vpn_utils.is_config_tcp(content):
            ptype, host, port = vpn_utils.get_upstream_proxy()
            auth_file = upstream_proxy_auth_file()
            if ptype == "socks" and host and port:
                command.extend(["--socks-proxy", host, str(port)])
                if auth_file:
                    command.append(auth_file)
            elif ptype == "http" and host and port:
                command.extend(["--http-proxy", host, str(port)])
                if auth_file:
                    command.append(auth_file)
    except Exception:
        pass

    if route_nopull:
        # This application routes only sockets explicitly bound to the TUN
        # device through a dedicated policy table. route-nopull blocks routes
        # pushed by the server, while route-noexec also blocks route directives
        # embedded in a downloaded .ovpn file. Without both, one unusual node
        # can replace the container's main/default route and take the API and
        # every other node offline.
        command.extend(["--route-nopull", "--route-noexec"])
        # OpenVPN 2.7 added a default DNS helper on Linux. No individual
        # tunnel or temporary node test should change the shared resolver.
        if version >= (2, 7) and sys.platform.startswith("linux"):
            command.extend(["--dns-updown", "disable"])
    return command

def stop_process(process: subprocess.Popen[str] | None) -> None:
    if process is None:
        return
    try:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
    finally:
        if process.stdout is not None:
            try:
                process.stdout.close()
            except OSError:
                pass

def kill_existing_openvpn_processes() -> None:
    if not sys.platform.startswith("linux"):
        return
    try:
        own_markers = [
            str(DATA_DIR),
            str(CONFIG_DIR),
            str(AUTH_FILE),
            str(UPSTREAM_PROXY_AUTH_FILE),
        ]
        killed_pids: list[int] = []
        proc_root = Path("/proc")
        if not proc_root.exists():
            return
        for proc_dir in proc_root.iterdir():
            if not proc_dir.name.isdigit():
                continue
            pid = int(proc_dir.name)
            if pid == os.getpid():
                continue
            try:
                raw = (proc_dir / "cmdline").read_bytes()
            except OSError:
                continue
            if not raw:
                continue
            args = [part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part]
            if not args:
                continue
            cmdline = " ".join(args)
            executable = Path(args[0]).name.lower()
            if "openvpn" not in executable and "openvpn" not in cmdline.lower():
                continue
            if any(marker and marker in cmdline for marker in own_markers):
                try:
                    os.kill(pid, signal.SIGTERM)
                    killed_pids.append(pid)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    print(f"[Cleanup] No permission to terminate OpenVPN PID {pid}", flush=True)
        if killed_pids:
            time.sleep(0.5)
            for pid in killed_pids:
                try:
                    raw = (proc_root / str(pid) / "cmdline").read_bytes()
                    cmdline = " ".join(part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part)
                    if any(marker and marker in cmdline for marker in own_markers):
                        os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except (OSError, PermissionError):
                    pass
            print(f"[Cleanup] Terminated DockerVPNGate OpenVPN processes: {killed_pids}", flush=True)
    except Exception as e:
        print(f"[Cleanup Error] Failed to kill existing OpenVPN processes: {e}", flush=True)

def update_handshake_status(line_lower: str) -> None:
    status_map = {
        "resolving": ("解析域名", "正在解析服务器域名与 IP 地址..."),
        "udp link local": ("物理连接", "已创建本地套接字，开始尝试发送数据包..."),
        "tcp link local": ("物理连接", "已创建本地套接字，开始尝试发送数据包..."),
        "tls: initial packet": ("证书握手", "已成功发送首包，正在与远程服务器建立 TLS 安全通道..."),
        "verify ok": ("证书校验", "服务器证书校验成功，正在进行身份验证..."),
        "peer connection initiated": ("协商加密", "控制通道已建立，已初始化与服务器的加密对等连接..."),
        "push_request": ("请求配置", "正在向服务器发送 PUSH_REQUEST 请求配置参数与 IP 分配..."),
        "push_reply": ("应用配置", "已接收服务器 PUSH_REPLY，获取到 IP 分配，正在准备配置网卡..."),
        "tun/tap device": ("创建网卡", "正在创建虚拟通道并打开 TUN 虚拟网卡设备..."),
        "do_ifconfig": ("网卡配置", "正在为虚拟网卡配置 IP 地址及相关网络属性..."),
    }
    for key, (short_status, detailed_desc) in status_map.items():
        if key in line_lower:
            _set_state(active_node_latency=short_status, last_check_message=detailed_desc)
            break

def run_openvpn_until_ready(
    config_file: str,
    keep_alive: bool,
    route_nopull: bool,
    timeout: int | None = None,
    dev: str = "tun0",
    log_live: bool | None = None,
    cancel_event: threading.Event | None = None,
    on_process_start: Any = None,
) -> tuple[bool, str, subprocess.Popen[str] | None]:
    limit = timeout if timeout is not None else OPENVPN_TEST_TIMEOUT_SECONDS
    emit_live_logs = keep_alive if log_live is None else log_live
    try:
        validate_openvpn_config(Path(config_file).read_text(encoding="utf-8", errors="strict"))
    except (OSError, UnicodeError, UnsafeOpenVPNConfig) as exc:
        return False, f"[错误代码 2008] [ERR_OVPN_UNSAFE_CONFIG] 已拒绝不安全的 OpenVPN 配置: {exc}", None
    try:
        process = subprocess.Popen(
            openvpn_command(config_file, route_nopull, dev),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(ROOT_DIR),
        )
    except FileNotFoundError:
        return False, "[错误代码 2001] [ERR_OVPN_CMD_NOT_FOUND] 未找到 openvpn 命令。原因: 系统未安装 openvpn，或 PATH 环境变量不正确。", None
    except OSError as exc:
        return False, f"[错误代码 2002] [ERR_OVPN_START_FAILED] openvpn 启动失败: {exc}。原因: 系统权限不足或配置冲突。", None
    try:
        if on_process_start is not None:
            on_process_start(process)
        ok, message = _wait_for_startup(process, limit, emit_live_logs, cancel_event)
    except BaseException:
        # Callbacks, live status writes and reader startup can all fail after
        # Popen has succeeded but before ownership transfers to the caller.
        stop_process(process)
        raise
    if not keep_alive or not ok:
        stop_process(process)
        return ok, message, None
    return ok, message, process


def _wait_for_startup(
    process: subprocess.Popen[str], limit: int, emit_live_logs: bool,
    cancel_event: threading.Event | None,
) -> tuple[bool, str]:
    lines: queue.Queue[str | None] = queue.Queue()
    startup_done = [False]
    openvpn_logs: list[str] = []

    def reader() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            line_str = line.rstrip()
            if not startup_done[0]:
                openvpn_logs.append(line_str)
                lines.put(line_str)
            else:
                if emit_live_logs:
                    print(f"[OpenVPN] {line_str}", flush=True)
        if not startup_done[0]:
            lines.put(None)

    threading.Thread(target=reader, daemon=True).start()
    started = time.monotonic()
    tail: list[str] = []
    ok = False
    message = "OpenVPN did not complete initialization."
    while time.monotonic() - started < limit:
        if cancel_event is not None and cancel_event.is_set():
            message = "节点测试已取消"
            break
        try:
            line = lines.get(timeout=0.5)
        except queue.Empty:
            if process.poll() is not None:
                break
            continue
        if line is None:
            break
        if line:
            tail.append(line)
            tail = tail[-50:]
            if emit_live_logs:
                print(f"[OpenVPN] {line}", flush=True)
        lower = line.lower()
        if emit_live_logs:
            update_handshake_status(lower)
        if "initialization sequence completed" in lower:
            ok = True
            message = f"OpenVPN connected in {int((time.monotonic() - started) * 1000)} ms."
            break
        if "auth_failed" in lower or "authentication failed" in lower:
            message = "AUTH_FAILED"
            break
        if "cannot ioctl" in lower or "fatal error" in lower:
            message = line[-220:]
            break
    else:
        message = f"OpenVPN timeout after {limit}s."

    startup_done[0] = True
    # Live OpenVPN output is already mirrored into structured logs by Tee.
    # Quiet batch probes still need one explicit bulk write per startup line.
    if not emit_live_logs:
        for line_str in openvpn_logs:
            level = "INFO"
            line_lower = line_str.lower()
            if "error" in line_lower or "failed" in line_lower or "cannot" in line_lower or "fatal" in line_lower or "permission denied" in line_lower:
                level = "ERROR"
            elif "warning" in line_lower or "warn" in line_lower or "deprecated" in line_lower:
                level = "WARNING"
            log_to_json(level, "VPN", f"[OpenVPN] {line_str}")

    cancelled = cancel_event is not None and cancel_event.is_set()
    if not ok and not cancelled:
        err_code, diag_msg = vpn_utils.diagnose_openvpn_failure(tail)
        message = f"[错误代码 {err_code}] {diag_msg} (原始日志尾部: {tail[-1][-100:] if tail else '无'})"
    return ok, message
