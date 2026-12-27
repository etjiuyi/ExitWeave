"""Per-source authentication rate limiting."""

from __future__ import annotations

import ipaddress
import threading
import time

class AuthRateLimiter:
    """Per-source lockout after repeated failed authentication.

    The admin token is high-entropy by default, but a weak custom
    token (or a leaked subscription URL being probed) must not be
    guessable at network speed. After ``limit`` failures inside
    ``window`` seconds the source is locked out for ``lockout``
    seconds; a success clears its history. Loopback is exempt so
    SSH-tunnel emergency access can never lock the operator out.
    """

    def __init__(self, limit: int = 20, window: float = 600.0,
                 lockout: float = 300.0) -> None:
        self.limit = limit
        self.window = window
        self.lockout = lockout
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    @staticmethod
    def _key(scope: str, client: str) -> str | None:
        try:
            address = ipaddress.ip_address(client)
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            if address.is_loopback:
                return None
        except ValueError:
            pass
        return f'{scope}:{client}'

    def locked_for(self, scope: str, client: str) -> float:
        key = self._key(scope, client)
        if key is None:
            return 0.0
        with self._lock:
            remaining = self._locked_until.get(key, 0.0) - time.monotonic()
            return max(0.0, remaining)

    def record_failure(self, scope: str, client: str) -> None:
        key = self._key(scope, client)
        if key is None:
            return
        now = time.monotonic()
        with self._lock:
            failures = [t for t in self._failures.get(key, [])
                        if now - t < self.window]
            failures.append(now)
            if len(failures) >= self.limit:
                self._locked_until[key] = now + self.lockout
                failures = []
            self._failures[key] = failures
            # Bound memory under source-address churn.
            if len(self._failures) > 4096:
                self._failures = {k: v for k, v in self._failures.items() if v}
                self._locked_until = {k: v for k, v in self._locked_until.items()
                                      if v > now}

    def record_success(self, scope: str, client: str) -> None:
        key = self._key(scope, client)
        if key is None:
            return
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)


# Shared by the HTTP panel, the HTTPS panel and subscription
# endpoints, which are separate server objects in one process.
AUTH_LIMITER = AuthRateLimiter()

