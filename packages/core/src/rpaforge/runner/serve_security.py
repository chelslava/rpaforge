"""Security primitives for the ``serve`` control plane (issue #908, #926).

Token registry with optional scopes, named principals and per-queue
grants, mtime hot-reload, plus a per-source-IP failure-rate limiter for
auth endpoints. Built on the stdlib only, mirroring the runner's
dependency posture:

- **Tokens:** ``RPAFORGE_SERVE_TOKEN`` (single admin token) and/or a
  ``--token-file`` with one entry per line. Four forms, all backward
  compatible with the pre-#926 ``TOKEN[:SCOPE]`` layout: ``TOKEN`` and
  ``TOKEN:SCOPE`` stay valid (unnamed principals), and named principals
  use ``TOKEN:IDENTITY:SCOPE[:QUEUE,QUEUE...]`` where the optional
  queue list restricts queue operations to the named work queues
  (issue #926). A bare entry (no scope) is admin.
- **Scopes:** ``read`` covers the observation surface (runs, queues,
  schedules GETs); ``trigger`` covers ``POST /trigger``; ``admin``
  covers everything (cancel, requeue, schedule mutations, and implies
  read/trigger).
- **Grants:** a principal whose entry lists queues may only run queue
  operations (list/requeue/trigger/diagnose) against those queues;
  other queues answer 403 naming the queue. Grant denials are
  authorization, not authentication, failures — they never consume the
  per-IP auth-failure budget.
- **Rotation:** the token file's ``(mtime_ns, size)`` signature is
  re-checked per authorization, so rotated tokens are picked up
  without a restart (same pattern as the schedules hot-reload).
- **Rate limiting:** token bucket per source IP counting auth
  failures only; exhausted buckets answer 429 + ``Retry-After``
  before the auth check, successful auths reset the bucket. Legit
  clients at normal rates are unaffected.
"""

from __future__ import annotations

import hmac
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("rpaforge.runner.serve_security")

#: Full access: observation + triggers + mutations.
SCOPE_ADMIN = "admin"

#: Observation surface (``GET /runs*``, ``GET /queues/*/items``, ``GET /schedules``).
SCOPE_READ = "read"

#: Run triggering (``POST /trigger``).
SCOPE_TRIGGER = "trigger"

#: Scopes accepted in ``token-file`` entries.
ALLOWED_SCOPES = (SCOPE_ADMIN, SCOPE_TRIGGER, SCOPE_READ)

#: Scope implied by every other scope.
_IMPLIED: dict[str, frozenset[str]] = {
    SCOPE_ADMIN: frozenset({SCOPE_ADMIN, SCOPE_TRIGGER, SCOPE_READ}),
    SCOPE_TRIGGER: frozenset({SCOPE_TRIGGER, SCOPE_READ}),
    SCOPE_READ: frozenset({SCOPE_READ}),
}

#: Maximum tracked client IPs (bounded memory; evicts least-recently seen).
_MAX_TRACKED_IPS = 10_000

#: Maximum ``:``-separated fields in a token-file entry
#: (``TOKEN:IDENTITY:SCOPE:QUEUES``).
_ENTRY_MAX_PARTS = 4


class TokenConfigError(ValueError):
    """Raised for malformed token-file contents."""


@dataclass(frozen=True)
class TokenPrincipal:
    """An authenticated party: scope plus optional name and queue grants.

    ``identity`` is the named principal from the token file (``None``
    for legacy entries without one, e.g. the static env token);
    ``grants`` is an optional allow-list of work-queue names — ``None``
    means every queue, a set means queue operations are limited to the
    listed queues (issue #926).
    """

    scope: str
    identity: str | None = None
    grants: frozenset[str] | None = None

    def allows_queue(self, queue_name: str) -> bool:
        """Whether this principal may operate on *queue_name*."""
        return self.grants is None or queue_name in self.grants


def queue_grant_denial(principal: TokenPrincipal, queue_name: str) -> dict[str, Any]:
    """403 payload for a queue operation outside the principal's grants."""
    return {
        "error": (
            f"token identity {principal.identity!r} is not granted access "
            f"to queue {queue_name!r}"
        )
    }


class TokenRegistry:
    """Scoped bearer tokens with named principals and hot-reload.

    The static token (``RPAFORGE_SERVE_TOKEN``, admin) is always kept;
    ``reload_if_changed`` replaces only the file-derived entries.
    """

    def __init__(
        self,
        token: str | None = None,
        token_file: Path | str | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._file = Path(str(token_file)) if token_file is not None else None
        self._signature: tuple[int, int] | None = None
        self._static: dict[str, TokenPrincipal] = (
            {token: TokenPrincipal(scope=SCOPE_ADMIN)} if token else {}
        )
        self._file_entries: dict[str, TokenPrincipal] = {}
        if self._file is not None:
            # Constructor: a malformed file fails fast (fail-closed startup).
            self._file_entries = self._parse_file()
            self._signature = self._current_signature()

    @property
    def configured(self) -> bool:
        """Whether at least one token is registered (auth enabled)."""
        with self._lock:
            return bool(self._static or self._file_entries)

    def authenticate(self, provided: str) -> TokenPrincipal | None:
        """Principal for *provided*, or ``None`` when no entry matches."""
        self.reload_if_changed()
        with self._lock:
            for entries in (self._static, self._file_entries):
                for candidate, principal in entries.items():
                    if hmac.compare_digest(provided, candidate):
                        return principal
        return None

    def lookup(self, provided: str) -> str | None:
        """Scope for *provided*, or ``None`` when no entry matches."""
        principal = self.authenticate(provided)
        return principal.scope if principal is not None else None

    def allows(self, provided_scope: str, required_scope: str) -> bool:
        """Whether a token with *provided_scope* may call a *required_scope* endpoint."""
        return required_scope in _IMPLIED.get(
            provided_scope, frozenset({provided_scope})
        )

    def reload_if_changed(self) -> None:
        """Re-read the token file when its ``(mtime_ns, size)`` signature changed.

        Runtime parsing errors keep the last-good entries (a rotated-in
        broken file must not brick the control plane); the signature is
        still advanced so the bad file is parsed once per change.
        """
        if self._file is None:
            return
        signature = self._current_signature()
        if signature is None:
            return
        with self._lock:
            if signature == self._signature:
                return
            self._signature = signature
            try:
                self._file_entries = self._parse_file()
            except TokenConfigError as exc:
                logger.warning(
                    "token-file reload failed; keeping previous entries: %s",
                    exc,
                )

    def _current_signature(self) -> tuple[int, int] | None:
        """The token file's ``(mtime_ns, size)``, or ``None`` if unreadable."""
        if self._file is None:
            return None
        try:
            stat = self._file.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _parse_file(self) -> dict[str, TokenPrincipal]:
        """Parse the token file into a fresh ``token -> principal`` mapping.

        Entry forms (issue #926; the first two are the legacy #908
        layout and stay 100% valid):

        - ``TOKEN`` — bare token, admin scope, unnamed principal;
        - ``TOKEN:SCOPE`` — scoped token, unnamed principal;
        - ``TOKEN:IDENTITY:SCOPE`` — named principal, every queue;
        - ``TOKEN:IDENTITY:SCOPE:QUEUE[,QUEUE...]`` — named principal
          whose queue operations are limited to the listed queues.
        """
        assert self._file is not None
        try:
            text = self._file.read_text(encoding="utf-8")
        except OSError as exc:
            raise TokenConfigError(f"cannot read token file: {exc}") from exc
        entries: dict[str, TokenPrincipal] = {}
        for line_number, raw in enumerate(text.splitlines(), start=1):
            entry = raw.strip()
            if not entry or entry.startswith("#"):
                continue
            parts = entry.split(":")
            if len(parts) > _ENTRY_MAX_PARTS:
                raise TokenConfigError(
                    f"token file line {line_number}: too many ':'-separated "
                    "fields (expected TOKEN[:IDENTITY]:SCOPE[:QUEUES])"
                )
            value = parts[0].strip()
            if not value:
                raise TokenConfigError(
                    f"token file line {line_number}: empty token value"
                )
            identity: str | None = None
            grants: frozenset[str] | None = None
            if len(parts) == 2:
                scope = self._parse_scope(parts[1], line_number)
            elif len(parts) >= 3:
                identity = self._parse_identity(parts[1], line_number)
                scope = self._parse_scope(parts[2], line_number)
                if len(parts) == _ENTRY_MAX_PARTS:
                    grants = self._parse_grants(parts[3], line_number)
            else:
                scope = SCOPE_ADMIN
            entries[value] = TokenPrincipal(
                scope=scope, identity=identity, grants=grants
            )
        return entries

    @staticmethod
    def _parse_scope(raw: str, line_number: int) -> str:
        scope = raw.strip().lower()
        if scope not in ALLOWED_SCOPES:
            raise TokenConfigError(
                f"token file line {line_number}: unknown scope "
                f"{scope!r} (expected one of {list(ALLOWED_SCOPES)}); "
                "named principals use TOKEN:IDENTITY:SCOPE"
            )
        return scope

    @staticmethod
    def _parse_identity(raw: str, line_number: int) -> str:
        identity = raw.strip()
        if not identity:
            raise TokenConfigError(
                f"token file line {line_number}: empty identity "
                "(expected TOKEN:IDENTITY:SCOPE)"
            )
        if "," in identity or any(ord(ch) < 0x20 for ch in identity):
            raise TokenConfigError(
                f"token file line {line_number}: identity must not contain "
                "commas or control characters"
            )
        return identity

    @staticmethod
    def _parse_grants(raw: str, line_number: int) -> frozenset[str]:
        names = {name.strip() for name in raw.split(",")}
        if "" in names:
            raise TokenConfigError(
                f"token file line {line_number}: empty queue name in grants list"
            )
        if any(any(ord(ch) < 0x20 for ch in name) for name in names):
            raise TokenConfigError(
                f"token file line {line_number}: queue grants must not contain "
                "control characters"
            )
        return frozenset(names)


class AuthRateLimiter:
    """Token bucket over auth failures, keyed by client IP.

    Every failed authorization consumes one bucket token; a request
    arriving at an empty bucket is answered 429 with a ``Retry-After``
    derived from the refill rate. Successful authorization resets the
    bucket, so a legitimate client that occasionally mistypes its token
    is never throttled.
    """

    def __init__(
        self,
        max_failures: int = 10,
        refill_per_minute: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._capacity = float(max(1, max_failures))
        self._refill_per_second = max(0.01, refill_per_minute) / 60.0
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def consume_failure(self, client_ip: str) -> tuple[bool, float]:
        """Register one auth failure; returns ``(allowed, retry_after_seconds)``.

        ``allowed`` is ``False`` when the bucket is exhausted — the caller
        must answer 429 with the given ``Retry-After`` instead of 401.
        """
        now = self._clock()
        with self._lock:
            tokens, last = self._buckets.get(client_ip, (self._capacity, now))
            tokens = min(
                self._capacity, tokens + (now - last) * self._refill_per_second
            )
            allowed = tokens >= 1.0
            if allowed:
                tokens -= 1.0
            retry_after = 0.0 if allowed else (1.0 - tokens) / self._refill_per_second
            self._buckets[client_ip] = (tokens, now)
            self._buckets.move_to_end(client_ip)
            while len(self._buckets) > _MAX_TRACKED_IPS:
                self._buckets.popitem(last=False)
            return allowed, retry_after

    def reset(self, client_ip: str) -> None:
        """Forget failures for *client_ip* (call after a successful auth)."""
        with self._lock:
            self._buckets.pop(client_ip, None)
