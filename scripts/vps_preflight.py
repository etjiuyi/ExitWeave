"""Linux VPS 只读预检，不修改路由或系统配置。

Checks everything install.sh / the service actually need, so an
unsupported VPS fails here with a clear reason instead of halfway
through installation: OS family/version, Python, systemd, TUN
openability, architecture, required binaries, free disk, and whether
the panel/protocol ports are already taken by something else.
"""

from __future__ import annotations

import os
import platform
import shutil
import socket
import subprocess
import sys
from pathlib import Path

# (name, port) the deployment binds; already-bound by another process
# means install would succeed but the service/panel would not come up.
PORTS = [("面板 HTTP", 8787), ("HTTPS/订阅", 443), ("证书申请", 80),
         ("SOCKS5 槽位1", 20000), ("VLESS", 20001), ("VMess", 20002),
         ("Trojan", 20003)]
MIN_PYTHON = (3, 10)
MIN_DISK_BYTES = 512 * 1024 * 1024


def command_output(args: list[str]) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=5, check=False)
        return (result.stdout or result.stderr).strip()
    except (OSError, subprocess.TimeoutExpired):
        return "不可用"


def os_release(path: Path = Path("/etc/os-release")) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("\"'")
    except OSError:
        pass
    return values


def supported_os(values: dict[str, str]) -> tuple[bool, str]:
    name = values.get("ID", "")
    version = values.get("VERSION_ID", "")
    pretty = values.get("PRETTY_NAME") or name or "未知发行版"
    if name == "ubuntu":
        try:
            major = int(version.split(".")[0])
        except ValueError:
            major = 0
        return major >= 22, f"{pretty}（需要 Ubuntu 22.04+）" if major < 22 else pretty
    if name == "debian":
        try:
            major = int(version.split(".")[0])
        except ValueError:
            major = 0
        return major >= 12, f"{pretty}（需要 Debian 12+）" if major < 12 else pretty
    return False, f"{pretty}（仅支持 Ubuntu 22.04+ / Debian 12+）"


def port_free(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def tun_openable(path: Path = Path("/dev/net/tun")) -> tuple[bool, str]:
    if not path.exists():
        return False, "未发现 /dev/net/tun（VPS 未开启 TUN）"
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError as exc:
        return False, f"{path} 存在但无法打开：{exc.strerror or exc}（权限/CAP_NET_ADMIN 不足）"
    os.close(fd)
    return True, str(path)


def collect_checks() -> list[tuple[str, bool, str]]:
    checks: list[tuple[str, bool, str]] = []
    is_linux = platform.system() == "Linux"
    checks.append(("操作系统", is_linux, platform.platform()))
    ok, detail = supported_os(os_release())
    checks.append(("发行版版本", ok, detail))
    checks.append(("CPU 架构", platform.machine() in ("x86_64", "amd64", "aarch64", "arm64"),
                   platform.machine() or "未知"))
    py_ok = sys.version_info >= MIN_PYTHON
    checks.append(("Python 版本", py_ok,
                   f"{platform.python_version()}（需要 3.10+）" if not py_ok
                   else platform.python_version()))
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    checks.append(("root 权限", is_root,
                   "已具备 root 权限" if is_root else "请用 sudo 运行预检"))
    systemd = shutil.which("systemctl") and Path("/run/systemd/system").exists()
    checks.append(("systemd", bool(systemd),
                   "systemd 正在运行" if systemd else "未检测到运行中的 systemd"))
    for label, binary in (("OpenVPN", "openvpn"), ("sing-box", "sing-box"),
                          ("certbot", "certbot"), ("git", "git")):
        found = shutil.which(binary)
        version = (command_output([found, "--version"]).splitlines() or [""])[0] if found else ""
        checks.append((label, bool(found), version or found or "未安装（安装脚本会安装）"))
    ok, detail = tun_openable()
    checks.append(("TUN 设备", ok, detail))
    ip = shutil.which("ip")
    route = command_output([ip, "route", "show", "default"]) if ip else "未安装 iproute2"
    checks.append(("当前默认路由", bool(ip and route and route != "不可用"),
                   route or "未发现默认路由"))
    try:
        free = shutil.disk_usage("/opt" if Path("/opt").exists() else "/").free
        checks.append(("磁盘剩余空间", free >= MIN_DISK_BYTES,
                       f"{free // (1024 * 1024)} MiB（至少需要 512 MiB）"))
    except OSError:
        checks.append(("磁盘剩余空间", False, "无法检测"))
    busy = [f"{name} {port}" for name, port in PORTS if not port_free(port)]
    checks.append(("端口占用", not busy,
                   "已被占用：" + "、".join(busy) if busy
                   else "面板/协议端口均空闲（服务已运行时占用属正常）"))
    return checks


# Binaries install.sh installs itself: missing before install is fine,
# everything else must already hold or installation cannot succeed.
INSTALLABLE = {"OpenVPN", "sing-box", "certbot", "git"}


def main() -> int:
    checks = collect_checks()
    print("ExitWeave Linux VPS 只读预检")
    print("该脚本不会启动 VPN，也不会修改路由。")
    for name, ok, detail in checks:
        print(f"[{'通过' if ok else '需处理'}] {name}：{detail}")
    route_ok = any(name == "当前默认路由" and ok for name, ok, _ in checks)
    if platform.system() == "Linux" and route_ok:
        print("ExitWeave 会在连接前自动检测 IPv4 出口并建立管理流量策略路由。")
        print("当前保护面向单 IPv4 出口，不覆盖 IPv6 或复杂多出口策略。")
        print("首次连接仍建议确认 VPS 带外控制台可用。")
    hard_fail = [name for name, ok, _ in checks if not ok and name not in INSTALLABLE]
    # Port occupancy is advisory here: on a re-run our own service holds
    # the ports, and install.sh restarts it.
    hard_fail = [name for name in hard_fail if name != "端口占用"]
    if hard_fail:
        print("预检未通过：" + "、".join(hard_fail))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
