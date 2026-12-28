"""ExitWeave 状态协调器：最多 10 个出口槽位并行。

每槽位独立 OpenVPN 隧道（tun 设备）+ 独立 SOCKS5 端口；协议网关为单个
sing-box，槽位 1 沿用 20000/20001-20003，其余槽位 SOCKS5 用 21002-21010，
VLESS/VMess/Trojan 同端口多用户、按 auth_user 路由到各槽位 tun。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

from . import config, nodes
from .socks import Socks5Server
from .proxy_settings import ProxySettings
from .tunnel import TunnelManager
from .update import UpdateManager
from .protocols import CLIENTS, PROTOCOLS, ProtocolGateway, client_subscription, subscription_from_links



class _Slot:
    """One exit slot: its own tunnel, SOCKS5 listener and exit record."""
    def __init__(self, index: int) -> None:
        self.index = index
        self.interface = config.slot_interface(index)
        self.socks_port = config.slot_socks_port(index)
        self.tunnel = TunnelManager(self.interface)
        self.socks: Socks5Server | None = None
        self.exit: dict[str, Any] | None = None
        self.egress_failures = 0
        self.egress_probe_at = 0.0
        # Watchdog recovery state (S3/S4): when the tunnel entered
        # 'connecting', and a pending auto-recovery after a failed
        # restore so a transient outage is not permanent.
        self.connecting_since: float | None = None
        self.recovery_node: dict[str, Any] | None = None
        self.recovery_at = 0.0
        self.recovery_failures = 0
        self.protocol_generation: int | None = None
        # Per-slot serialization: one slot connecting/recovering must
        # not block connect/disconnect/watchdog work on other slots.
        self.lock = threading.RLock()
        # Intent generation: bumped by disconnect/disable/settings
        # changes so queued tasks from before cannot revive an exit.
        self.generation = 0
        # Persisted user intent: node this slot should be connected to
        # across service restarts; '' means manually disconnected.
        self.desired_node_id = ''
        self.settings: dict[str, Any] = ExitWeaveManager._default_slot_settings()


class ExitWeaveManager:
    @staticmethod
    def _default_slot_settings() -> dict[str, Any]:
        return {'mode': 'auto', 'force_country': '', 'fixed_node_id': '',
                'ip_type': 'all', 'residential_only': bool(config.RESIDENTIAL_ONLY)}

    @classmethod
    def _clean_slot_settings(cls, data: Any) -> dict[str, Any]:
        data = data if isinstance(data, dict) else {}
        settings = cls._default_slot_settings()
        if data.get('mode') in ('auto', 'favorites', 'fixed_ip', 'fixed_region'):
            settings['mode'] = data['mode']
        if data.get('ip_type') in ('all', 'residential', 'hosting'):
            settings['ip_type'] = data['ip_type']
        settings['force_country'] = str(data.get('force_country') or '')
        settings['fixed_node_id'] = str(data.get('fixed_node_id') or '')
        if isinstance(data.get('residential_only'), bool):
            settings['residential_only'] = data['residential_only']
        return settings

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.proxy_settings = ProxySettings(config.DATA_DIR / 'proxy-settings.json')
        self.slots = [_Slot(i) for i in range(1, config.MAX_SLOTS + 1)]
        self._favorite_node_ids: list[str] = []
        self.enabled_slots = self._load_slot_state()
        self._deleted_node_ids = nodes.load_deleted_node_ids()
        self.nodes: list[dict[str, Any]] = [n for n in nodes.load_node_pool() if n.get('id') not in self._deleted_node_ids]
        self.refreshing = False
        self.last_refresh: float | None = None
        self.source = ""
        self.error = ""
        self.events: list[dict[str, str]] = []
        self.updater = UpdateManager()
        self.protocols = ProtocolGateway()
        self.subscription_server: Any = None
        self._stop = threading.Event()
        self._classifier: threading.Thread | None = None
        self._classify_pending = False
        self._protocol_retry_at = 0.0
        # Per-slot protocol/SOCKS identity persists across switches,
        # disconnects and restarts so client configs keep working.
        self._slot_credentials: dict[int, dict[str, str]] = {}
        self._load_persistent_credentials()
        self._connection_task: dict[str, Any] = {'state': 'idle', 'running': False}
        self._connection_requests: dict[str, dict[str, Any]] = {}
        self._connection_queue: list[dict[str, Any]] = []
        self._connection_worker: threading.Thread | None = None
        self._connection_workers: dict[int, threading.Thread] = {}
        # node_id -> slot index for connected/connecting exits, so the
        # same node can never end up serving two slots at once.
        self._node_claims: dict[str, int] = {}
        self._restore_delay = 2.0
        self._restore_attempts = 3
        self._fallback_limit = 5
        self._egress_probe_interval = 15.0
        self._egress_fail_threshold = 2
        # A tunnel stuck in SIGUSR1 reconnect ('connecting') longer
        # than this is treated as dead and replaced from standby.
        self._connecting_timeout = 60.0
        self._recovery_backoff = (30.0, 60.0, 120.0, 300.0)
        self._test_results: dict[str, dict[str, Any]] = {}
        self._testing_node_id: str | None = None
        self._standby_by_slot: dict[int, list[str]] = {i: [] for i in range(1, config.MAX_SLOTS + 1)}
        self._standby_at: dict[str, float] = {}
        self._standby_failed_at: dict[str, float] = {}
        self._standby_probing = False
        self._standby_target = 3  # per enabled slot, matching that slot's settings
        self._standby_ttl = 1800.0
        self._load_standby()
        self._clear_access_file()


    # --- slot accessors; slot 1 aliases keep the legacy single-exit API ---
    def _slot(self, index: int | None = None) -> _Slot:
        index = 1 if index is None else int(index)
        if not 1 <= index <= config.MAX_SLOTS:
            raise ValueError(f'槽位必须为 1-{config.MAX_SLOTS}')
        return self.slots[index - 1]

    @property
    def tunnel(self) -> TunnelManager:
        return self.slots[0].tunnel

    @tunnel.setter
    def tunnel(self, value: TunnelManager) -> None:
        self.slots[0].tunnel = value

    @property
    def exit(self) -> dict[str, Any] | None:
        return self.slots[0].exit

    @exit.setter
    def exit(self, value: dict[str, Any] | None) -> None:
        self.slots[0].exit = value

    @property
    def socks(self) -> Socks5Server | None:
        return self.slots[0].socks

    @socks.setter
    def socks(self, value: Socks5Server | None) -> None:
        self.slots[0].socks = value

    @property
    def _protocol_generation(self) -> int | None:
        return self.slots[0].protocol_generation

    @_protocol_generation.setter
    def _protocol_generation(self, value: int | None) -> None:
        self.slots[0].protocol_generation = value

    @property
    def residential_only(self) -> bool:
        return bool(self.slots[0].settings.get('residential_only'))

    @residential_only.setter
    def residential_only(self, value: bool) -> None:
        self.slots[0].settings['residential_only'] = bool(value)

    @property
    def routing(self) -> dict[str, Any]:
        # Legacy global view = slot 1 settings + shared favorites.
        return {**self.slots[0].settings, 'favorite_node_ids': list(self._favorite_node_ids)}

    @routing.setter
    def routing(self, value: dict[str, Any]) -> None:
        self.slots[0].settings = self._clean_slot_settings(value)
        self._favorite_node_ids = [str(x) for x in value.get('favorite_node_ids', []) if x]

    @property
    def _standby_ids(self) -> list[str]:
        seen: list[str] = []
        for index in range(1, self.enabled_slots + 1):
            for node_id in self._standby_by_slot.get(index, []):
                if node_id not in seen:
                    seen.append(node_id)
        return seen

    @_standby_ids.setter
    def _standby_ids(self, value: list[str]) -> None:
        self._standby_by_slot[1] = list(value)

    def _slot_settings(self, slot: _Slot | int | None = None) -> dict[str, Any]:
        if slot is None:
            return self.slots[0].settings
        return (slot if isinstance(slot, _Slot) else self._slot(slot)).settings

    @property
    def _retained_protocol_credentials(self) -> dict[str, str] | None:
        return self._slot_credentials.get(1)

    @_retained_protocol_credentials.setter
    def _retained_protocol_credentials(self, value: dict[str, str] | None) -> None:
        if value:
            self._slot_credentials[1] = dict(value)
        else:
            self._slot_credentials.pop(1, None)

    def _connected_slots(self) -> list[_Slot]:
        return [s for s in self.slots[:self.enabled_slots] if s.exit]

    def _first_exit(self) -> dict[str, Any] | None:
        connected = self._connected_slots()
        return connected[0].exit if connected else None

    def _resolve_slot(self, slot: int | None) -> _Slot:
        if slot is not None:
            chosen = self._slot(slot)
            if chosen.index > self.enabled_slots:
                raise ValueError(f'槽位 {chosen.index} 未启用，请先在面板增加启用槽位数')
            return chosen
        for candidate in self.slots[:self.enabled_slots]:
            if not candidate.exit:
                return candidate
        return self.slots[0]

    @contextmanager
    def _all_slot_locks(self):
        """Global operations (proxy/domain/cert/credentials) take every
        slot lock in index order; per-slot work takes only its own."""
        acquired = []
        try:
            for slot in self.slots:
                slot.lock.acquire()
                acquired.append(slot)
            yield
        finally:
            for slot in reversed(acquired):
                slot.lock.release()

    def _claim_node(self, node_id: str, slot: _Slot) -> None:
        with self.lock:
            owner = self._node_claims.get(str(node_id))
            if owner is None:
                owner = next((s.index for s in self.slots
                              if s.exit and str(s.exit.get('node_id')) == str(node_id)), None)
            if owner is None:
                owner = next((t.get('slot') for t in self._connection_requests.values()
                              if t.get('running') and t.get('node_id') == str(node_id)), None)
            if owner is not None and owner != slot.index:
                raise ValueError('该出口已在其他槽位连接或连接中')
            self._node_claims[str(node_id)] = slot.index

    def _release_node_claims(self, slot: _Slot, keep: str | None = None) -> None:
        with self.lock:
            for node_id, owner in list(self._node_claims.items()):
                if owner == slot.index and node_id != keep:
                    del self._node_claims[node_id]

    def _cancel_slot_tasks(self, slot: _Slot) -> None:
        """Invalidate queued/running connection intent for a slot."""
        with self.lock:
            slot.generation += 1
            for task in self._connection_requests.values():
                if task.get('running') and task.get('slot') == slot.index:
                    task['cancelled'] = True
                    if task.get('state') == 'queued':
                        task.update(state='cancelled', running=False,
                                    message='连接任务已取消')

    # --- enabled slot count (persisted) ---
    def _slots_file(self):
        return config.DATA_DIR / 'slots.json'

    def _load_slot_state(self) -> int:
        try:
            data = json.loads(self._slots_file().read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        raw_settings = data.get('slot_settings')
        if isinstance(raw_settings, dict) and raw_settings:
            for raw_index, entry in raw_settings.items():
                try:
                    index = int(raw_index)
                except (TypeError, ValueError):
                    continue
                if 1 <= index <= config.MAX_SLOTS:
                    self.slots[index - 1].settings = self._clean_slot_settings(entry)
        else:
            # Migration: legacy global routing.json becomes slot 1 settings;
            # other slots keep defaults. Favorites stay shared/global.
            legacy = self._load_routing()
            self.slots[0].settings = self._clean_slot_settings(legacy)
            self._favorite_node_ids = legacy.get('favorite_node_ids', [])
        if not self._favorite_node_ids:
            self._favorite_node_ids = self._load_routing().get('favorite_node_ids', [])
        raw_desired = data.get('desired_nodes')
        if isinstance(raw_desired, dict):
            for raw_index, node_id in raw_desired.items():
                try:
                    index = int(raw_index)
                except (TypeError, ValueError):
                    continue
                if 1 <= index <= config.MAX_SLOTS and isinstance(node_id, str):
                    self.slots[index - 1].desired_node_id = node_id
        try:
            value = int(data.get('enabled_slots', 1))
        except Exception:
            value = 1
        return max(1, min(config.MAX_SLOTS, value))

    def _save_slot_state(self) -> None:
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            payload = {'enabled_slots': self.enabled_slots,
                       'slot_settings': {str(s.index): dict(s.settings) for s in self.slots},
                       'desired_nodes': {str(s.index): s.desired_node_id
                                         for s in self.slots if s.desired_node_id}}
            tmp = self._slots_file().with_suffix(f'.{threading.get_ident()}.tmp')
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            tmp.replace(self._slots_file())
        except OSError:
            pass

    def set_enabled_slots(self, count: int) -> dict[str, Any]:
        count = int(count)
        if not 1 <= count <= config.MAX_SLOTS:
            raise ValueError(f'启用槽位数必须为 1-{config.MAX_SLOTS}')
        # 先落目标数量再断开多余槽位：状态快照立刻确认新数量，
        # 面板 pending 随即清除，不等慢速断开/协议重启。只锁被
        # 禁用的槽位，不阻塞其他槽位的连接/断开。
        with self.lock:
            self.enabled_slots = count
            self._save_slot_state()
        for slot in self.slots[count:]:
            self._cancel_slot_tasks(slot)
            with slot.lock:
                slot.desired_node_id = ''
                if slot.exit or slot.recovery_node:
                    self._disconnect_slot(slot, cancel_recovery=True)
        self._save_slot_state()
        self._event(f'启用槽位数已设为 {count}')
        if self._connected_slots():
            self._start_protocols_safely()
        return {'enabled_slots': count, 'max_slots': config.MAX_SLOTS}

    @property
    def _access_file(self):
        return config.DATA_DIR / 'active-access.json'

    @property
    def _credentials_file(self):
        return config.DATA_DIR / 'protocol-credentials.json'

    _CREDENTIAL_KEYS = ('vless_uuid', 'vmess_uuid', 'trojan_password',
                        'subscription_token', 'socks_username', 'socks_password')

    def _load_persistent_credentials(self) -> None:
        try:
            data = json.loads(self._credentials_file.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        # Legacy file: top-level keys are slot 1. New file adds "slots".
        if all(data.get(key) for key in self._CREDENTIAL_KEYS):
            self._slot_credentials[1] = {key: data[key] for key in self._CREDENTIAL_KEYS}
        for raw_index, entry in (data.get('slots') or {}).items():
            try:
                index = int(raw_index)
            except (TypeError, ValueError):
                continue
            if 1 <= index <= config.MAX_SLOTS and isinstance(entry, dict) and \
                    all(entry.get(key) for key in self._CREDENTIAL_KEYS):
                self._slot_credentials[index] = {key: entry[key] for key in self._CREDENTIAL_KEYS}

    def _save_persistent_credentials(self) -> None:
        if not self._slot_credentials:
            return
        payload: dict[str, Any] = {'slots': {str(i): dict(c) for i, c in
                                             sorted(self._slot_credentials.items())}}
        if 1 in self._slot_credentials:
            payload.update(self._slot_credentials[1])  # legacy top-level = slot 1
        try:
            self._credentials_file.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._credentials_file.with_suffix(f'.{threading.get_ident()}.tmp')
            temporary.write_text(json.dumps(payload) + '\n', encoding='utf-8')
            os.chmod(temporary, 0o600)
            os.replace(temporary, self._credentials_file)
        except OSError:
            pass

    def _ensure_slot_credentials(self, slot: _Slot) -> dict[str, str]:
        with self.lock:
            return self._ensure_slot_credentials_locked(slot)

    def _ensure_slot_credentials_locked(self, slot: _Slot) -> dict[str, str]:
        if slot.exit and all(slot.exit.get(k) for k in
                             ('vless_uuid', 'vmess_uuid', 'trojan_password', 'subscription_token')):
            credentials = {k: slot.exit[k] for k in
                           ('vless_uuid', 'vmess_uuid', 'trojan_password', 'subscription_token')}
            credentials['socks_username'] = slot.exit.get('username') or 'ew-slot'
            credentials['socks_password'] = slot.exit.get('password') or secrets.token_urlsafe(18)
            self._slot_credentials[slot.index] = credentials
            self._save_persistent_credentials()
            return credentials
        retained = self._slot_credentials.get(slot.index)
        if retained:
            return retained
        credentials = {**self.protocols.new_credentials(),
                       'socks_username': "ew" + secrets.token_urlsafe(6).replace("-", "a").replace("_", "b")[:8],
                       'socks_password': secrets.token_urlsafe(18)}
        # One subscription token for the whole panel (slot 1's).
        if 1 in self._slot_credentials:
            credentials['subscription_token'] = self._slot_credentials[1]['subscription_token']
        self._slot_credentials[slot.index] = credentials
        self._save_persistent_credentials()
        return credentials

    def _clear_access_file(self) -> None:
        try:
            self._access_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _write_access_file(self, exit_data: dict[str, Any] | None = None) -> None:
        connected = self._connected_slots()
        if not connected:
            self._clear_access_file()
            return
        domain = self.protocols.status().get('domain', '')
        slot_payloads = []
        for slot in connected:
            data = slot.exit or {}
            entry = {
                'slot': slot.index, 'interface': slot.interface,
                'proxy_host': data.get('proxy_host', '127.0.0.1'),
                'proxy_port': data.get('port'),
                'username': data.get('username'), 'password': data.get('password'),
                'vless_uuid': data.get('vless_uuid'), 'vmess_uuid': data.get('vmess_uuid'),
                'trojan_password': data.get('trojan_password'),
                'subscription_token': data.get('subscription_token'), 'domain': domain,
            }
            if self.protocols.status().get('available') and domain:
                socks = {'remote_enabled': bool(data.get('remote_enabled')),
                         'username': data.get('username', ''),
                         'password': data.get('password', ''),
                         'port': str(data.get('port', ''))}
                entry['protocol_links'] = self.protocols.links(
                    domain, socks, self._node_label(data),
                    credentials=self._slot_credentials.get(slot.index))
            slot_payloads.append(entry)
        first = slot_payloads[0]
        payload = {**first, 'slots': slot_payloads}
        if domain:
            base = (f"https://{domain}:{config.SUBSCRIPTION_PORT}/sub/"
                    f"{first.get('subscription_token', '')}")
            payload['subscription_url'] = base + '/vless'
            remote_enabled = bool(
                self.proxy_settings.snapshot()['remote_enabled'])
            payload['subscription_urls'] = {
                kind: base + '/' + kind for kind in PROTOCOLS
                if remote_enabled or kind != 'socks5'}
            payload['subscription_clients'] = self._subscription_clients(
                base, remote_enabled)
        self._access_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._access_file.with_suffix(f'.{threading.get_ident()}.tmp')
        temporary.write_text(json.dumps(payload, ensure_ascii=False) + '\n', encoding='utf-8')
        os.chmod(temporary, 0o600)
        os.replace(temporary, self._access_file)

    def _event(self, message: str) -> None:
        with self.lock:
            self.events.insert(0, {"time": time.strftime("%H:%M:%S"), "message": message})
            del self.events[50:]

    def start(self) -> None:
        self._refresh_subscription_safely()
        threading.Thread(target=self.refresh, daemon=True).start()
        threading.Thread(target=self._refresh_loop, daemon=True).start()
        threading.Thread(target=self._tunnel_loop, daemon=True).start()
        threading.Thread(target=self._standby_loop, daemon=True).start()
        threading.Thread(target=self._restore_desired_slots, daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        self.disconnect(_manual=False)

    def _restore_desired_slots(self) -> None:
        """Reconnect slots that were connected before a restart.

        Manual disconnect clears desired_node_id, so only slots the
        user left connected come back. Failures hand over to the
        watchdog recovery (standby first, backoff retries).
        """
        # Give the initial node refresh a chance to repopulate the pool.
        for _ in range(60):
            if self._stop.is_set():
                return
            with self.lock:
                missing = [s for s in self.slots[:self.enabled_slots]
                           if s.desired_node_id and not s.exit
                           and not any(n.get('id') == s.desired_node_id
                                       for n in self.nodes)]
            if not missing:
                break
            self._stop.wait(1)
        for slot in list(self.slots[:self.enabled_slots]):
            if self._stop.is_set():
                return
            node_id = slot.desired_node_id
            if not node_id or slot.exit:
                continue
            with self.lock:
                node = next((dict(n) for n in self.nodes
                             if n.get('id') == node_id), None)
            if node is None:
                self._event(f'槽位 {slot.index} 上次出口节点已不在节点池，等待自动恢复')
                # Placeholder lets watchdog recovery pick a standby.
                node = {'id': node_id, 'hostname': node_id}
                with slot.lock:
                    if slot.desired_node_id == node_id and not slot.exit:
                        self._schedule_recovery(slot, node)
                continue
            self._event(f'槽位 {slot.index} 服务重启后自动恢复连接 {node.get("hostname")}')
            with slot.lock:
                if slot.desired_node_id != node_id or slot.exit:
                    continue
                try:
                    self._connect(node_id, node=node, slot=slot)
                except Exception as exc:
                    self._event(f'槽位 {slot.index} 自动恢复原出口失败：{exc}')
                    if slot.desired_node_id == node_id:
                        self._schedule_recovery(slot, node)

    def _refresh_loop(self) -> None:
        while not self._stop.wait(max(60, config.FETCH_INTERVAL)):
            self.refresh()

    def _tunnel_loop(self) -> None:
        while not self._stop.wait(1):
            try:
                self._check_tunnel()
            except Exception as exc:
                self._event(f'隧道恢复检查失败：{exc}')
                # Filesystem or status failures must not kill the watchdog
                # or produce a new event every second.
                self._stop.wait(5)

    def _check_tunnel(self) -> None:
        # Per-slot locks only: a slot busy connecting/recovering is
        # skipped this round instead of stalling every other slot's
        # watchdog probe and manual connect/disconnect.
        if self._stop.is_set():
            return
        for slot in list(self.slots[:self.enabled_slots]):
            if self._stop.is_set():
                return
            if not slot.lock.acquire(blocking=False):
                continue
            try:
                self._check_slot(slot)
            finally:
                slot.lock.release()

    def _schedule_recovery(self, slot: _Slot, node: dict[str, Any]) -> None:
        slot.recovery_node = dict(node)
        delay = self._recovery_backoff[min(
            slot.recovery_failures, len(self._recovery_backoff) - 1)]
        slot.recovery_failures += 1
        slot.recovery_at = time.monotonic() + delay
        self._event(f'槽位 {slot.index} 自动恢复失败，{int(delay)} 秒后后台重试')

    def _recover_slot(self, slot: _Slot, node: dict[str, Any],
                      reason: str) -> None:
        """Watchdog takeover: standby first, never under the state lock
        (a restore can take minutes; snapshot/panel must stay live)."""
        self._event(f'槽位 {slot.index} {reason}，正在自动用预备出口顶替')
        self._disconnect_slot(slot)
        restored, note = self._restore_exit(slot, node, '',
                                            standby_first=True)
        self._event(f'槽位 {slot.index} 自动顶替结果' + note)
        if restored:
            slot.recovery_node = None
            slot.recovery_failures = 0
        elif not self._stop.is_set():
            self._schedule_recovery(slot, node)

    def _check_slot(self, slot: _Slot) -> None:
        now = time.monotonic()
        with self.lock:
            has_exit = bool(slot.exit)
            recovery_node = slot.recovery_node
            recovery_due = bool(recovery_node) and now >= slot.recovery_at
        if not has_exit:
            # A failed restore used to clear the exit and the watchdog
            # never looked at the slot again. Retry with backoff until
            # a standby/fallback connects or the user disconnects.
            if recovery_due and recovery_node and not self._stop.is_set():
                self._recover_slot(slot, recovery_node, '后台重试恢复')
            return
        current = slot.tunnel.status()
        status = current['status']
        with self.lock:
            if slot.exit:
                slot.exit['status'] = status
        if status == 'down':
            node = slot.tunnel.active_node()
            slot.connecting_since = None
            if node and not self._stop.is_set():
                self._recover_slot(slot, node, '隧道已断开')
            else:
                self._disconnect_slot(slot)
            return
        if status == 'connecting':
            # OpenVPN alive but stuck in a SIGUSR1 reconnect loop used
            # to sit in 'connecting' forever; cap it and take over.
            if slot.connecting_since is None:
                slot.connecting_since = now
            elif now - slot.connecting_since >= self._connecting_timeout:
                node = slot.tunnel.active_node()
                slot.connecting_since = None
                if node and not self._stop.is_set():
                    self._recover_slot(
                        slot, node,
                        f'隧道重连超过 {int(self._connecting_timeout)} 秒未恢复')
                else:
                    self._disconnect_slot(slot)
            return
        slot.connecting_since = None
        # OpenVPN can stay alive while forwarding silently dies (503).
        if now >= slot.egress_probe_at:
            slot.egress_probe_at = now + self._egress_probe_interval
            if slot.tunnel.egress_ok():
                slot.egress_failures = 0
            else:
                slot.egress_failures += 1
                self._event(f'槽位 {slot.index} 隧道出站探测失败（{slot.egress_failures}/{self._egress_fail_threshold}）')
                if slot.egress_failures >= self._egress_fail_threshold:
                    slot.egress_failures = 0
                    node = slot.tunnel.active_node()
                    if node and not self._stop.is_set():
                        self._recover_slot(slot, node, '出站已无响应')
                    return
        with self.lock:
            if not slot.exit:
                return
            current = slot.tunnel.status()
            if current['status'] != 'up':
                return
            generation = current.get('generation', 0)
            if generation == slot.protocol_generation:
                return
            if time.monotonic() < self._protocol_retry_at:
                return
        if not self._safe_protocol_settings().get('domain'):
            return
        self._event(f'检测到槽位 {slot.index} OpenVPN 重连完成，正在恢复协议服务（保留原凭据）')
        error = self._start_protocols_safely()
        self._protocol_retry_at = time.monotonic() + 5
        if not error:
            slot.protocol_generation = generation
        with self.lock:
            if slot.exit:
                slot.exit['protocol_error'] = error
            self._write_access_file()
        self._event('协议服务恢复失败，将重试：' + error if error else
                    '协议服务已恢复，原协议配置和订阅令牌保持不变')

    def refresh(self) -> None:
        with self.lock:
            if self.refreshing:
                return
            self.refreshing = True
        try:
            found = [n for n in nodes.fetch_candidates() if n.get('id') not in self._deleted_node_ids]
            with self.lock:
                if found:
                    # 累积多轮刷新结果（24 小时），扩大国家覆盖
                    self.nodes = nodes.merge_node_pool(self.nodes, found)
                    nodes.save_node_pool(self.nodes)
                    pool = self.nodes
                    self.last_refresh = time.time()
                    self.source = "公开节点源"
                    self.error = ""
                    self._event(f"本次加载 {len(found)} 个节点，节点池共 {len(pool)} 个，正在识别出口类型")
                else:
                    self.error = "节点源暂不可用，保留现有列表"
                    pool = []
            if pool:
                self._start_classify()
        except Exception as exc:
            with self.lock:
                self.error = f"节点刷新失败：{exc}"
        finally:
            with self.lock:
                self.refreshing = False

    def _start_classify(self) -> None:
        """分类单飞：已有分类线程在跑时只记待重跑，不堆积线程重复打供应商。"""
        with self.lock:
            if self._classifier is not None and self._classifier.is_alive():
                self._classify_pending = True
                return
            self._classifier = threading.Thread(target=self._classify, daemon=True)
            self._classifier.start()

    def _classify(self) -> None:
        while True:
            with self.lock:
                self._classify_pending = False
                target = self.nodes
            try:
                nodes.enrich_ip_info(target)
                nodes.save_node_pool(self.nodes)  # 中文地点/分类落盘，重启不回英文
                with self.lock:
                    if target is self.nodes and not self._classify_pending:
                        self._event("出口 IP 类型识别完成")
            except Exception as exc:
                self._event(f"IP 类型识别遇到问题：{exc}")
            with self.lock:
                if not self._classify_pending:
                    return

    def _find_node(self, node_id: str) -> dict[str, Any]:
        with self.lock:
            for item in self.nodes:
                if item.get("id") == node_id:
                    return item
        raise ValueError("找不到该节点，请先刷新节点列表")

    # A test verdict is only trustworthy briefly; VPNGate nodes die
    # without notice. Expired results revert the button to 测试 instead
    # of showing a stale ✓ 可用 that then fails to connect.
    _test_result_ttl = 600.0

    def _prune_caches(self) -> None:
        """Bound long-lived dicts so months of uptime cannot grow them.

        Test verdicts expire after their TTL anyway; standby failure
        marks only matter for the 300s cooldown; standby timestamps
        only for nodes still on standby. Caller holds self.lock.
        """
        now = time.time()
        self._test_results = {
            k: v for k, v in self._test_results.items()
            if now - float(v.get('at') or 0) < self._test_result_ttl}
        if len(self._test_results) > 512:
            for key in list(self._test_results)[:-512]:
                del self._test_results[key]
        self._standby_failed_at = {
            k: v for k, v in self._standby_failed_at.items()
            if now - v < 3600}
        standby_ids = set(self._standby_ids)
        self._standby_at = {k: v for k, v in self._standby_at.items()
                            if k in standby_ids}

    def _record_test_result(self, node_id: str, available: bool,
                            message: str) -> None:
        with self.lock:
            self._prune_caches()
            self._test_results[node_id] = {
                "available": available, "message": message,
                "at": time.time()}

    def test_node(self, node_id: str) -> dict[str, Any]:
        # Async: result arrives via snapshot polling. Probe devices are
        # pooled (tun90-99), so a manual test runs even while standby
        # probing is in flight; previously it was silently dropped then
        # and the button spun until the standby round finished.
        node = self._find_node(node_id)
        with self.lock:
            if self._testing_node_id:
                return {"node_id": self._testing_node_id, "testing": True}
            self._testing_node_id = node_id
        def run() -> None:
            try:
                probe = self.tunnel.probe_node(node)
                result = {"available": probe["ok"], "message": probe["message"]}
            except Exception as exc:
                result = {"available": False, "message": f"测试失败：{exc}"}
            self._record_test_result(node_id, result["available"],
                                     result["message"])
            with self.lock:
                self._testing_node_id = None
            self._event(f"测试节点 {node.get('hostname') or node_id}：{result['message']}")
        threading.Thread(target=run, daemon=True).start()
        return {"node_id": node_id, "testing": True}



    def _standby_file(self):
        return config.DATA_DIR / 'standby.json'

    def _load_standby(self) -> None:
        try:
            data = json.loads(self._standby_file().read_text(encoding='utf-8'))
        except Exception:
            return
        by_slot = data.get('by_slot')
        if isinstance(by_slot, dict):
            for raw_index, ids in by_slot.items():
                try:
                    index = int(raw_index)
                except (TypeError, ValueError):
                    continue
                if 1 <= index <= config.MAX_SLOTS and isinstance(ids, list):
                    self._standby_by_slot[index] = [str(i) for i in ids][:self._standby_target]
        elif isinstance(data.get('ids'), list):  # legacy shared pool -> slot 1
            self._standby_by_slot[1] = [str(i) for i in data['ids']][:self._standby_target]
        self._standby_at = {str(k): float(v) for k, v in (data.get('at') or {}).items()
                            if isinstance(v, (int, float))}
        # A standby node belongs to exactly one slot; older files may
        # list the same node for several slots (shared counting).
        seen: set[str] = set()
        for index in sorted(self._standby_by_slot):
            unique = []
            for node_id in self._standby_by_slot[index]:
                if node_id not in seen:
                    seen.add(node_id); unique.append(node_id)
            self._standby_by_slot[index] = unique

    def _save_standby(self) -> None:
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = self._standby_file().with_suffix(f'.{threading.get_ident()}.tmp')
            tmp.write_text(json.dumps({
                'by_slot': {str(i): list(ids) for i, ids in self._standby_by_slot.items()},
                'ids': self._standby_ids, 'at': self._standby_at}), encoding='utf-8')
            tmp.replace(self._standby_file())
        except Exception:
            pass

    def _standby_ok(self, node: dict[str, Any], slot: _Slot | int | None = None) -> bool:
        if not node.get('config'):
            return False
        if any(s.exit and str(s.exit.get('node_id')) == str(node.get('id')) for s in self.slots):
            return False
        with self.lock:
            if str(node.get('id')) in self._node_claims:
                return False
        slots = [slot if isinstance(slot, _Slot) else self._slot(slot)] if slot is not None \
            else list(self.slots[:self.enabled_slots])
        return any(self._slot_allows(node, item) for item in slots)

    def _slot_allows(self, node: dict[str, Any], slot: _Slot) -> bool:
        if not self._routing_allows(node, slot):
            return False
        if slot.settings.get('residential_only') and not (
                node.get('ip_type') == 'residential' and node.get('risk_level') != 'high'):
            return False
        return True

    def _standby_loop(self) -> None:
        while not self._stop.wait(5):
            try:
                self._maintain_standby()
            except Exception as exc:
                self._event(f'预备节点维护失败：{exc}')

    def _maintain_standby(self) -> None:
        """Keep 3 pre-tested standby nodes per enabled slot, each matching
        that slot's own routing/residential settings."""
        now = time.time()
        with self.lock:
            by_id = {str(n.get('id')): n for n in self.nodes}
            claimed: set[str] = set()
            for slot in self.slots:
                kept = []
                for i in self._standby_by_slot.get(slot.index, []):
                    # Exclusive per slot: the same node must not count
                    # as standby for several slots, or simultaneous
                    # failures find fewer real standbys than shown.
                    if i in claimed:
                        continue
                    if i in by_id and self._standby_ok(by_id[i], slot) \
                            and now - self._standby_at.get(i, 0) < self._standby_ttl:
                        claimed.add(i); kept.append(i)
                self._standby_by_slot[slot.index] = kept
            # Manual tests use their own pooled probe device; standby
            # probing no longer blocks or is blocked by them.
            enabled = list(self.slots[:self.enabled_slots])
            needy = [slot for slot in enabled
                     if len(self._standby_by_slot[slot.index]) < self._standby_target]
            retest: dict[str, Any] | None = None
            if not needy:
                # All full: retest the oldest standby before it expires.
                oldest_id, oldest_at = None, None
                for slot in enabled:
                    for node_id in self._standby_by_slot[slot.index]:
                        at = self._standby_at.get(node_id, 0)
                        if oldest_at is None or at < oldest_at:
                            oldest_id, oldest_at = node_id, at
                if oldest_id is None or now - (oldest_at or 0) < self._standby_ttl * 0.8:
                    return
                retest = dict(by_id[oldest_id])
                candidates = [retest]
            else:
                taken = {i for ids in self._standby_by_slot.values() for i in ids}
                def _needed(n):
                    # Exclusive: a node already standby for one slot
                    # cannot also fill another slot's standby count.
                    return str(n.get('id')) not in taken and any(
                        self._standby_ok(n, slot) for slot in needy)
                candidates = [dict(n) for n in self.nodes
                              if _needed(n)
                              and now - self._standby_failed_at.get(str(n.get('id')), 0) > 300]
                candidates.sort(key=lambda n: n.get('ping') if isinstance(n.get('ping'), (int, float)) and n.get('ping') else 10**9)
            self._standby_probing = True
        try:
            needed_total = sum(self._standby_target - len(self._standby_by_slot[slot.index])
                                 for slot in self.slots[:self.enabled_slots]
                                 if len(self._standby_by_slot[slot.index]) < self._standby_target)
            # Few eligible candidates: test every one, keep however many pass.
            limit = len(candidates) if len(candidates) <= needed_total else max(25, needed_total)
            queue = candidates[:limit]
            # Probe up to 3 candidates in parallel (pooled tun devices);
            # serial probing made standby refill and manual tests crawl.
            while queue and not self._stop.is_set():
                with self.lock:
                    needy_now = [slot for slot in self.slots[:self.enabled_slots]
                                 if len(self._standby_by_slot[slot.index]) < self._standby_target]
                if not needy_now and retest is None:
                    break
                needed_now = sum(self._standby_target - len(self._standby_by_slot[slot.index])
                                   for slot in needy_now) or 1
                batch, queue = queue[:min(5, needed_now)], queue[min(5, needed_now):]
                def _probe(candidate):
                    try:
                        return bool(self.tunnel.probe_node(candidate).get('ok'))
                    except Exception:
                        return False
                if len(batch) == 1:
                    results = [_probe(batch[0])]
                else:
                    with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                        results = list(pool.map(_probe, batch))
                for candidate, ok in zip(batch, results):
                    with self.lock:
                        cid = str(candidate['id'])
                        if ok:
                            self._standby_at[cid] = time.time()
                            self._test_results[cid] = {
                                "available": True, "at": time.time(),
                                "message": "预备节点，隧道与出口 IP 验证正常"}
                            # Assign to exactly one needy slot (the one
                            # with fewest standbys), never shared.
                            owners = [slot for slot in self.slots[:self.enabled_slots]
                                      if len(self._standby_by_slot[slot.index]) < self._standby_target
                                      and self._standby_ok(candidate, slot)
                                      and not any(cid in ids for ids in self._standby_by_slot.values())]
                            if owners:
                                slot = min(owners, key=lambda item: len(self._standby_by_slot[item.index]))
                                ids = self._standby_by_slot[slot.index]
                                ids.append(cid)
                                self._event(f"槽位 {slot.index} 预备节点就绪：{candidate.get('hostname') or cid}（{len(ids)}/{self._standby_target}）")
                        else:
                            self._standby_failed_at[cid] = time.time()
                            self._test_results[cid] = {
                                "available": False, "at": time.time(),
                                "message": "预备探测未通过"}
                            for ids in self._standby_by_slot.values():
                                if cid in ids:
                                    ids.remove(cid)
                        self._save_standby()
                if retest is not None:
                    break
        finally:
            with self.lock:
                self._standby_probing = False

    def add_node(self, name: str, country: str, config_text: str) -> dict[str, Any]:
        config_text = (config_text or '').strip()
        if not config_text or len(config_text) > 200_000:
            raise ValueError('请粘贴 OpenVPN 配置内容')
        # Accept base64-encoded config as copied from VPNGate API too.
        if 'remote ' not in config_text:
            decoded = nodes.decode_config(config_text)
            if 'remote ' in decoded:
                config_text = decoded
        host, port, proto = nodes.parse_remote(config_text)
        if not host or not port:
            # Plain IP / hostname copied from VPNGate site: look it up in the
            # live VPNGate list and import its full config automatically.
            term = config_text.split()[0].strip().strip(',')
            # aimili-style address: domain/IP with optional :port, IPv6 [..]:port
            addr, addr_port = term, 0
            m = re.match(r'^\[(.+)\](?::(\d+))?$', term)
            if m:
                addr, addr_port = m.group(1), int(m.group(2) or 0)
            elif term.count(':') == 1:
                a, _, pp = term.partition(':')
                if pp.isdigit():
                    addr, addr_port = a, int(pp)
            short = addr.split('.')[0] if addr.endswith('.opengw.net') else addr
            pool_match = [n for n in self.nodes if short in (n.get('ip'), n.get('hostname'))]
            for cand in (pool_match or ([] if addr_port else nodes.fetch_candidates())):
                if short in (cand.get('ip'), cand.get('hostname'), cand.get('remote_host')) or addr in (cand.get('ip'), cand.get('hostname')):
                    cand['manual'] = True  # 用户手动添加，豁免节点池 TTL
                    with self.lock:
                        self._deleted_node_ids.discard(cand['id'])
                        nodes.save_deleted_node_ids(self._deleted_node_ids)
                        self.nodes = nodes.merge_node_pool(self.nodes, [cand])
                        nodes.save_node_pool(self.nodes)
                        pool = self.nodes
                    self._event(f"手动添加节点 {cand.get('hostname')}（{cand.get('ip')}）")
                    self._start_classify()
                    return {'node_id': cand['id'], 'node_pool_size': len(pool)}
            if addr_port:
                # Not in official list: probe TCP, build config from a template
                # node's generic SoftEther CA/cert, swapping remote/proto.
                proto = 'udp'
                try:
                    with socket.create_connection((addr, addr_port), timeout=2):
                        proto = 'tcp'
                except OSError:
                    pass
                # Never template from a manual node: its config may carry
                # a private key/cert that must not be copied to a new
                # node. Public-list configs share the generic SoftEther
                # CA/cert, which is what address import relies on.
                template = next((n.get('config','') for n in self.nodes
                                 if n.get('config') and not n.get('manual')), '')
                if not template:
                    raise ValueError('暂无配置模板，请先刷新节点')
                cfg = re.sub(r'(?m)^proto\s+\w+', f'proto {proto}', template)
                cfg = re.sub(r'(?m)^remote\s+\S+\s+\d+', f'remote {addr} {addr_port}', cfg)
                return self.add_node(name or short, country, cfg)
            raise ValueError('找不到这个节点：opengw 域名可省略端口，其他地址请带端口，如 1.2.3.4:1194')
        hostname = (name or '').strip() or host
        node = {
            'id': f"manual_{host}_{port}_{proto}", 'hostname': hostname,
            'ip': host, 'remote_host': host, 'remote_port': port, 'proto': proto,
            'score': 0, 'ping': 0, 'speed': 0, 'num_vpn_sessions': 0,
            'uptime': 0, 'total_users': 0, 'total_traffic': 0, 'log_type': '',
            'operator': '手动添加', 'message': '',
            'country': (country or '').strip(), 'country_short': '',
            'config': config_text, 'ip_type': 'unknown', 'ip_type_reason': 'not_checked',
            'ip_type_confidence': 'low', 'ip_type_sources': [],
            'is_proxy': False, 'is_vpn': False, 'is_tor': False,
            'is_datacenter': False, 'is_mobile': False, 'is_hosting': False,
            'risk_score': None, 'company_type': '', 'abuse_type': '',
            'risk_level': 'unknown', 'risk_reasons': [], 'manual': True,
        }
        with self.lock:
            self._deleted_node_ids.discard(node['id'])
            nodes.save_deleted_node_ids(self._deleted_node_ids)
            self.nodes = nodes.merge_node_pool(self.nodes, [node])
            nodes.save_node_pool(self.nodes)
            pool = self.nodes
        self._event(f"手动添加节点 {hostname}（{host}:{port}/{proto}）")
        self._start_classify()
        return {'node_id': node['id'], 'node_pool_size': len(pool)}

    def delete_node(self, node_id: str) -> dict[str, Any]:
        with self.lock:
            if any(s.exit and s.exit.get('node_id') == node_id for s in self.slots):
                raise ValueError('当前连接的节点不能删除，请先断开或切换')
            before = len(self.nodes)
            self.nodes = [n for n in self.nodes if n.get('id') != node_id]
            self._deleted_node_ids.add(node_id)
            nodes.save_deleted_node_ids(self._deleted_node_ids)
            nodes.save_node_pool(self.nodes)
            self._test_results.pop(node_id, None)
        self._event(f'已删除节点 {node_id}')
        return {'node_id': node_id, 'deleted': before != len(self.nodes), 'node_pool_size': len(self.nodes)}

    def classify_one(self, node_id: str) -> dict[str, Any]:
        # Public view only: the full node carries its OpenVPN config,
        # including any manual node's private key, which must never
        # be sent to the browser.
        return self._public_node(self._classify_node(node_id))

    def _classify_node(self, node_id: str) -> dict[str, Any]:
        node = self._find_node(node_id)
        nodes.enrich_ip_info([node])
        return node

    def connect(self, node_id: str, slot: int | None = None) -> dict[str, Any]:
        chosen = self._resolve_slot(slot)
        with chosen.lock:
            if chosen.index > self.enabled_slots:
                raise ValueError(f'槽位 {chosen.index} 未启用，请先在面板增加启用槽位数')
            return self._connect(node_id, slot=chosen)

    def queue_connection(self, node_id: str, request_id: str,
                         slot: int | None = None) -> dict[str, Any]:
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise ValueError('连接请求编号必须为 1 到 128 个字符')
        with self.lock:
            previous = self._connection_requests.get(request_id)
            if previous:
                if previous['node_id'] != node_id or (slot is not None and previous.get('slot') != slot):
                    raise ValueError('连接请求编号已用于其他节点')
                return dict(previous)
            if self._stop.is_set():
                raise ValueError('服务正在停止')
            node = self._find_node(node_id)
            if any(item.exit and str(item.exit.get('node_id')) == node_id
                   and (slot is None or item.index != slot) for item in self.slots):
                raise ValueError('该出口已在其他槽位连接')
            claim_owner = self._node_claims.get(node_id)
            if claim_owner is not None and (slot is None or claim_owner != slot):
                raise ValueError('该出口已在其他槽位连接或连接中')
            if any(t.get('running') and t.get('node_id') == node_id
                   and (slot is None or t.get('slot') != slot)
                   for t in self._connection_requests.values()):
                raise ValueError('该出口已在其他槽位排队连接')
            if slot is not None:
                chosen = self._resolve_slot(slot)
                if not self._slot_allows(node, chosen):
                    raise ValueError(f'槽位 {chosen.index} 的设置不允许连接该节点')
            else:
                targeted = {t.get('slot') for t in self._connection_requests.values()
                            if t.get('running')}
                empty = [item for item in self.slots[:self.enabled_slots]
                         if not item.exit and item.index not in targeted]
                chosen = next((item for item in empty if self._slot_allows(node, item)),
                              empty[0] if empty else self.slots[0])
                if not self._slot_allows(node, chosen):
                    raise ValueError('当前槽位设置不允许连接该节点')
            task = {'id': request_id, 'node_id': node_id, 'slot': chosen.index,
                    'generation': chosen.generation, 'cancelled': False,
                    'state': 'queued', 'running': True, 'restored': False,
                    'message': f'连接任务已接收（槽位 {chosen.index}）'}
            self._connection_task = task
            self._connection_requests[request_id] = task
            self._connection_queue.append(task)
            while len(self._connection_requests) > 64:
                del self._connection_requests[next(iter(self._connection_requests))]
            self._event(f'连接任务 {request_id} 已接收，槽位 {chosen.index}，目标 {node_id}')
            return dict(task)

    def start_connection(self, request_id: str) -> None:
        # Called after the HTTP response is flushed, including a lost
        # response. One worker per slot: tasks for a slot run in order,
        # but a slow connect on one slot no longer queues every other
        # slot behind it.
        with self.lock:
            task = self._connection_requests.get(request_id)
            slot_index = int(task.get('slot', 1)) if task else 1
            worker = self._connection_workers.get(slot_index)
            if worker and worker.is_alive():
                return
            worker = threading.Thread(target=self._connection_loop,
                                      args=(slot_index,), daemon=True)
            self._connection_workers[slot_index] = worker
            self._connection_worker = worker
            worker.start()

    def _connection_loop(self, slot_index: int = 1) -> None:
        while True:
            with self.lock:
                task = next((t for t in self._connection_queue
                             if t['state'] == 'queued'
                             and int(t.get('slot', 1)) == slot_index), None)
                if task is None:
                    self._connection_queue = [t for t in self._connection_queue if t['running']]
                    # Deregister under the same lock start_connection
                    # checks, so a task queued as this worker exits is
                    # never stranded without a worker.
                    if self._connection_workers.get(slot_index) is threading.current_thread():
                        del self._connection_workers[slot_index]
                    return
                task.update(state='connecting', message='正在连接新出口，网络可能暂时中断')
                self._connection_task = task
            self._run_connection(task)

    def _run_connection(self, task: dict[str, Any]) -> None:
        slot = self._slot(task.get('slot', 1))
        with slot.lock:
            def stale() -> bool:
                return (self._stop.is_set() or task.get('cancelled')
                        or task.get('generation') != slot.generation
                        or slot.index > self.enabled_slots)
            with self.lock:
                if stale() or not task['running']:
                    task.update(state='cancelled', running=False, message='连接任务已取消')
                    return
                previous_node = slot.tunnel.active_node() if slot.exit else None
            try:
                self._connect(task['node_id'], slot=slot)
            except Exception as exc:
                if stale():
                    # Disconnect/disable/settings change landed while
                    # connecting: do not restore or revive anything.
                    self._disconnect_slot(slot, cancel_recovery=True)
                    with self.lock:
                        task.update(state='cancelled', running=False,
                                    message='连接任务已取消')
                    return
                message = f'槽位 {slot.index} 连接新出口失败：{exc}'
                restored = False
                with self.lock:
                    previous_still_active = bool(previous_node and slot.exit and
                                                 slot.exit.get('node_id') == previous_node['id'])
                if previous_node and not previous_still_active and not self._stop.is_set():
                    with self.lock:
                        task.update(state='restoring', message=message + '，正在恢复原出口')
                    self._event(task['message'])
                    restored, restore_note = self._restore_exit(slot, previous_node, task['node_id'])
                    message += restore_note
                if stale():
                    self._disconnect_slot(slot, cancel_recovery=True)
                    with self.lock:
                        task.update(state='cancelled', running=False,
                                    message='连接任务已取消')
                    return
                with self.lock:
                    task.update(state='failed', running=False, restored=restored, message=message)
                self._event(message)
            else:
                if stale():
                    self._disconnect_slot(slot, cancel_recovery=True)
                    with self.lock:
                        task.update(state='cancelled', running=False,
                                    message='连接任务已取消')
                    return
                message = f'槽位 {slot.index} 出口连接完成，原协议凭据和订阅令牌保持不变'
                if slot.exit and slot.exit.get('protocol_error'):
                    message = '隧道已连接，但协议服务尚未就绪：' + slot.exit['protocol_error']
                with self.lock:
                    task.update(state='succeeded', running=False, message=message)
                self._event(message)

    # --- routing settings (aimili-style proxy settings) ---
    def _routing_file(self):
        return config.DATA_DIR / 'routing.json'

    def _load_routing(self) -> dict[str, Any]:
        try:
            data = json.loads(self._routing_file().read_text(encoding='utf-8'))
        except Exception:
            data = {}
        return {
            'mode': data.get('mode') if data.get('mode') in ('auto','favorites','fixed_ip','fixed_region') else 'auto',
            'force_country': str(data.get('force_country') or ''),
            'fixed_node_id': str(data.get('fixed_node_id') or ''),
            'favorite_node_ids': [str(x) for x in data.get('favorite_node_ids', []) if x],
            'ip_type': data.get('ip_type') if data.get('ip_type') in ('all','residential','hosting') else 'all',
        }

    def _save_routing(self) -> None:
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = self._routing_file().with_suffix(f'.{threading.get_ident()}.tmp')
            tmp.write_text(json.dumps(self.routing, ensure_ascii=False), encoding='utf-8')  # slot1+favorites
            tmp.replace(self._routing_file())
        except Exception:
            pass

    def _routing_allows(self, node: dict[str, Any], slot: _Slot | int | None = None) -> bool:
        settings = self._slot_settings(slot)
        ip_type = settings.get('ip_type', 'all')
        if ip_type == 'residential' and not (node.get('ip_type') in ('residential','mobile') and node.get('ip_type_confidence') in ('medium','high')):
            return False
        if ip_type == 'hosting' and node.get('ip_type') != 'hosting':
            return False
        mode = settings.get('mode', 'auto')
        if mode == 'favorites':
            return str(node.get('id')) in self._favorite_node_ids
        if mode == 'fixed_region' and settings.get('force_country'):
            return str(node.get('country_short') or '').upper() == settings['force_country'].upper() or node.get('country') == settings['force_country']
        if mode == 'fixed_ip' and settings.get('fixed_node_id'):
            return str(node.get('id')) == settings['fixed_node_id']
        return True

    def set_routing(self, mode: str, force_country: str = '', ip_type: str = 'all',
                    slot: int | None = None,
                    residential_only: bool | None = None) -> dict[str, Any]:
        if mode not in ('auto','favorites','fixed_ip','fixed_region'):
            raise ValueError('无效的路由模式')
        if mode == 'fixed_region' and not force_country:
            raise ValueError('请选择要锁定的国家')
        target = self._slot(slot)
        if target.index > self.enabled_slots:
            raise ValueError(f'槽位 {target.index} 未启用')
        if mode == 'fixed_ip' and not (target.exit and target.exit.get('node_id')):
            raise ValueError('启用固定 IP 前，请先在该槽位连接一个要锁定的节点')
        with self.lock:
            target.settings['mode'] = mode
            target.settings['ip_type'] = ip_type if ip_type in ('all','residential','hosting') else 'all'
            target.settings['force_country'] = force_country if mode == 'fixed_region' else ''
            if mode == 'fixed_ip':
                target.settings['fixed_node_id'] = str(target.exit['node_id'])
            if residential_only is not None:
                target.settings['residential_only'] = bool(residential_only)
            self._save_slot_state()
            self._save_routing()
        self._event(f'槽位 {target.index} 路由模式已更新：{mode}')
        # Queued tasks were validated against the old settings.
        self._cancel_slot_tasks(target)
        with target.lock:
            if target.exit:
                try:
                    node = self._find_node(str(target.exit['node_id']))
                except Exception:
                    node = target.exit
                if not self._slot_allows(node, target):
                    self._disconnect_slot(target, cancel_recovery=True)
                    self._event(f'槽位 {target.index} 出口不符合该槽新设置，已断开')
        return {**target.settings, 'slot': target.index,
                'favorite_node_ids': list(self._favorite_node_ids)}

    def toggle_favorite(self, node_id: str) -> dict[str, Any]:
        with self.lock:
            favs = self._favorite_node_ids
            if node_id in favs:
                favs.remove(node_id)
            else:
                favs.append(node_id)
            self._save_routing()
            return {'favorite_node_ids': list(favs)}

    def _fallback_candidates(self, slot: _Slot, exclude_ids: set[str],
                             standby_only: bool = False) -> list[dict[str, Any]]:
        used = {str(s.exit.get('node_id')) for s in self.slots if s.exit}
        with self.lock:
            used |= {node_id for node_id, owner in self._node_claims.items()
                     if owner != slot.index}
            # Another slot's standby is reserved for that slot.
            used |= {i for index, ids in self._standby_by_slot.items()
                     if index != slot.index for i in ids}
        standby = list(self._standby_by_slot.get(slot.index, []))
        with self.lock:
            candidates = [dict(n) for n in self.nodes
                          if str(n.get('id')) not in exclude_ids
                          and str(n.get('id')) not in used
                          and n.get('config')
                          and self._slot_allows(n, slot)
                          and (not standby_only
                               or str(n.get('id')) in standby)]
        candidates.sort(key=lambda n: (
            0 if str(n.get('id')) in standby else 1,
            standby.index(str(n.get('id'))) if str(n.get('id')) in standby else 0,
            n.get('ping') if isinstance(n.get('ping'), (int, float)) else 10**9))
        return candidates

    def _try_candidates(self, slot: _Slot, candidates: list[dict[str, Any]],
                        limit: int) -> tuple[bool, str, Exception | None]:
        last_error: Exception | None = None
        for candidate in candidates[:limit]:
            if self._stop.is_set():
                break
            try:
                self._connect(str(candidate['id']), node=candidate, slot=slot)
                return True, (f"；已由预备/备用出口 "
                              f"{candidate.get('hostname') or candidate['id']} "
                              f"顶替槽位 {slot.index}"), None
            except Exception as exc:
                last_error = exc
                self._event(f"槽位 {slot.index} 备用出口 {candidate.get('hostname') or candidate['id']} 连接失败：{exc}")
        return False, '', last_error

    def _restore_exit(self, slot: _Slot, previous_node: dict[str, Any],
                      failed_node_id: str,
                      standby_first: bool = False) -> tuple[bool, str]:
        """Restore a slot exit.

        Manual switch failure: retry the previous exit, then fall back
        (standby first among fallbacks).  Watchdog takeover
        (standby_first): the previous exit just died, so pre-tested
        standby exits go first and the dead node is only retried once
        afterwards, instead of burning 3 attempts on it while the
        network is down."""
        last_error: Exception | None = None
        exclude = {str(failed_node_id), str(previous_node.get('id'))}
        if standby_first:
            ok, note, last_error = self._try_candidates(
                slot, self._fallback_candidates(slot, exclude,
                                                standby_only=True),
                self._fallback_limit)
            if ok:
                return True, note
            attempts = 1 if self._slot_allows(previous_node, slot) else 0
        else:
            attempts = self._restore_attempts if self._slot_allows(previous_node, slot) else 0
        for attempt in range(1, attempts + 1):
            if self._stop.is_set():
                break
            try:
                self._connect(str(previous_node['id']), node=previous_node, slot=slot)
                note = '；已重新连接原出口'
                if attempt > 1:
                    note += f'（第 {attempt} 次尝试）'
                if slot.exit and slot.exit.get('protocol_error'):
                    note += '，但协议服务尚未就绪：' + slot.exit['protocol_error']
                return True, note
            except Exception as exc:
                last_error = exc
                self._event(f'槽位 {slot.index} 恢复原出口第 {attempt} 次失败：{exc}')
                if attempt < attempts:
                    self._stop.wait(self._restore_delay)
        ok, note, error = self._try_candidates(
            slot, self._fallback_candidates(slot, exclude),
            self._fallback_limit)
        if ok:
            return True, note
        return False, f'；恢复原出口也失败：{error or last_error}'

    def _connect(self, node_id: str, node: dict[str, Any] | None = None,
                 slot: _Slot | None = None) -> dict[str, Any]:
        slot = slot or self.slots[0]
        node = node if node is not None else self._classify_node(node_id)
        if slot.settings.get('residential_only') and node.get("ip_type") != "residential":
            raise ValueError(f"槽位 {slot.index} 已开启仅家宽筛选，该节点类型不符合条件")
        if slot.settings.get('residential_only') and node.get("risk_level") == "high":
            raise ValueError("该家宽节点风险过高，已被仅家宽筛选排除")
        if not self._routing_allows(node, slot):
            raise ValueError(f"槽位 {slot.index} 的路由模式不允许连接该节点")
        if slot.index > self.enabled_slots:
            raise ValueError(f'槽位 {slot.index} 未启用，请先在面板增加启用槽位数')
        # Claim before tearing down the old exit, so a node already
        # connected/connecting on another slot fails without damage.
        self._claim_node(node_id, slot)
        self._disconnect_slot(slot, keep_claim=str(node_id))
        hostname = str(node.get("hostname") or node_id)
        self._event(f"槽位 {slot.index} 正在连接 {hostname}")
        try:
            slot.tunnel.connect(node)
            credentials = self._ensure_slot_credentials(slot)
            proxy = self.proxy_settings.snapshot()
            socks = Socks5Server(slot.socks_port, credentials['socks_username'],
                                 credentials['socks_password'],
                                 tunnel_ready=lambda s=slot: s.tunnel.status()["status"] == "up",
                                 host=proxy['listen_host'],
                                 allowed_sources=['127.0.0.0/8', *proxy['allowed_sources']],
                                 restrict_sources=proxy['restrict_sources'],
                                 outbound_interface=slot.interface)
            socks.start()
        except Exception as exc:
            self._release_node_claims(slot)
            slot.tunnel.disconnect()
            if not self._connected_slots():
                self.protocols.stop()
            # A failed formal connect overrides any earlier ✓ 可用.
            self._record_test_result(node_id, False, f"连接失败：{exc}")
            self._event(f"槽位 {slot.index} 连接 {hostname} 失败：{exc}")
            raise
        with self.lock:
            slot.socks = socks
            slot.exit = {
                "id": secrets.token_hex(8), "slot": slot.index,
                "interface": slot.interface, "node_id": node_id,
                "hostname": node.get("hostname"), "port": slot.socks_port,
                "username": credentials['socks_username'],
                "password": credentials['socks_password'], "status": "up",
                **{key: credentials[key] for key in
                   ('vless_uuid', 'vmess_uuid', 'trojan_password', 'subscription_token')},
                'proxy_host': proxy['public_host'] if proxy['remote_enabled'] else '127.0.0.1',
                'remote_enabled': proxy['remote_enabled'],
                "ip": node.get("ip"), "country": node.get("country", ""),
                "country_short": node.get("country_short", ""), "location": node.get("location", ""),
                "ip_type": node.get("ip_type", "unknown"),
                "ip_type_reason": node.get("ip_type_reason", ""),
                "ip_type_confidence": node.get("ip_type_confidence", "low"),
                "ip_type_sources": node.get("ip_type_sources", []),
                "risk_level": node.get("risk_level", "unknown"),
                "risk_reasons": node.get("risk_reasons", []),
                "num_vpn_sessions": node.get("num_vpn_sessions", 0),
                "total_users": node.get("total_users", 0),
            }
        generation = slot.tunnel.status().get('generation', 0)
        protocol_error = self._start_protocols_safely()
        if not protocol_error:
            slot.protocol_generation = generation
        self._protocol_retry_at = time.monotonic() + 5
        slot.egress_failures = 0
        slot.egress_probe_at = time.monotonic() + self._egress_probe_interval
        slot.connecting_since = None
        slot.recovery_node = None
        slot.recovery_failures = 0
        if protocol_error:
            self._event(f'槽位 {slot.index} OpenVPN 已连接，但协议服务未就绪：{protocol_error}')
        with self.lock:
            if slot.exit:
                slot.exit['protocol_error'] = protocol_error
            self._write_access_file()
        slot.desired_node_id = str(node_id)
        self._save_slot_state()
        self._record_test_result(node_id, True, "已连接，隧道与出口 IP 验证正常")
        self._event(f"槽位 {slot.index} 已连接 {node.get('hostname')}，SOCKS5 监听 {proxy['listen_host']}:{slot.socks_port}")
        return self._public_exit(slot.exit) or {}

    def disconnect(self, slot: int | None = None, _manual: bool = True) -> None:
        """Disconnect one slot, or every slot when slot is None (legacy).

        Intent is cancelled before taking the slot lock, so a queued
        task can never revive the exit after disconnect, and a task
        already connecting notices the generation change and tears
        itself down. Only the target slot(s) are locked.
        """
        targets = self.slots[:self.enabled_slots] if slot is None else [self._slot(slot)]
        for target in targets:
            self._cancel_slot_tasks(target)
        for target in targets:
            with target.lock:
                # Manual disconnect must not auto-reconnect, including
                # after a service restart.
                if _manual:
                    target.desired_node_id = ''
                self._disconnect_slot(target, cancel_recovery=True)
        if _manual:
            self._save_slot_state()

    def _disconnect_slot(self, slot: _Slot,
                         cancel_recovery: bool = False,
                         keep_claim: str | None = None) -> None:
        self._release_node_claims(slot, keep=keep_claim)
        slot.protocol_generation = None
        slot.connecting_since = None
        if cancel_recovery:
            slot.recovery_node = None
            slot.recovery_failures = 0
        with self.lock:
            socks, slot.socks = slot.socks, None
            had_exit = slot.exit is not None or slot.tunnel.active_node() is not None
            slot.exit = None
        if socks:
            socks.stop()
        slot.tunnel.disconnect()
        if not self._connected_slots():
            self.protocols.stop()
        with self.lock:
            self._write_access_file()
        if had_exit:
            self._event(f"槽位 {slot.index} 已断开出口")

    # Legacy name kept for internal callers/tests.
    def _disconnect(self, preserve_credentials: bool = False, slot: _Slot | None = None) -> None:
        self._disconnect_slot(slot or self.slots[0])

    def _refresh_subscription_safely(self) -> None:
        if not self.subscription_server:
            return
        try:
            self.subscription_server.refresh()
        except Exception as exc:
            self._event(f'订阅 HTTPS 服务暂不可用：{exc}')

    def _protocol_slot_specs(self) -> list[dict[str, Any]]:
        return [{'slot': s.index, 'interface': s.interface,
                 'credentials': self._ensure_slot_credentials(s)} for s in self.slots[:self.enabled_slots]]

    def _start_protocols_safely(self) -> str:
        """(Re)start the single sing-box with all 10 slot users/outbounds."""
        try:
            settings = self.protocols.settings()
            specs = self._protocol_slot_specs()
            primary = {k: specs[0]['credentials'][k] for k in
                       ('vless_uuid', 'vmess_uuid', 'trojan_password', 'subscription_token')}
            return self.protocols.start(settings['domain'], primary, specs)
        except Exception as exc:
            # Do not stop the gateway here: a failed (re)start must leave
            # the previously running sing-box serving existing sessions.
            return f'协议服务暂不可用：{exc}'

    # Legacy alias.
    def _start_protocol_safely(self, credentials: dict[str, str] | None = None) -> str:
        return self._start_protocols_safely()

    def set_proxy_settings(self, enabled: bool, host: str, sources: str | list[str],
                           restrict_sources: bool = False) -> dict:
        with self._all_slot_locks():
            with self.lock:
                self.proxy_settings.save(enabled, host, sources, restrict_sources)
            self.disconnect()
            self._event('远程代理设置已保存，请重新选择节点连接')
            return self.proxy_settings.snapshot()

    def set_protocol_domain(self, domain: str) -> dict[str, str]:
        with self._all_slot_locks():
            result = self.protocols.set_domain(domain)
            if self._connected_slots():
                error = self._start_protocols_safely()
                for slot in self._connected_slots():
                    slot.exit['protocol_error'] = error
            self._refresh_subscription_safely()
            return result

    def request_certificate(self) -> dict[str, str]:
        result = self.protocols.request_certificate()
        with self._all_slot_locks():
            if self._connected_slots():
                error = self._start_protocols_safely()
                for slot in self._connected_slots():
                    slot.exit['protocol_error'] = error
            self._refresh_subscription_safely()
        return result

    @staticmethod
    def _node_label(exit_data: dict[str, Any] | None) -> str:
        if not exit_data:
            return ''
        country = exit_data.get('country') or exit_data.get('country_short') or ''
        ip = exit_data.get('ip') or ''
        return ' '.join(x for x in (str(country), str(ip)) if x)

    @staticmethod
    def _subscription_clients(base: str,
                              remote_enabled: bool = True) -> dict[str, dict[str, str]]:
        """base is .../sub/<token>; v2ray keeps the legacy bare-protocol paths.

        SOCKS5 links carry per-slot passwords, so they are only offered
        while remote SOCKS access is actually enabled.
        """
        kinds = [kind for kind in PROTOCOLS
                 if remote_enabled or kind != 'socks5']
        return {client: {kind: (f'{base}/{kind}' if client == 'v2ray'
                                 else f'{base}/{client}/{kind}')
                         for kind in kinds}
                for client in CLIENTS}

    def subscription(self, token: str, protocol: str = 'vless',
                     client: str = 'v2ray') -> str | None:
        """One client format, one protocol: that protocol's node per connected slot."""
        with self.lock:
            if protocol not in PROTOCOLS or client not in CLIENTS:
                return None
            connected = self._connected_slots()
            if not connected:
                return None
            expected = str((self._slot_credentials.get(1) or {}).get('subscription_token', ''))
            if not expected or not secrets.compare_digest(expected, token):
                return None
            remote_enabled = bool(self.proxy_settings.snapshot()['remote_enabled'])
            if protocol == 'socks5' and not remote_enabled:
                # Do not hand out SOCKS passwords for a listener that is
                # loopback-only; the subscription link may leak.
                return None
            status = self.protocols.status()
            if not status['available']:
                return None
            domain = str(status['domain'])
            entries = []
            for slot in connected:
                data = slot.exit or {}
                entries.append({
                    'label': self._node_label(data),
                    'credentials': self._slot_credentials.get(slot.index) or {},
                    'socks': {'remote_enabled': remote_enabled,
                              'username': str(data.get('username', '')),
                              'password': str(data.get('password', '')),
                              'port': str(slot.socks_port)},
                })
            if client != 'v2ray':
                return client_subscription(client, domain, protocol, entries)
            links = []
            for entry in entries:
                slot_links = self.protocols.links(
                    domain, entry['socks'], entry['label'],
                    credentials=entry['credentials'])
                if protocol in slot_links:
                    links.append(slot_links[protocol])
            return subscription_from_links(links)

    def set_residential_only(self, enabled: bool, slot: int | None = None) -> None:
        target = self._slot(slot)
        self._cancel_slot_tasks(target)
        with target.lock:
            with self.lock:
                target.settings['residential_only'] = bool(enabled)
                self._save_slot_state()
            if enabled and target.exit:
                try:
                    node = self._find_node(str(target.exit["node_id"]))
                except ValueError:
                    node = target.exit
                if node.get("ip_type") != "residential" or node.get("risk_level") == "high":
                    self._disconnect_slot(target, cancel_recovery=True)
                    self._event(f"槽位 {target.index} 仅家宽已开启，已断开不符合条件的出口")

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            self._prune_caches()
            supported, reason = self.tunnel.supported()
            visible_all = list(self.nodes)  # frontend filters per selected slot
            country_counts: dict[str, dict[str, Any]] = {}
            for n in visible_all:
                code = str(n.get("country_short") or "")
                if code:
                    entry = country_counts.setdefault(
                        code, {"country": nodes.country_zh(code, n.get("country")) or code, "count": 0})
                    entry["count"] += 1
            slots = []
            for slot in self.slots:
                status = slot.tunnel.status()
                public = self._public_exit(slot.exit)
                if public:
                    public['status'] = status['status']
                slots.append({
                    'slot': slot.index, 'enabled': slot.index <= self.enabled_slots,
                    'interface': slot.interface, 'socks_port': slot.socks_port,
                    'status': status['status'] if slot.exit else 'down',
                    'exit': public, 'tunnel_log': status.get('log', []),
                    'settings': dict(slot.settings),
                    'standby_node_ids': list(self._standby_by_slot.get(slot.index, [])),
                })
            first = next((s for s in slots if s['exit']), None)
            return {
                "version": config.VERSION, "demo": False, "platform_supported": supported,
                "platform_reason": reason, "residential_only": self.residential_only,
                "refreshing": self.refreshing, "last_refresh": self.last_refresh,
                "source": self.source, "source_stale": bool(self.last_refresh and time.time() - self.last_refresh > config.FETCH_INTERVAL * 2),
                "error": self.error, "nodes": [self._public_node(n) for n in visible_all],
                "country_counts": country_counts, "node_pool_size": len(self.nodes),
                "exit": first['exit'] if first else None,
                "slots": slots, "enabled_slots": self.enabled_slots,
                "max_slots": config.MAX_SLOTS,
                "connected_slots": sum(1 for s in slots if s['exit']),
                "events": list(self.events),
                "tunnel_status": first['status'] if first else 'down',
                "tunnel_log": first['tunnel_log'] if first else [],
                'update': self.updater.snapshot(),
                'proxy_settings': self.proxy_settings.snapshot(),
                'protocol_settings': self._safe_protocol_settings(),
                'protocol_status': self.protocols.status(),
                'connection_task': dict(self._connection_task),
                'connection_tasks': [dict(t) for t in self._connection_requests.values() if t.get('running')],
                'test_results': {k: v for k, v in self._test_results.items()
                                 if time.time() - float(v.get('at') or 0)
                                 < self._test_result_ttl},
                'testing_node_id': self._testing_node_id,
                'standby_node_ids': self._standby_ids,
                'standby_by_slot': {str(i): list(ids) for i, ids in self._standby_by_slot.items()},
                'standby_target': self._standby_target,
                'routing': self.routing,
                'slot_settings': {str(item.index): dict(item.settings) for item in self.slots},
                'favorite_node_ids': list(self._favorite_node_ids),
            }

    def _safe_protocol_settings(self) -> dict[str, str]:
        try:
            return self.protocols.settings()
        except (OSError, ValueError) as exc:
            return {'domain': '', 'error': str(exc)}

    def credentials(self, slot: int | None = None) -> dict[str, Any]:
        with self.lock:
            connected = self._connected_slots()
            if slot is not None:
                connected = [s for s in connected if s.index == slot]
            if not connected:
                raise ValueError("当前没有活动出口")
            protocol = self.protocols.status()
            subscription_url = ''
            if protocol['available']:
                token = (self._slot_credentials.get(1) or {}).get('subscription_token', '')
                subscription_url = (f"https://{protocol['domain']}:{config.SUBSCRIPTION_PORT}"
                                    f"/sub/{token}/vless")
            slot_entries = []
            for item in connected:
                data = item.exit or {}
                entry: dict[str, Any] = {
                    'slot': item.index, 'port': item.socks_port,
                    'interface': item.interface,
                    'username': str(data.get('username', '')),
                    'password': str(data.get('password', '')),
                    'label': self._node_label(data),
                    'hostname': data.get('hostname'), 'ip': data.get('ip'),
                    'country': data.get('country', ''),
                }
                if protocol['available']:
                    socks = {'remote_enabled': self.proxy_settings.snapshot()['remote_enabled'],
                             'username': entry['username'], 'password': entry['password'],
                             'port': str(item.socks_port)}
                    entry['links'] = self.protocols.links(
                        str(protocol['domain']), socks, entry['label'],
                        credentials=self._slot_credentials.get(item.index))
                slot_entries.append(entry)
            first = slot_entries[0]
            result: dict[str, Any] = {
                'username': first['username'], 'password': first['password'],
                'protocol_available': bool(protocol['available']),
                'protocol_error': str(protocol['error']),
                'slots': slot_entries,
            }
            if protocol['available']:
                base = subscription_url.rsplit('/', 1)[0]
                remote_enabled = bool(
                    self.proxy_settings.snapshot()['remote_enabled'])
                result.update(
                    links=first.get('links', {}),
                    subscription_url=subscription_url,
                    subscription_urls={kind: base + '/' + kind
                                       for kind in PROTOCOLS
                                       if remote_enabled or kind != 'socks5'},
                    subscription_clients=self._subscription_clients(
                        base, remote_enabled))
            return result


    def rotate_credentials(self) -> dict[str, Any]:
        """Regenerate every slot's protocol/SOCKS credentials and the
        shared subscription token, revoking all previously issued
        links. Connected slots keep their tunnels; their SOCKS
        listeners and the sing-box gateway restart with the new
        credentials so old ones stop working immediately."""
        with self._all_slot_locks():
            token = secrets.token_urlsafe(24)
            fresh: dict[int, dict[str, str]] = {}
            for slot in self.slots:
                credentials = {**self.protocols.new_credentials(),
                               'socks_username': "ew" + secrets.token_urlsafe(6).replace("-", "a").replace("_", "b")[:8],
                               'socks_password': secrets.token_urlsafe(18)}
                credentials['subscription_token'] = token
                fresh[slot.index] = credentials
            with self.lock:
                self._slot_credentials = fresh
                self._save_persistent_credentials()
                connected = self._connected_slots()
                for slot in connected:
                    credentials = fresh[slot.index]
                    if slot.exit:
                        slot.exit.update(
                            username=credentials['socks_username'],
                            password=credentials['socks_password'],
                            **{key: credentials[key] for key in
                               ('vless_uuid', 'vmess_uuid', 'trojan_password',
                                'subscription_token')})
            proxy = self.proxy_settings.snapshot()
            for slot in connected:
                credentials = fresh[slot.index]
                old, slot.socks = slot.socks, None
                if old:
                    old.stop()
                socks = Socks5Server(
                    slot.socks_port, credentials['socks_username'],
                    credentials['socks_password'],
                    tunnel_ready=lambda s=slot: s.tunnel.status()["status"] == "up",
                    host=proxy['listen_host'],
                    allowed_sources=['127.0.0.0/8', *proxy['allowed_sources']],
                    restrict_sources=proxy['restrict_sources'],
                    outbound_interface=slot.interface)
                socks.start()
                slot.socks = socks
            protocol_error = ''
            if connected:
                protocol_error = self._start_protocols_safely()
                with self.lock:
                    for slot in connected:
                        if slot.exit:
                            slot.exit['protocol_error'] = protocol_error
                    self._write_access_file()
            self._event('订阅与协议凭据已轮换，旧链接已失效')
            return {'rotated_slots': len(fresh),
                    'connected_slots': len(connected),
                    'protocol_error': protocol_error}

    def check_update(self) -> dict[str, Any]:
        return self.updater.check()

    def apply_update(self, expected_commit: str) -> dict[str, Any]:
        return self.updater.apply(expected_commit)

    @staticmethod
    def _public_exit(exit_data: dict[str, Any] | None) -> dict[str, Any] | None:
        if not exit_data:
            return None
        public = {key: value for key, value in exit_data.items() if key not in {
            "username", "password", "vless_uuid", "vmess_uuid", "trojan_password", "subscription_token"}}
        if public.get("location"):
            public["location"] = nodes.simplify_location(public["location"])
        return public

    @staticmethod
    def _public_node(node: dict[str, Any]) -> dict[str, Any]:
        public = {key: node.get(key) for key in (
            "id", "hostname", "ip", "country", "country_short", "ping", "speed", "score",
            "ip_type", "ip_type_reason", "ip_type_confidence", "ip_type_sources", "owner", "asn", "location",
            "risk_level", "risk_reasons", "risk_score", "is_proxy", "is_vpn", "is_tor",
            "num_vpn_sessions", "total_users", "first_seen", "last_seen", "manual",
        )}
        if public.get("location"):
            public["location"] = nodes.simplify_location(public["location"])
        return public
