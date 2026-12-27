#!/usr/bin/env bash
set -Eeuo pipefail

readonly REPOSITORY_URL="https://github.com/fengyuemoo/ExitWeave.git"
readonly INSTALL_DIR="/opt/ExitWeave"
readonly ENV_DIR="/etc/exitweave"
readonly ENV_FILE="/etc/exitweave/exitweave.env"
readonly UNIT_FILE="/etc/systemd/system/exitweave.service"

fail() {
  printf 'ExitWeave 安装停止：%s\n' "$1" >&2
  exit 1
}

if [[ "$EUID" -ne 0 ]]; then
  fail "请使用 sudo bash install.sh 运行。"
fi

if [[ ! -r /etc/os-release ]]; then
  fail "无法识别 Linux 发行版。"
fi
# shellcheck disable=SC1091
. /etc/os-release
case "$ID" in
  ubuntu|debian) ;;
  *) fail "仅支持 Ubuntu/Debian，检测到 $PRETTY_NAME。" ;;
esac
version_major="${VERSION_ID%%.*}"
if [[ "$ID" == "ubuntu" && "$version_major" -lt 22 ]]; then
  fail "需要 Ubuntu 22.04 或更高版本，检测到 $PRETTY_NAME。"
fi
if [[ "$ID" == "debian" && "$version_major" -lt 12 ]]; then
  fail "需要 Debian 12 或更高版本，检测到 $PRETTY_NAME。"
fi
# Re-running must never silently widen exposure or drop existing settings.
rerun=0
[[ -e "$ENV_FILE" ]] && rerun=1
if [[ "$rerun" -eq 1 ]] && systemctl is-active --quiet exitweave 2>/dev/null; then
  printf '检测到 ExitWeave 正在运行；重跑安装会重启服务，当前隧道和出口会断开。\n'
  if [[ -t 0 ]]; then
    read -r -p '确认继续？[y/N] ' confirm_rerun
    [[ "$confirm_rerun" == "y" || "$confirm_rerun" == "Y" ]] || fail "已取消，未做任何修改。"
  fi
fi

if [[ -e "$INSTALL_DIR" ]]; then
  [[ -d "$INSTALL_DIR/.git" ]] || fail "$INSTALL_DIR 已存在且不是 Git 仓库，未覆盖任何文件。"
  origin="$(git -C "$INSTALL_DIR" remote get-url origin 2>/dev/null || true)"
  [[ "$origin" == "$REPOSITORY_URL" || "$origin" == "git@github.com:fengyuemoo/ExitWeave.git" ]] || fail "$INSTALL_DIR 的 origin 不是预期仓库，未修改现有目录。"
  [[ -z "$(git -C "$INSTALL_DIR" status --porcelain)" ]] || fail "$INSTALL_DIR 有未提交修改，未覆盖现有文件。"
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y git python3 openvpn iproute2 ca-certificates curl certbot

# Install sing-box from its official APT repository.
install -d -m 755 /etc/apt/keyrings
curl -fsSL https://sing-box.app/gpg.key -o /etc/apt/keyrings/sagernet.asc
chmod a+r /etc/apt/keyrings/sagernet.asc
cat > /etc/apt/sources.list.d/sagernet.sources <<'EOF'
Types: deb
URIs: https://deb.sagernet.org/
Suites: *
Components: *
Enabled: yes
Signed-By: /etc/apt/keyrings/sagernet.asc
EOF
apt-get update
apt-get install -y sing-box

if [[ -d "$INSTALL_DIR/.git" ]]; then
  git -C "$INSTALL_DIR" pull --ff-only origin main
else
  git clone --depth 1 --branch main "$REPOSITORY_URL" "$INSTALL_DIR"
fi

cd "$INSTALL_DIR"
python3 scripts/vps_preflight.py || fail "VPS 预检未通过。请查看上方结果后处理。"

existing_panel_domain="$(awk -F= '$1 == "EXITWEAVE_PANEL_DOMAIN" {sub(/^[^=]*=/, ""); print; exit}' /etc/exitweave/exitweave.env 2>/dev/null || true)"
if [[ -t 0 ]]; then
  printf '\n可选设置：请输入面板使用的自定义域名。\n'
  if [[ -n "$existing_panel_domain" ]]; then
    printf '当前域名为 %s，直接按回车保留不变；输入新域名则替换。\n' "$existing_panel_domain"
  else
    printf '如果没有域名，直接按回车，安装完成后将使用 VPS 公网 IPv4。\n'
  fi
  read -r -p '面板域名（可留空）：' panel_domain
  # Empty input on a re-run keeps the existing domain, never clears it.
  [[ -n "$panel_domain" ]] || panel_domain="$existing_panel_domain"
else
  panel_domain="$existing_panel_domain"
fi
if [[ -n "$panel_domain" ]]; then
  python3 - "$panel_domain" <<'PY' || fail "面板域名格式无效。请填写类似 panel.example.com 的域名。"
import re
import sys
domain = sys.argv[1].strip().lower().rstrip('.')
if (len(domain) > 253 or '.' not in domain or domain == 'localhost'
        or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part)
                   for part in domain.split('.'))):
    raise SystemExit(1)
PY
fi

install -d -o root -g root -m 700 "$ENV_DIR"
if [[ ! -e "$ENV_FILE" ]]; then
  install -o root -g root -m 600 /dev/null "$ENV_FILE"
fi
# Preserve existing settings on re-run; only fill in what is missing.
mapfile -t runtime_config < <(python3 - "$ENV_FILE" "$panel_domain" <<'PY'
import secrets
import sys
from pathlib import Path

path = Path(sys.argv[1])
lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
values = {}
for line in lines:
    if "=" in line and not line.lstrip().startswith("#"):
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("\"'")
token = values.get("EXITWEAVE_ADMIN_TOKEN", "") or secrets.token_urlsafe(32)
# Fresh install listens dual-stack so the panel is reachable; a re-run
# preserves whatever the operator already chose (incl. loopback-only),
# never silently widening exposure.
host = values.get("EXITWEAVE_UI_HOST", "") or "::"
panel_domain = sys.argv[2].strip().lower().rstrip('.')
updates = {"EXITWEAVE_ADMIN_TOKEN": token, "EXITWEAVE_UI_HOST": host,
           "EXITWEAVE_PANEL_DOMAIN": panel_domain}
seen = set()
result = []
for line in lines:
    key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
    if key in updates:
        if key not in seen:
            result.append(f"{key}={updates[key]}")
            seen.add(key)
    else:
        result.append(line)
for key, value in updates.items():
    if key not in seen:
        result.append(f"{key}={value}")
path.write_text("\n".join(result).rstrip() + "\n", encoding="utf-8")
path.chmod(0o600)
print(token)
print(host)
print(values.get("EXITWEAVE_UI_PORT", "8787"))
print(panel_domain)
PY
)
token="${runtime_config[0]}"
ui_host="${runtime_config[1]}"
ui_port="${runtime_config[2]}"
panel_domain="${runtime_config[3]}"
chown root:root "$ENV_FILE"
chmod 600 "$ENV_FILE"

if [[ -e "$UNIT_FILE" ]] && ! cmp -s deploy/exitweave.service "$UNIT_FILE"; then
  unit_backup="$UNIT_FILE.bak-$(date +%Y%m%d%H%M%S)"
  cp -a "$UNIT_FILE" "$unit_backup"
  printf 'systemd 服务配置已更新，旧配置备份为 %s\n' "$unit_backup"
fi
install -o root -g root -m 644 deploy/exitweave.service "$UNIT_FILE"
systemctl daemon-reload

if systemctl is-active --quiet exitweave; then
  systemctl restart exitweave
else
  systemctl start exitweave
fi
systemctl enable exitweave

install -o root -g root -m 755 scripts/exitweave-info /usr/local/bin/exitweave-info
install -o root -g root -m 755 scripts/exitweave-backup /usr/local/bin/exitweave-backup
install -o root -g root -m 755 scripts/exitweave-uninstall /usr/local/bin/exitweave-uninstall

# Health gate: service active is not enough, the panel must answer.
healthy=0
for _ in $(seq 1 30); do
  # A panel bound to one specific non-loopback address cannot be probed
  # via 127.0.0.1; then service-active is the available signal.
  panel_probe=1
  case "$ui_host" in
    127.0.0.1|localhost|::|0.0.0.0|"") \
      curl -fsS -o /dev/null --max-time 3 "http://127.0.0.1:${ui_port}/" 2>/dev/null || panel_probe=0 ;;
  esac
  if systemctl is-active --quiet exitweave && [[ "$panel_probe" -eq 1 ]]; then
    healthy=1
    break
  fi
  sleep 1
done
[[ "$healthy" -eq 1 ]] || fail "服务已启动但面板健康检查未通过，请查看：journalctl -u exitweave -n 50"

# Refresh in-memory TLS certificates after Certbot renews them.
install -d -m 755 /etc/letsencrypt/renewal-hooks/deploy
cat > /etc/letsencrypt/renewal-hooks/deploy/exitweave-restart <<'EOF'
#!/bin/sh
systemctl restart exitweave.service
EOF
chmod 755 /etc/letsencrypt/renewal-hooks/deploy/exitweave-restart
# Make sure automatic renewal is actually scheduled, not just hooked.
if systemctl list-unit-files certbot.timer >/dev/null 2>&1; then
  systemctl enable --now certbot.timer >/dev/null 2>&1 || \
    printf '警告：certbot.timer 启用失败，证书可能不会自动续期，请手动检查。\n'
fi
if [[ -n "$panel_domain" && -r "/etc/letsencrypt/live/$panel_domain/fullchain.pem" ]]; then
  printf '现有证书到期时间：%s\n' \
    "$(openssl x509 -enddate -noout -in "/etc/letsencrypt/live/$panel_domain/fullchain.pem" 2>/dev/null | cut -d= -f2-)"
fi
systemctl --no-pager --full status exitweave

printf '\n安装完成。服务已设置开机自启，没有连接 VPN 节点。\n'
printf '管理令牌：%s\n' "$token"
printf '请将此令牌保存在安全位置。它不会写入服务日志。\n'
public_ip="$(python3 - <<'PY' || true
import urllib.request
try:
    request = urllib.request.Request("https://api.ipify.org", headers={"User-Agent": "ExitWeave-installer"})
    with urllib.request.urlopen(request, timeout=5) as response:
        print(response.read(128).decode("ascii").strip())
except Exception:
    pass
PY
)"
if [[ -n "$public_ip" ]]; then
  python3 - "$ENV_FILE" "$public_ip" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
value = sys.argv[2]
lines = path.read_text(encoding="utf-8").splitlines()
result = []
replaced = False
for line in lines:
    if line.startswith("EXITWEAVE_PUBLIC_IP="):
        if not replaced:
            result.append(f"EXITWEAVE_PUBLIC_IP={value}")
            replaced = True
    else:
        result.append(line)
if not replaced:
    result.append(f"EXITWEAVE_PUBLIC_IP={value}")
path.write_text("\n".join(result).rstrip() + "\n", encoding="utf-8")
path.chmod(0o600)
PY
fi
if [[ -n "$panel_domain" ]]; then
  printf '管理面板：http://%s:%s/\n' "$panel_domain" "$ui_port"
elif [[ -n "$public_ip" ]]; then
  printf '管理面板：http://%s:%s/\n' "$public_ip" "$ui_port"
else
  printf '管理面板：无法自动识别 VPS 公网 IP，请使用 VPS 公网 IP 访问 http://<VPS公网IP>:%s/\n' "$ui_port"
fi
printf '监听地址：%s:%s\n' "$ui_host" "$ui_port"
printf '忘记管理地址或令牌时，运行：sudo exitweave-info\n'
printf '备份数据与设置：sudo exitweave-backup；卸载：sudo exitweave-uninstall\n'
printf '请在 VPS 服务商防火墙或安全组中允许 TCP %s 入站，并将来源限制为你的公网 IP。\n' "$ui_port"
printf '注意：当前面板使用 HTTP，公网传输没有 TLS 加密。\n'
