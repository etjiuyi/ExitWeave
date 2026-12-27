"""Optional sing-box gateways and client subscription generation."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import ssl
import subprocess
import threading
import time
import uuid
from urllib.parse import quote

from . import config


class ProtocolGateway:
    """Own protocol credentials, sing-box configuration and its process.

    `start` returns a human-readable failure instead of raising, so an unavailable
    optional protocol binary or certificate never disables the existing SOCKS5 exit.
    """

    # Crash-restart backoff (seconds); capped at the last value.
    _RESTART_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0)
    # How long a fresh sing-box must survive before the switch counts as
    # successful; port conflicts etc. exit well within this window.
    _START_GRACE = 0.4

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._process: subprocess.Popen[str] | None = None
        self._domain = ''
        self._credentials: dict[str, str] = {}
        self._log: list[str] = []
        self._error = '尚未设置域名'
        # Desired running state for crash self-heal; None after stop().
        self._desired: dict | None = None
        self._fingerprint = ''
        self._generation = 0
        self._restart_failures = 0
        self._restart_pending = False
        self._started_at = 0.0
        self._certificate_lock = threading.Lock()

    @property
    def settings_path(self) -> Path:
        return config.DATA_DIR / 'protocol-settings.json'

    def settings(self) -> dict[str, str]:
        try:
            data = json.loads(self.settings_path.read_text(encoding='utf-8'))
            domain = data.get('domain', '') if isinstance(data, dict) else ''
        except FileNotFoundError:
            domain = ''
        except (OSError, ValueError):
            raise ValueError('协议设置文件无法读取')
        return {'domain': domain}

    def set_domain(self, domain: str) -> dict[str, str]:
        if not isinstance(domain, str):
            raise ValueError('域名必须是文本')
        domain = domain.strip().lower().rstrip('.')
        if (len(domain) > 253 or '.' not in domain or domain == 'localhost'
                or not all(__import__('re').fullmatch(
                    r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part)
                    for part in domain.split('.'))):
            raise ValueError('请填写有效域名，例如 proxy.example.com')
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.settings_path.with_suffix('.tmp')
        temporary.write_text(json.dumps({'domain': domain}, ensure_ascii=False) + '\n', encoding='utf-8')
        os.chmod(temporary, 0o600)
        temporary.replace(self.settings_path)
        with self._lock:
            self._domain = domain
        return {'domain': domain}

    def certificate_paths(self, domain: str | None = None) -> tuple[Path, Path]:
        domain = domain or self.settings()['domain']
        root = config.LETSENCRYPT_LIVE_DIR / domain
        return root / 'fullchain.pem', root / 'privkey.pem'

    # Warn this many days before expiry; certbot renews at ~30 days left,
    # so still being inside this window means renewal is not happening.
    CERT_WARN_DAYS = 21

    def certificate_status(self, domain: str | None = None) -> dict:
        """Expiry visibility: an expired/unparseable cert is NOT ready.

        Previously mere file existence counted as ready, so a silently
        failed renewal only surfaced when HTTPS/protocol access broke.
        """
        status = {'ready': False, 'expires_at': '', 'days_remaining': None,
                  'expired': False, 'expiring_soon': False, 'error': ''}
        try:
            cert, key = self.certificate_paths(domain)
        except (ValueError, OSError):
            status['error'] = '证书路径无效'
            return status
        if not cert.is_file() or not key.is_file():
            status['error'] = '尚未申请证书'
            return status
        try:
            decoded = ssl._ssl._test_decode_cert(str(cert))
            expires = datetime.strptime(
                decoded['notAfter'], '%b %d %H:%M:%S %Y %Z').replace(
                    tzinfo=timezone.utc)
        except (OSError, ValueError, KeyError, AttributeError):
            status['error'] = '证书文件无法解析，请重新申请证书'
            return status
        remaining = (expires - datetime.now(timezone.utc)).total_seconds()
        status['expires_at'] = expires.isoformat()
        status['days_remaining'] = int(remaining // 86400)
        status['expired'] = remaining <= 0
        status['expiring_soon'] = 0 < remaining <= self.CERT_WARN_DAYS * 86400
        status['ready'] = not status['expired']
        if status['expired']:
            status['error'] = '证书已过期，请重新申请证书'
        elif status['expiring_soon']:
            status['error'] = (f"证书将在 {status['days_remaining']} 天后到期，"
                               '自动续期可能未生效，请检查 certbot 续期')
        return status

    def certificate_ready(self, domain: str | None = None) -> bool:
        return bool(self.certificate_status(domain)['ready'])

    def request_certificate(self) -> dict[str, str]:
        # One certbot at a time: concurrent runs fight over port 80 / locks.
        if not self._certificate_lock.acquire(blocking=False):
            raise RuntimeError('证书正在申请中，请等待完成后再试')
        try:
            return self._request_certificate()
        finally:
            self._certificate_lock.release()

    def _request_certificate(self) -> dict[str, str]:
        domain = self.settings()['domain']
        if not domain:
            raise ValueError('先填写域名并保存')
        if not shutil.which(config.CERTBOT_BIN):
            raise RuntimeError('服务器没有 certbot。请在 VPS 重新运行安装脚本后重试')
        # Standalone HTTP-01 validation needs public TCP/80 to reach this VPS.
        command = [config.CERTBOT_BIN, 'certonly', '--standalone', '--non-interactive',
                   '--agree-tos', '--register-unsafely-without-email',
                   '--keep-until-expiring', '-d', domain]
        try:
            result = subprocess.run(command, check=True, capture_output=True, text=True,
                                    encoding='utf-8', errors='replace', timeout=240)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError('证书申请超时。请检查域名解析和 VPS 的 TCP 80 防火墙规则') from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or '').strip().splitlines()[-1:]
            raise RuntimeError('证书申请失败。请确认域名已指向 VPS，且 TCP 80 可以从公网访问'
                               + (f'（{detail[0][:240]}）' if detail else '')) from exc
        if not self.certificate_ready(domain):
            raise RuntimeError('certbot 已运行，但没有找到证书文件')
        status = self.certificate_status(domain)
        return {'domain': domain, 'message': 'HTTPS 证书已准备好',
                'certificate': status}

    def new_credentials(self) -> dict[str, str]:
        return {'vless_uuid': str(uuid.uuid4()), 'vmess_uuid': str(uuid.uuid4()),
                'trojan_password': secrets.token_urlsafe(24),
                'subscription_token': secrets.token_urlsafe(32)}

    def config_document(self, domain: str, credentials: dict[str, str],
                        slots: list[dict] | None = None) -> dict:
        """One sing-box, legacy ports, one user per slot routed to its tun.

        slots: [{slot, interface, credentials}]; defaults to slot 1 only.
        """
        cert, key = self.certificate_paths(domain)
        tls = {'enabled': True, 'server_name': domain,
               'certificate_path': str(cert), 'key_path': str(key)}
        if not slots:
            slots = [{'slot': 1, 'interface': config.PROXY_INTERFACE,
                      'credentials': credentials}]
        inbounds = []
        for protocol, port, path, field in (
            ('vless', config.VLESS_PORT, '/exitweave-vless', 'vless_uuid'),
            ('vmess', config.VMESS_PORT, '/exitweave-vmess', 'vmess_uuid'),
            ('trojan', config.TROJAN_PORT, '/exitweave-trojan', 'trojan_password'),
        ):
            users = []
            for item in slots:
                cred = item['credentials']
                user = {'name': f"slot{item['slot']}"}
                user['uuid' if field.endswith('uuid') else 'password'] = cred[field]
                users.append(user)
            inbounds.append({'type': protocol, 'tag': protocol, 'listen': '0.0.0.0',
                             'listen_port': port, 'users': users, 'tls': dict(tls),
                             'transport': {'type': 'ws', 'path': path}})
        # DNS must go through the same exit as the traffic: each slot gets
        # a resolver detoured via its own direct outbound (bound to its
        # tun), so queries neither leak to the VPS network nor return CDN
        # answers for the VPS location. The server is an IP literal, so
        # resolving it needs no bootstrap DNS.
        dns_server = config.DNS_SERVERS[0] if config.DNS_SERVERS else '1.1.1.1'
        dns_servers = [{'type': 'udp', 'tag': f"dns-slot{item['slot']}",
                        'server': dns_server,
                        'detour': f"direct-slot{item['slot']}"}
                       for item in slots]
        outbounds = [{'type': 'direct', 'tag': f"direct-slot{item['slot']}",
                      'bind_interface': item['interface'],
                      'domain_resolver': {'server': f"dns-slot{item['slot']}",
                                          'strategy': 'ipv4_only'}}
                     for item in slots]
        rules = [{'auth_user': [f"slot{item['slot']}"],
                  'outbound': f"direct-slot{item['slot']}"} for item in slots]
        return {'log': {'level': 'warn'},
                'dns': {'servers': dns_servers,
                        'final': dns_servers[0]['tag']},
                'inbounds': inbounds, 'outbounds': outbounds,
                'route': {'rules': rules, 'final': outbounds[0]['tag']}}

    def _config_fingerprint(self, domain: str, document: dict) -> str:
        """Identity of a running gateway: config plus certificate files.

        Including cert mtime/size means a renewed certificate (same paths)
        still triggers a restart so sing-box picks up the new cert, while
        an unchanged slot set (e.g. another slot connecting, a tunnel
        reconnecting on the same tun) leaves existing sessions alone.
        """
        cert_state = []
        for path in self.certificate_paths(domain):
            try:
                stat = path.stat()
                cert_state.append([stat.st_mtime_ns, stat.st_size])
            except OSError:
                cert_state.append(None)
        payload = json.dumps({'document': document, 'cert': cert_state},
                             sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()

    @property
    def _config_path(self) -> Path:
        return config.DATA_DIR / 'sing-box.json'

    def _write_candidate(self, document: dict) -> Path:
        candidate = config.DATA_DIR / 'sing-box.candidate.json'
        candidate.write_text(json.dumps(document, indent=2) + '\n', encoding='utf-8')
        os.chmod(candidate, 0o600)
        return candidate

    def _check_config(self, path: Path) -> str:
        """Validate a candidate config; '' when sing-box accepts it."""
        try:
            subprocess.run([config.SING_BOX_BIN, 'check', '-c', str(path)],
                           check=True, capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.CalledProcessError,
                subprocess.TimeoutExpired) as exc:
            details = getattr(exc, 'stderr', '') or getattr(exc, 'stdout', '') or str(exc)
            return 'sing-box 配置校验失败：' + str(details).strip()[-500:]
        return ''

    def _launch(self, path: Path) -> tuple[subprocess.Popen[str] | None, str]:
        try:
            process = subprocess.Popen([config.SING_BOX_BIN, 'run', '-c', str(path)],
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, encoding='utf-8', errors='replace',
                                       bufsize=1)
        except OSError as exc:
            return None, f'sing-box 启动失败：{exc}'
        deadline = time.monotonic() + self._START_GRACE
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            time.sleep(0.02)
        if process.poll() is not None:
            try:
                output, _ = process.communicate(timeout=2)
            except Exception:
                output = ''
            detail = (output or '').strip()[-500:]
            return None, ('sing-box 启动后立即退出'
                          + (f'：{detail}' if detail else f'（退出码 {process.returncode}）'))
        return process, ''

    @staticmethod
    def _stop_process(process: subprocess.Popen[str] | None) -> None:
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)

    def _adopt(self, process: subprocess.Popen[str], desired: dict) -> None:
        """Make `process` the current gateway and watch it for crashes."""
        self._process = process
        self._desired = desired
        self._domain = desired['domain']
        self._credentials = dict(desired['credentials'])
        self._fingerprint = desired['fingerprint']
        self._error = ''
        self._started_at = time.monotonic()
        self._generation += 1
        generation = self._generation
        threading.Thread(target=self._read_output, args=(process,),
                         daemon=True).start()
        threading.Thread(target=self._monitor, args=(process, generation),
                         daemon=True).start()

    def _keep_old_note(self) -> str:
        if self._process is not None and self._process.poll() is None:
            return '（旧协议服务继续运行，未受影响）'
        return ''

    def start(self, domain: str, credentials: dict[str, str],
              slots: list[dict] | None = None) -> str:
        """Validate first, switch second; unchanged config never restarts.

        A failed validation or launch leaves the previously running
        gateway serving existing sessions instead of taking every slot's
        protocols offline.
        """
        with self._lock:
            document = self.config_document(domain, credentials, slots)
            fingerprint = self._config_fingerprint(domain, document)
            if (self._process is not None and self._process.poll() is None
                    and fingerprint == self._fingerprint):
                # Same users/interfaces/cert: connecting another slot or a
                # tunnel reconnect must not drop existing protocol sessions.
                self._domain = domain
                self._credentials = dict(credentials)
                self._error = ''
                return ''
            if not self.certificate_ready(domain):
                self._error = ('先把域名解析到 VPS，再申请 HTTPS 证书'
                               + self._keep_old_note())
                return self._error
            if not shutil.which(config.SING_BOX_BIN):
                self._error = ('服务器未安装 sing-box。请在 VPS 重新运行安装脚本'
                               + self._keep_old_note())
                return self._error
            candidate = self._write_candidate(document)
            error = self._check_config(candidate)
            if error:
                candidate.unlink(missing_ok=True)
                self._error = error + self._keep_old_note()
                return self._error
            desired = {'domain': domain, 'credentials': dict(credentials),
                       'document': document, 'fingerprint': fingerprint}
            old_desired, old_process = self._desired, self._process
            self._process = None
            self._stop_process(old_process)
            candidate.replace(self._config_path)
            os.chmod(self._config_path, 0o600)
            process, error = self._launch(self._config_path)
            if process is not None:
                self._restart_failures = 0
                self._adopt(process, desired)
                return ''
            # New gateway would not stay up: roll back to the old config.
            if old_desired is not None and old_desired['fingerprint'] != fingerprint:
                rollback = self._write_candidate(old_desired['document'])
                rollback.replace(self._config_path)
                os.chmod(self._config_path, 0o600)
                process, _ = self._launch(self._config_path)
                if process is not None:
                    self._adopt(process, old_desired)
                    self._error = error + '（已恢复旧协议服务）'
                    return self._error
            # Nothing running: keep the desired state so the crash
            # self-heal retries (e.g. the port frees up) with backoff.
            self._desired = desired
            self._domain = domain
            self._credentials = dict(credentials)
            self._fingerprint = fingerprint
            self._generation += 1
            self._error = error
            self._schedule_restart_locked(self._generation)
            return self._error

    def _monitor(self, process: subprocess.Popen[str], generation: int) -> None:
        process.wait()
        with self._lock:
            if (generation != self._generation or process is not self._process
                    or self._desired is None):
                return  # intentional stop or superseded by a newer gateway
            self._process = None
            if time.monotonic() - self._started_at > 60:
                self._restart_failures = 0
            self._error = f'sing-box 已退出（退出码 {process.returncode}），正在自动重启'
            self._schedule_restart_locked(generation)

    def _schedule_restart_locked(self, generation: int) -> None:
        if self._restart_pending:
            return
        delay = self._RESTART_DELAYS[min(self._restart_failures,
                                          len(self._RESTART_DELAYS) - 1)]
        self._restart_failures += 1
        self._restart_pending = True
        threading.Thread(target=self._restart_after, args=(delay, generation),
                         daemon=True).start()

    def _restart_after(self, delay: float, generation: int) -> None:
        time.sleep(delay)
        with self._lock:
            self._restart_pending = False
            desired = self._desired
            if (generation != self._generation or desired is None
                    or (self._process is not None
                        and self._process.poll() is None)):
                # A newer start() may have failed while this restart was
                # pending and been unable to schedule its own retry; hand
                # over instead of leaving the desired gateway down.
                if (desired is not None and (self._process is None
                        or self._process.poll() is not None)):
                    self._schedule_restart_locked(self._generation)
                return
            error = ''
            if not self.certificate_ready(desired['domain']):
                error = '先把域名解析到 VPS，再申请 HTTPS 证书'
            elif not shutil.which(config.SING_BOX_BIN):
                error = '服务器未安装 sing-box。请在 VPS 重新运行安装脚本'
            else:
                candidate = self._write_candidate(desired['document'])
                error = self._check_config(candidate)
                if not error:
                    candidate.replace(self._config_path)
                    os.chmod(self._config_path, 0o600)
                    process, error = self._launch(self._config_path)
                    if process is not None:
                        self._adopt(process, desired)
                        return
                else:
                    candidate.unlink(missing_ok=True)
            self._error = error + '（将自动重试）'
            self._schedule_restart_locked(generation)

    def _read_output(self, process: subprocess.Popen[str]) -> None:
        if process.stdout is None:
            return
        for line in process.stdout:
            with self._lock:
                self._log.append(line.rstrip()[:1000])
                self._log = self._log[-30:]

    def stop(self) -> None:
        with self._lock:
            self._generation += 1  # pending self-heal must not resurrect
            self._desired = None
            self._fingerprint = ''
            process, self._process = self._process, None
            self._stop_process(process)

    def status(self) -> dict[str, object]:
        process = self._process
        running = process is not None and process.poll() is None
        domain = self._domain
        if not domain:
            try:
                domain = self.settings()['domain']
            except ValueError:
                domain = ''
        certificate = self.certificate_status(domain) if domain else None
        error = self._error
        if certificate and certificate['error'] and (
                certificate['expired'] or certificate['expiring_soon']):
            error = certificate['error']
        return {'available': bool(running), 'domain': self._domain,
                'error': error, 'log': list(self._log[-10:]),
                'certificate': certificate,
                'restarting': bool(not running and self._desired is not None)}

    def links(self, host: str, socks: dict[str, str] | None = None, label: str = '',
              credentials: dict[str, str] | None = None) -> dict[str, str]:
        name = label.strip() or 'ExitWeave'
        safe_name = quote(name, safe='')
        credentials = credentials or self._credentials
        domain = self._domain
        safe_domain = quote(domain, safe='.-')
        vless_id = credentials['vless_uuid']
        vless = (f"vless://{vless_id}@{safe_domain}:{config.VLESS_PORT}"
                 f"?encryption=none&security=tls&sni={safe_domain}"
                 f"&type=ws&host={safe_domain}&path=%2Fexitweave-vless#{safe_name}-VLESS")
        vmess_data = {'v': '2', 'ps': f'{name}-VMess', 'add': domain,
                      'port': str(config.VMESS_PORT), 'id': credentials['vmess_uuid'],
                      'aid': '0', 'scy': 'auto', 'net': 'ws', 'type': 'none',
                      'host': domain, 'path': '/exitweave-vmess', 'tls': 'tls', 'sni': domain}
        vmess = 'vmess://' + base64.b64encode(json.dumps(vmess_data, separators=(',', ':')).encode()).decode()
        trojan_password = quote(credentials['trojan_password'], safe='')
        trojan = (f"trojan://{trojan_password}@{safe_domain}:{config.TROJAN_PORT}"
                  f"?security=tls&sni={safe_domain}&type=ws&host={safe_domain}"
                  f'&path=%2Fexitweave-trojan#{safe_name}-Trojan')
        links = {'vless': vless, 'vmess': vmess, 'trojan': trojan}
        if socks and socks.get('remote_enabled'):
            user, password = quote(socks['username'], safe=''), quote(socks['password'], safe='')
            port = socks['port']
            links['socks5'] = f"socks5://{user}:{password}@{host}:{port}#{safe_name}-SOCKS5"
        return links

    @staticmethod
    def subscription(links: dict[str, str]) -> str:
        payload = '\n'.join(links.values()).encode('utf-8')
        return base64.b64encode(payload).decode('ascii')


def subscription_from_links(link_list: list[str]) -> str:
    return base64.b64encode('\n'.join(link_list).encode('utf-8')).decode('ascii')


CLIENTS = ('v2ray', 'clash', 'sing-box', 'surge')
PROTOCOLS = ('vless', 'vmess', 'trojan', 'socks5')
_PROTOCOL_LABEL = {'vless': 'VLESS', 'vmess': 'VMess', 'trojan': 'Trojan', 'socks5': 'SOCKS5'}
_PROTOCOL_PORT = {'vless': 'VLESS_PORT', 'vmess': 'VMESS_PORT', 'trojan': 'TROJAN_PORT'}


def _node_name(label: str, protocol: str) -> str:
    # Labels come from node metadata: strip control chars (incl. CR/LF, which
    # would inject whole config sections into line-based formats like Surge).
    clean = re.sub(r'[\x00-\x1f\x7f]+', ' ', str(label or ''))
    clean = re.sub(r'\s+', ' ', clean).strip(' []') or 'ExitWeave'
    return f"{clean}-{_PROTOCOL_LABEL[protocol]}"


def _unique_names(entries: list[dict], protocol: str) -> list[str]:
    # Duplicate names make Clash/sing-box/Surge reject the whole import.
    names, seen = [], {}
    for entry in entries:
        base = _node_name(entry['label'], protocol)
        count = seen.get(base, 0) + 1
        seen[base] = count
        names.append(base if count == 1 else f'{base} {count}')
    return names


def _ws_path(protocol: str) -> str:
    return f'/exitweave-{protocol}'


def clash_subscription(domain: str, protocol: str, entries: list[dict]) -> str:
    """Mihomo/Clash YAML: one protocol, one proxy per connected slot."""
    def q(value: object) -> str:
        return json.dumps(str(value), ensure_ascii=False)
    lines = ['proxies:']
    names = _unique_names(entries, protocol)
    for entry, name in zip(entries, names):
        cred, socks = entry['credentials'], entry['socks']
        lines.append(f'  - name: {q(name)}')
        if protocol == 'socks5':
            lines += ['    type: socks5', f'    server: {q(domain)}',
                      f"    port: {int(socks['port'])}",
                      f"    username: {q(socks['username'])}",
                      f"    password: {q(socks['password'])}", '    udp: false']
            continue
        lines += [f'    type: {protocol}', f'    server: {q(domain)}',
                  f"    port: {getattr(config, _PROTOCOL_PORT[protocol])}"]
        if protocol == 'vless':
            lines.append(f"    uuid: {q(cred['vless_uuid'])}")
        elif protocol == 'vmess':
            lines += [f"    uuid: {q(cred['vmess_uuid'])}", '    alterId: 0',
                      '    cipher: auto']
        else:
            lines.append(f"    password: {q(cred['trojan_password'])}")
        lines += ['    network: ws', '    tls: true', f'    servername: {q(domain)}',
                  '    ws-opts:', f'      path: {q(_ws_path(protocol))}',
                  '      headers:', f'        Host: {q(domain)}']
    lines += ['proxy-groups:', '  - name: ExitWeave', '    type: select', '    proxies:']
    lines += [f'      - {q(name)}' for name in names]
    lines += ['rules:', '  - MATCH,ExitWeave', '']
    return '\n'.join(lines)


def singbox_subscription(domain: str, protocol: str, entries: list[dict]) -> str:
    """sing-box JSON profile: one protocol, one outbound per connected slot."""
    outbounds = []
    tags = _unique_names(entries, protocol)
    for entry, name in zip(entries, tags):
        cred, socks = entry['credentials'], entry['socks']
        if protocol == 'socks5':
            outbounds.append({'type': 'socks', 'tag': name, 'server': domain,
                              'server_port': int(socks['port']), 'version': '5',
                              'username': socks['username'], 'password': socks['password']})
            continue
        node: dict = {'type': protocol, 'tag': name, 'server': domain,
                      'server_port': getattr(config, _PROTOCOL_PORT[protocol]),
                      'tls': {'enabled': True, 'server_name': domain},
                      'transport': {'type': 'ws', 'path': _ws_path(protocol),
                                    'headers': {'Host': domain}}}
        if protocol == 'vless':
            node['uuid'] = cred['vless_uuid']
        elif protocol == 'vmess':
            node.update(uuid=cred['vmess_uuid'], security='auto', alter_id=0)
        else:
            node['password'] = cred['trojan_password']
        outbounds.append(node)
    document = {
        'log': {'level': 'warn'},
        'inbounds': [{'type': 'mixed', 'tag': 'mixed-in',
                      'listen': '127.0.0.1', 'listen_port': 2080}],
        'outbounds': outbounds + [
            {'type': 'selector', 'tag': 'ExitWeave', 'outbounds': tags,
             'default': tags[0] if tags else 'direct'},
            {'type': 'direct', 'tag': 'direct'}],
        'route': {'final': 'ExitWeave'},
    }
    return json.dumps(document, ensure_ascii=False, indent=2) + '\n'


def surge_subscription(domain: str, protocol: str, entries: list[dict]) -> str:
    """Surge profile: one protocol, one proxy per connected slot."""
    lines = ['[General]', 'loglevel = notify', '', '[Proxy]']
    # Surge is line/field delimited: '=' or ',' in a name would corrupt it.
    names = [n.replace(',', ' ').replace('=', ' ') for n in _unique_names(entries, protocol)]
    seen: dict[str, int] = {}
    for i, n in enumerate(names):
        count = seen.get(n, 0) + 1
        seen[n] = count
        if count > 1:
            names[i] = f'{n} {count}'
    for entry, name in zip(entries, names):
        cred, socks = entry['credentials'], entry['socks']
        if protocol == 'socks5':
            lines.append(f"{name} = socks5, {domain}, {int(socks['port'])}, "
                         f"{socks['username']}, {socks['password']}")
            continue
        port = getattr(config, _PROTOCOL_PORT[protocol])
        common = (f'tls=true, sni={domain}, ws=true, ws-path={_ws_path(protocol)}, '
                  f'ws-headers=Host:{domain}')
        if protocol == 'vless':
            lines.append(f"{name} = vless, {domain}, {port}, "
                         f"username={cred['vless_uuid']}, {common}")
        elif protocol == 'vmess':
            lines.append(f"{name} = vmess, {domain}, {port}, "
                         f"username={cred['vmess_uuid']}, vmess-aead=true, {common}")
        else:
            lines.append(f"{name} = trojan, {domain}, {port}, "
                         f"password={cred['trojan_password']}, {common}")
    lines += ['', '[Proxy Group]', 'ExitWeave = select, ' + ', '.join(names),
              '', '[Rule]', 'FINAL,ExitWeave', '']
    return '\n'.join(lines)


def client_subscription(client: str, domain: str, protocol: str,
                        entries: list[dict]) -> str:
    if client == 'clash':
        return clash_subscription(domain, protocol, entries)
    if client == 'sing-box':
        return singbox_subscription(domain, protocol, entries)
    if client == 'surge':
        return surge_subscription(domain, protocol, entries)
    raise ValueError(f'unknown subscription client: {client}')
