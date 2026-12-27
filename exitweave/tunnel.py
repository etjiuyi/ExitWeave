"""OpenVPN 隧道生命周期管理（每槽位一个实例、一个 tun 设备）。

隧道使用 route-nopull：不接管主机默认路由，代理流量靠 SO_BINDTODEVICE /
sing-box bind_interface 绑定到本槽位的 tun 设备，多条隧道可并行。
"""

from __future__ import annotations

import ipaddress
import os
import platform
import queue
import shlex
import shutil
import re
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from . import config
from .management_route import configure as configure_management_route


class TunnelError(RuntimeError):
    pass


_EXIT_IP_URLS = ("https://ping0.cc/ip/", "https://api.ipify.org",
                  "https://ifconfig.me/ip")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def _valid_ipv4(value: Any) -> str:
    try:
        return str(ipaddress.IPv4Address(str(value or "").strip()))
    except ValueError:
        return ""


def _fetch_exit_ip(interface: str, timeout: float = 6) -> str:
    """Race several exit-IP echo services through the tunnel; first valid
    IPv4 wins. Parallel racing keeps a slow/blocked service (the old code
    waited up to 10s on ping0.cc alone, after the TCP probes) from
    dominating the test time."""
    def fetch(url: str) -> str:
        try:
            result = subprocess.run(
                ["curl", "-fsS", "--max-time", str(timeout),
                 "--interface", interface, url],
                capture_output=True, text=True, timeout=timeout + 2)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        if result.returncode != 0:
            return ""
        match = _IPV4_RE.search(result.stdout or "")
        return _valid_ipv4(match.group(0)) if match else ""

    pool = ThreadPoolExecutor(max_workers=len(_EXIT_IP_URLS))
    try:
        futures = [pool.submit(fetch, url) for url in _EXIT_IP_URLS]
        for future in as_completed(futures, timeout=timeout + 3):
            ip = future.result()
            if ip:
                return ip
    except Exception:
        pass
    finally:
        # Losing curls are bounded by --max-time; don't wait for them.
        pool.shutdown(wait=False)
    return ""


def _verify_egress(interface: str, expected_ip: Any = "") -> str:
    """Strict acceptance check shared by the node test and formal connect:
    a real HTTPS request through the tunnel must return an exit IP, and
    when the node's own IP is known it must be that IP. The old check
    accepted 3/5 bare TCP connects with no exit-IP proof, which is how
    nodes that could not really carry traffic showed as 可用."""
    exit_ip = _fetch_exit_ip(interface)
    if not exit_ip:
        raise TunnelError("隧道已建立，但出口 IP 验证失败（出站 HTTPS 不通）")
    expected = _valid_ipv4(expected_ip)
    if expected and exit_ip != expected:
        raise TunnelError(f"出口 IP {exit_ip} 与节点 IP {expected} 不一致")
    return exit_ip


def _check_egress(interface: str) -> None:
    """Watchdog liveness check (lenient on purpose: an exit-IP service
    outage must not kill a working tunnel). Exit-IP and TCP probes run
    in parallel instead of sequentially."""
    # Anycast DNS IPs can stay reachable while general traffic times out,
    # so also probe ordinary web endpoints by resolved address.
    targets = ("1.1.1.1", "8.8.8.8", "9.9.9.9", "142.250.72.14", "93.184.215.14")

    def probe(address: str) -> str:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(5)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE,
                                interface.encode("ascii") + b"\0")
                sock.connect((address, 443))
            return ""
        except OSError as exc:
            return f"{address}:443 {exc}"

    with ThreadPoolExecutor(max_workers=len(targets) + 1) as pool:
        ip_future = pool.submit(_fetch_exit_ip, interface, 5)
        errors = list(pool.map(probe, targets))
        if ip_future.result():
            return
    tcp_ok = sum(1 for e in errors if not e)
    if tcp_ok < 3:
        raise TunnelError("OpenVPN 握手完成，但隧道出站探测失败：出口 IP 服务不通 | "
                          + " | ".join(e for e in errors if e))


# --- OpenVPN config whitelist (S1) -------------------------------------
# Node configs come from a public source / mirrors / pasted text and the
# service runs as root, while standby probing executes configs without a
# click.  Anything not explicitly safe is dropped and the config is
# rebuilt, so directives such as script-security/up/down/plugin/
# management (root command execution) can never reach OpenVPN.  File
# references are dropped too: only inline <ca>/<cert>/<key> blocks pass.
_SAFE_FLAG_DIRECTIVES = {
    'client', 'nobind', 'persist-key', 'persist-tun', 'tls-client',
    'float', 'fast-io', 'remote-random', 'mute-replay-warnings',
    'auth-nocache', 'pull', 'tls-exit', 'single-session',
}
_SAFE_TOKEN_DIRECTIVES = {
    'proto': {'udp', 'tcp', 'udp4', 'tcp4', 'udp6', 'tcp6',
              'udp-client', 'tcp-client', 'udp4-client', 'tcp4-client',
              'udp6-client', 'tcp6-client'},
    'remote-cert-tls': {'server', 'client'},
    'key-direction': {'0', '1'},
    'auth-retry': {'none', 'nointeract', 'interact'},
    'comp-lzo': {'no', 'yes', 'adaptive'},
    'compress': {'', 'lzo', 'lz4', 'lz4-v2', 'stub', 'stub-v2'},
    'allow-compression': {'no', 'yes', 'asym'},
    'resolv-retry': None,  # infinite or seconds, checked below
    'explicit-exit-notify': None,
}
_SAFE_NUMERIC_DIRECTIVES = {
    'connect-retry', 'connect-retry-max', 'server-poll-timeout',
    'hand-window', 'reneg-sec', 'tls-timeout', 'tun-mtu', 'fragment',
    'mssfix', 'sndbuf', 'rcvbuf', 'replay-window', 'max-routes',
    'connect-timeout', 'tls-version-min', 'tls-version-max',
}
_SAFE_VALUE_DIRECTIVES = {
    'cipher', 'auth', 'data-ciphers', 'data-ciphers-fallback',
    'tls-cipher', 'tls-ciphersuites', 'remote-cert-ku',
    'remote-cert-eku', 'verify-x509-name', 'peer-fingerprint',
    'ecdh-curve', 'providers',
}
_INLINE_BLOCKS = {'ca', 'cert', 'key', 'tls-auth', 'tls-crypt',
                  'tls-crypt-v2', 'extra-certs', 'auth-user-pass',
                  'pkcs12'}
_HOST_RE = re.compile(r'^[A-Za-z0-9._:\[\]-]+$')
_TOKEN_RE = re.compile(r'^[A-Za-z0-9._:+/@=,-]+$')


def _safe_directive(parts: list[str]) -> str | None:
    if not parts:
        return None
    name = parts[0].lower().lstrip('-')
    args = parts[1:]
    if name in _SAFE_FLAG_DIRECTIVES:
        return name if not args else None
    if name == 'remote':
        if len(args) not in (2, 3) or not _HOST_RE.match(args[0]):
            return None
        if not args[1].isdigit() or not 1 <= int(args[1]) <= 65535:
            return None
        if len(args) == 3 and args[2].lower() not in _SAFE_TOKEN_DIRECTIVES['proto']:
            return None
        return ' '.join(['remote', args[0], args[1]] +
                        ([args[2].lower()] if len(args) == 3 else []))
    if name in _SAFE_TOKEN_DIRECTIVES:
        allowed = _SAFE_TOKEN_DIRECTIVES[name]
        if name == 'compress' and not args:
            return 'compress'
        if len(args) != 1:
            return None
        value = args[0].lower()
        if allowed is not None and value not in allowed:
            return None
        if name == 'resolv-retry' and value != 'infinite' and not value.isdigit():
            return None
        if name == 'explicit-exit-notify' and not value.isdigit():
            return None
        return f'{name} {value}'
    if name in _SAFE_NUMERIC_DIRECTIVES:
        if not 1 <= len(args) <= 2 or not all(
                re.fullmatch(r'[0-9]+(\.[0-9]+)?', a) for a in args):
            return None
        return ' '.join([name, *args])
    if name in _SAFE_VALUE_DIRECTIVES:
        if not 1 <= len(args) <= 3 or not all(_TOKEN_RE.match(a) for a in args):
            return None
        return ' '.join([name, *args])
    return None


def _prepare_config(config_text: str) -> str:
    """Rebuild an untrusted OpenVPN config from a directive whitelist.

    Also drops inactive/ping/keepalive (servers that trigger an
    inactivity restart seconds after connecting); ExitWeave appends its
    own keepalive and ignores pushed inactivity exits and any pushed
    script/route options."""
    kept: list[str] = []
    block: str | None = None
    block_lines: list[str] = []
    in_connection = False
    for raw in config_text.splitlines():
        line = raw.strip()
        if block is not None:
            if line.lower() == f'</{block}>':
                kept.append(f'<{block}>')
                kept.extend(block_lines)
                kept.append(f'</{block}>')
                block, block_lines = None, []
            elif line and not line.startswith(('<', '#', ';')):
                # PEM/base64/credential material only; a line that could
                # break out of the block is discarded.
                block_lines.append(line)
            continue
        if not line or line.startswith(('#', ';')):
            continue
        lowered = line.lower()
        if lowered == '<connection>':
            in_connection = True
            kept.append('<connection>')
            continue
        if lowered == '</connection>':
            if in_connection:
                kept.append('</connection>')
            in_connection = False
            continue
        if lowered.startswith('<') and lowered.endswith('>'):
            name = lowered[1:-1].strip()
            if name in _INLINE_BLOCKS and not in_connection:
                block, block_lines = name, []
            continue
        try:
            parts = shlex.split(line)
        except ValueError:
            continue
        safe = _safe_directive(parts)
        if safe:
            kept.append(safe)
    if in_connection:
        kept.append('</connection>')
    if not any(line == 'client' for line in kept):
        kept.insert(0, 'client')
    kept.extend([
        '',
        '# ExitWeave: whitelisted config, no scripts, keep tunnel alive',
        'script-security 0',
        'keepalive 10 60',
        'pull-filter ignore "inactive"',
        'pull-filter ignore "up"',
        'pull-filter ignore "down"',
        'pull-filter ignore "plugin"',
        'pull-filter ignore "management"',
        'pull-filter ignore "route"',
        'pull-filter ignore "redirect-gateway"',
        'pull-filter ignore "dhcp-option"',
        'verb 3',
    ])
    return '\n'.join(kept) + '\n'


def _build_tunnel_config(config_text: str, interface: str) -> str:
    """The one config builder for both the node test and formal connect,
    so a node that passes the test faces identical tunnel parameters
    when connecting. (The probe previously used pull-filter route
    ignores instead of route-nopull, a different path from connect.)"""
    return _prepare_config(config_text) + \
        f"dev {interface}\nroute-nopull\nconnect-timeout 10\n"


# Throwaway probe devices. A pool (instead of the single shared tun99)
# lets a manual test run while standby probing is in flight and lets
# standby candidates probe in parallel; previously a manual test during
# standby probing was silently dropped and looked like it hung.
_PROBE_DEVICES: queue.Queue[str] = queue.Queue()
for _i in range(90, 100):
    _PROBE_DEVICES.put(f"tun{_i}")

# Log markers that mean the node will not become usable; fail at once
# instead of waiting out the whole probe timeout.
_PROBE_FAIL_MARKERS = (
    ("AUTH_FAILED", "认证失败 AUTH_FAILED"),
    ("VERIFY ERROR", "证书验证失败"),
    ("TLS handshake failed", "TLS 握手失败"),
    ("Cannot resolve host address", "节点域名解析失败"),
    ("Connection refused", "连接被拒绝"),
    ("process restarting", "隧道建立后立即重启"),
    ("Restart pause", "隧道建立后立即重启"),
    ("Exiting due to fatal error", "OpenVPN 致命错误"),
    ("Cannot open TUN/TAP dev", "本机 TUN 设备不可用"),
)
_RESTART_MARKERS = ("AUTH_FAILED", "process restarting", "Restart pause",
                    "Closing TUN/TAP interface", "Inactivity timeout",
                    "SIGUSR1")


def _remote_endpoint(config_text: str) -> tuple[str, int, str]:
    host, port, proto = "", 0, "udp"
    for line in config_text.splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        if parts[0] == "remote" and len(parts) >= 3 and not host:
            host = parts[1]
            port = int(parts[2]) if parts[2].isdigit() else 0
            if len(parts) >= 4:
                proto = parts[3].lower()
        elif parts[0] == "proto" and len(parts) >= 2:
            proto = parts[1].lower()
    return host, port, proto


class TunnelManager:
    def __init__(self, interface: str | None = None) -> None:
        self.interface = interface or config.PROXY_INTERFACE
        self._lock = threading.RLock()
        self._process: subprocess.Popen[str] | None = None
        self._config_path: Path | None = None
        self._node: dict[str, Any] | None = None
        self._log: list[str] = []
        self._connected_at: float | None = None
        # Monotonic across reconnects and manual switches, even if tun0 keeps
        # the same name. Consumers must recreate device-bound sockets.
        self._generation = 0

    @staticmethod
    def supported() -> tuple[bool, str]:
        if platform.system() != "Linux":
            return False, "真实隧道需要 Linux VPS，当前运行环境不受支持"
        if os.geteuid() != 0:
            return False, "OpenVPN 需要 root 权限或具备 TUN/路由权限的 capability"
        if not shutil.which(config.OPENVPN_BIN):
            return False, f"未找到 OpenVPN 可执行文件：{config.OPENVPN_BIN}"
        return True, ""

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = self._process is not None and self._process.poll() is None
            return {
                "status": "up" if alive and self._connected_at else "connecting" if alive else "down",
                "node_id": self._node.get("id") if self._node else None,
                "hostname": self._node.get("hostname") if self._node else None,
                "connected_at": self._connected_at,
                "generation": self._generation,
                "error": self._log[-1] if self._log and not alive else "",
                "log": self._log[-20:],
            }

    def probe_node(self, node: dict[str, Any], timeout: float = 30) -> dict[str, Any]:
        """Real tunnel test on a throwaway tun device, same config and
        strict exit-IP verification as formal connect.

        可用 means all of: handshake completed, HTTPS through the tunnel
        returned the node's own exit IP, and the tunnel was still alive
        (no AUTH_FAILED/restart in the log) after a short stability hold.
        Fast failure: TCP remotes are pre-checked, fatal log markers and
        12s without handshake progress end the test early instead of
        waiting out the full timeout (previously up to ~55s with the
        sequential egress check)."""
        if not node.get("config"):
            return {"ok": False, "message": "节点缺少 OpenVPN 配置"}
        config_text = str(node["config"])
        host, port, proto = _remote_endpoint(config_text)
        if proto.startswith("tcp") and host and port:
            try:
                with socket.create_connection((host, port), timeout=3):
                    pass
            except OSError as exc:
                return {"ok": False,
                        "message": f"远程端口不可达 {host}:{port}（{exc}）"}
        try:
            device = _PROBE_DEVICES.get(timeout=timeout)
        except queue.Empty:
            return {"ok": False, "message": "测试通道忙，请稍后再试"}
        fd, path = tempfile.mkstemp(prefix="exitweave-probe-", suffix=".ovpn",
                                     dir=config.DATA_DIR)
        process = None
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(_build_tunnel_config(config_text, device))
            log_path = path + ".log"
            process = subprocess.Popen(
                [config.OPENVPN_BIN, "--config", path, "--auth-nocache",
                 "--script-security", "0",
                 "--connect-retry-max", "1", "--log", log_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, start_new_session=True)
            deadline = time.monotonic() + timeout
            last_progress = time.monotonic()
            last_len = 0
            text = ""
            while time.monotonic() < deadline:
                try:
                    text = Path(log_path).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                if len(text) != last_len:
                    last_len = len(text)
                    last_progress = time.monotonic()
                for marker, message in _PROBE_FAIL_MARKERS:
                    if marker in text:
                        return {"ok": False, "message": message}
                if "Initialization Sequence Completed" in text:
                    try:
                        exit_ip = _verify_egress(device, node.get("ip"))
                    except TunnelError as exc:
                        return {"ok": False, "message": str(exc)}
                    # Stability hold: nodes that die seconds after
                    # connecting used to pass the instant check.
                    time.sleep(2)
                    try:
                        text = Path(log_path).read_text(
                            encoding="utf-8", errors="replace")
                    except OSError:
                        pass
                    after = text.split("Initialization Sequence Completed", 1)[-1]
                    if process.poll() is not None or any(
                            m in after for m in _RESTART_MARKERS):
                        return {"ok": False,
                                "message": "隧道建立后立即断开，不可用"}
                    return {"ok": True, "exit_ip": exit_ip,
                            "message": f"隧道与出口 IP {exit_ip} 验证正常，可连接"}
                if process.poll() is not None:
                    break
                if time.monotonic() - last_progress > 12:
                    return {"ok": False,
                            "message": "握手 12 秒无进展，节点不可用"}
                time.sleep(0.1)
            for marker, message in _PROBE_FAIL_MARKERS:
                if marker in text:
                    return {"ok": False, "message": message}
            tail = [line.strip() for line in text.splitlines() if line.strip()][-3:]
            detail = " | ".join(tail)[-220:] if tail else "无输出"
            return {"ok": False, "message": f"握手超时，节点不可用（{detail}）"}
        finally:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
            # Only return the device to the pool once it is really gone,
            # so the next probe cannot inherit a dying tunnel's egress.
            for _ in range(20):
                if not Path(f"/sys/class/net/{device}").exists():
                    break
                time.sleep(0.1)
            _PROBE_DEVICES.put(device)
            Path(path).unlink(missing_ok=True)
            Path(path + ".log").unlink(missing_ok=True)

    def connect(self, node: dict[str, Any], timeout: float = 45) -> None:
        supported, reason = self.supported()
        if not supported:
            raise TunnelError(reason)
        if not node.get("config"):
            raise TunnelError("节点缺少 OpenVPN 配置")
        self.disconnect()
        try:
            configure_management_route()
        except (OSError, subprocess.CalledProcessError, RuntimeError, ValueError) as exc:
            raise TunnelError(f"无法保护 VPS 管理流量，已取消连接：{exc}") from exc
        fd, path = tempfile.mkstemp(prefix="exitweave-", suffix=".ovpn", dir=config.DATA_DIR)
        self._config_path = Path(path)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                # Multi-slot: never take over the host default route. Each
                # slot owns one tun device and proxy traffic binds to it.
                # Same builder as the node test probe.
                stream.write(_build_tunnel_config(str(node["config"]),
                                                  self.interface))
            command = [config.OPENVPN_BIN, "--config", str(self._config_path),
                       "--auth-nocache", "--script-security", "0"]
            with self._lock:
                self._node = node
                self._log = []
                self._process = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                    start_new_session=True,
                )
                process = self._process
            deadline = time.monotonic() + timeout
            assert process.stdout is not None
            reader = threading.Thread(target=self._read_output, args=(process,), daemon=True)
            reader.start()
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise TunnelError("OpenVPN 进程退出：" + " | ".join(self._log[-5:]))
                with self._lock:
                    ready = self._process is process and self._connected_at is not None
                if ready:
                    # Same strict exit-IP verification as the node test,
                    # so test and connect accept/reject identically.
                    _verify_egress(self.interface, node.get("ip"))
                    with self._lock:
                        if self._process is not process or self._connected_at is None or process.poll() is not None:
                            raise TunnelError("出站探测期间 OpenVPN 已断开")
                    return
                time.sleep(0.1)
            raise TunnelError("等待 OpenVPN 握手超时")
        except Exception:
            self.disconnect()
            raise

    def _read_output(self, process: subprocess.Popen[str]) -> None:
        if process.stdout is None:
            return
        for line in process.stdout:
            with self._lock:
                # A terminated reader can still drain buffered output. It
                # must not change the replacement process's readiness.
                if process is not self._process:
                    return
                self._log.append(line.rstrip())
                self._log = self._log[-100:]
                if "Initialization Sequence Completed" in line:
                    self._connected_at = time.time()
                    self._generation += 1
                elif any(marker in line for marker in (
                    'process restarting', 'Restart pause,',
                    'Closing TUN/TAP interface', 'TUN/TAP device ',
                    'Inactivity timeout', 'SIGUSR1', 'restarting',
                )):
                    self._connected_at = None

    def disconnect(self) -> None:
        with self._lock:
            process, path = self._process, self._config_path
            self._process = None
            self._config_path = None
            self._node = None
            self._connected_at = None
        if process and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        if path:
            path.unlink(missing_ok=True)

    def egress_ok(self) -> bool:
        try:
            _check_egress(self.interface)
            return True
        except Exception:
            return False

    def active_node(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._node) if self._node else None
