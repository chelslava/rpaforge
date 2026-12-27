"""Named policy registry client and policy reference resolution (issue #927).

Stdlib-only HTTP client shared by ``serve`` and ``daemon``: neither imports
``rpaforge_orchestrator``. A policy reference is either a registry name
(``prod-strict``), a host-local manifest path (``./policy.json``), or an
already-resolved manifest dict injected by ``serve`` into a queue payload.

Named manifests are cached in memory for a bounded TTL (default 60s). A
cache miss or expired entry with an unreachable orchestrator raises
:class:`PolicyRegistryUnavailableError` — runs fail closed, never unprotected.
"""

from __future__ import annotations

import contextlib
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rpaforge.core.policy import Policy, PolicyConfigError, load_policy_file

__all__ = [
    "DEFAULT_POLICY_CACHE_TTL",
    "PolicyNotFoundError",
    "PolicyRegistryClient",
    "PolicyRegistryClientConfig",
    "PolicyRegistryError",
    "PolicyRegistryUnavailableError",
    "is_policy_registry_name",
    "policy_manifest_dict",
    "resolve_policy_reference",
    "validate_policy_name",
]

_POLICY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PATH_SUFFIXES = (".json", ".yaml", ".yml")
DEFAULT_POLICY_CACHE_TTL = 60.0


class PolicyRegistryError(PolicyConfigError):
    """Base error for fetching a named policy from the orchestrator."""


class PolicyRegistryUnavailableError(PolicyRegistryError):
    """Raised when the orchestrator cannot be reached (fail-closed)."""


class PolicyNotFoundError(PolicyRegistryError):
    """Raised when the named policy is absent from the registry (404)."""


def is_policy_registry_name(value: str) -> bool:
    """Whether ``value`` is a registry name rather than a file path."""
    candidate = value.strip()
    if not candidate or candidate.lower().endswith(_PATH_SUFFIXES):
        return False
    return _POLICY_NAME_RE.fullmatch(candidate) is not None


def validate_policy_name(name: Any) -> str:
    """Validate and return a canonical registry policy name."""
    if not isinstance(name, str) or not is_policy_registry_name(name):
        raise PolicyConfigError(
            "policy name must be 1-128 chars of [A-Za-z0-9._-], start with an "
            "alphanumeric character, and must not end in .json/.yaml/.yml "
            f"(got {name!r})"
        )
    return name.strip()


def policy_manifest_dict(policy: Policy) -> dict[str, Any]:
    """Canonical JSON manifest dict without client-local provenance metadata."""
    data = policy.to_dict()
    data.pop("source_path", None)
    return data


@dataclass(frozen=True)
class PolicyRegistryClientConfig:
    """Connection and cache settings for policy registry fetches."""

    url: str
    token: str | None = None
    timeout: float = 5.0
    cache_ttl: float = DEFAULT_POLICY_CACHE_TTL
    ssl_context: ssl.SSLContext | None = None

    def __post_init__(self) -> None:
        if not self.url or not self.url.strip():
            raise ValueError("orchestrator url must be non-empty")
        if self.timeout <= 0:
            raise ValueError("policy fetch timeout must be positive")
        if self.cache_ttl < 0:
            raise ValueError("policy cache TTL must be >= 0")


class PolicyRegistryClient:
    """Fetch and cache named policies over the orchestrator HTTP API."""

    def __init__(
        self,
        config: PolicyRegistryClientConfig,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self._opener = opener or urllib.request.urlopen
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Policy]] = {}

    def _get_json(self, path: str, label: str) -> dict[str, Any]:
        url = f"{self.config.url.rstrip('/')}{path}"
        headers = {
            "Accept": "application/json",
            "User-Agent": "rpaforge-policy-client/1.0",
        }
        if self.config.token:
            headers["Authorization"] = f"Bearer {self.config.token}"
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with self._opener(
                request,
                timeout=self.config.timeout,
                context=self.config.ssl_context,
            ) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            with contextlib.suppress(Exception):
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            with contextlib.suppress(Exception):
                exc.close()
            if exc.code == 404:
                raise PolicyNotFoundError(
                    f"policy {label} was not found in orchestrator at "
                    f"{self.config.url.rstrip('/')}"
                ) from exc
            if exc.code in (401, 403):
                raise PolicyRegistryUnavailableError(
                    f"orchestrator rejected policy fetch for {label} (HTTP {exc.code}): "
                    "check the orchestrator token and its trigger scope"
                ) from exc
            raise PolicyRegistryUnavailableError(
                f"orchestrator returned HTTP {exc.code} fetching policy {label}: "
                f"{detail or exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PolicyRegistryUnavailableError(
                f"cannot reach orchestrator {self.config.url.rstrip('/')} to resolve "
                f"policy {label} ({exc}); name-based policies fail closed — check "
                "the orchestrator URL/network or register the policy"
            ) from exc

        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PolicyRegistryUnavailableError(
                f"orchestrator returned invalid JSON for policy {label}: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise PolicyRegistryUnavailableError(
                f"orchestrator returned a non-object response for policy {label}"
            )
        return parsed

    def get_policy(self, name: str, *, force_refresh: bool = False) -> Policy:
        """Resolve ``name`` to a validated :class:`Policy` (TTL-cached)."""
        canonical = validate_policy_name(name)
        now = time.monotonic()
        if not force_refresh and self.config.cache_ttl > 0:
            with self._lock:
                cached = self._cache.get(canonical)
                if cached is not None and now - cached[0] < self.config.cache_ttl:
                    return cached[1]

        path = f"/orchestrator/v1/policies/{urllib.parse.quote(canonical, safe='')}"
        body = self._get_json(path, repr(canonical))
        manifest = body.get("manifest")
        version = body.get("version", 1)
        policy = Policy.from_dict(
            manifest, source_path=f"orchestrator:{canonical}@v{version}"
        )
        if self.config.cache_ttl > 0:
            with self._lock:
                self._cache[canonical] = (time.monotonic(), policy)
        return policy

    def list_policies(self) -> list[dict[str, Any]]:
        """Return registry policy summaries from ``GET /policies``."""
        body = self._get_json("/orchestrator/v1/policies", "<list>")
        policies = body.get("policies")
        if not isinstance(policies, list):
            raise PolicyRegistryUnavailableError(
                "orchestrator /policies response is missing a 'policies' list"
            )
        return [dict(item) for item in policies if isinstance(item, dict)]


def resolve_policy_reference(
    reference: str | dict[str, Any],
    *,
    client: PolicyRegistryClient | None = None,
) -> Policy:
    """Resolve a queue item's policy: inline manifest, registry name, or path."""
    if isinstance(reference, dict):
        source = reference.get("source_path")
        return Policy.from_dict(
            reference,
            source_path=source if isinstance(source, str) else "<queue-payload>",
        )
    if not isinstance(reference, str) or not reference.strip():
        raise PolicyConfigError(
            "policy payload must be a non-empty manifest path, registry name, "
            "or manifest object"
        )
    value = reference.strip()
    if is_policy_registry_name(value):
        if client is None:
            raise PolicyRegistryUnavailableError(
                f"policy {value!r} is a registry name, but no orchestrator is "
                "configured; pass --orchestrator and --orchestrator-token (or set "
                "RPAFORGE_ORCHESTRATOR_URL / RPAFORGE_ORCHESTRATOR_TOKEN) or use "
                "a host-local policy file path"
            )
        return client.get_policy(value)
    return load_policy_file(value)
