"""Provider/model token pricing (issue #905).

Approximate public list prices in USD per 1M tokens, seeded from the
Studio panel table (``electron/ai/tokenCost.ts``). The table lives as
JSON package data (``pricing_table.json``) so price updates ship with a
release without touching code.

Unknown provider/model combinations yield ``None``: cost stays
**unknown** and a one-time warning is logged per combination — never a
fabricated number. Self-hosted providers (ollama, vllm) are priced at
zero.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from importlib import resources
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rpaforge.llm.client import TokenUsage

logger = logging.getLogger("rpaforge.llm.pricing")

_PACKAGE = "rpaforge.llm"
_TABLE_FILE = "pricing_table.json"

#: Cap cost precision like the Studio panel (USD fractions below a
#: millionth of a dollar are noise).
_PRECISION = 6

_TABLE: dict | None = None
_WARNED: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class TokenPricing:
    """USD price per 1M tokens for one provider or model override."""

    input_per_million: float
    output_per_million: float


def _load() -> dict:
    """Load and cache the pricing table (package data)."""
    global _TABLE
    if _TABLE is None:
        resource = resources.files(_PACKAGE) / _TABLE_FILE
        _TABLE = json.loads(resource.read_text(encoding="utf-8"))
    return _TABLE


def price_for(provider: str, model: str | None = None) -> TokenPricing | None:
    """Return pricing for *provider*/*model*, ``None`` when unknown.

    Model entries are lowercase substring matches applied in file order
    (more specific patterns first). When no model pattern matches, the
    provider entry applies only if no model was requested or the provider
    is zero-priced (self-hosted); an unrecognized model on a paid provider
    yields ``None`` rather than a guessed provider-default price.
    """
    table = _load()
    normalized = (model or "").strip().lower()
    for entry in table.get("models", []):
        if entry["match"].lower() in normalized:
            return TokenPricing(
                input_per_million=entry["input_per_million"],
                output_per_million=entry["output_per_million"],
            )
    entry = table.get("providers", {}).get(provider)
    if entry is None:
        return None
    pricing = TokenPricing(
        input_per_million=entry["input_per_million"],
        output_per_million=entry["output_per_million"],
    )
    if normalized and (pricing.input_per_million > 0 or pricing.output_per_million > 0):
        return None
    return pricing


def estimate_cost_usd(
    provider: str, model: str | None, usage: TokenUsage | None
) -> float | None:
    """Estimate the USD cost of one completion, ``None`` when unknown.

    ``None`` means the provider/model has no pricing entry (one-time
    warning logged) or the result carried no token usage — callers must
    surface this as \"cost unknown\", never as a fabricated figure.
    """
    if usage is None:
        return None
    pricing = price_for(provider, model)
    if pricing is None:
        key = (provider, model or "")
        if key not in _WARNED:
            _WARNED.add(key)
            logger.warning(
                "LLM cost unknown: no pricing entry for provider=%r model=%r; "
                "cost will be reported as unknown instead of a fabricated "
                "number.",
                provider,
                model,
            )
        return None
    cost = (
        usage.prompt_tokens * pricing.input_per_million
        + usage.completion_tokens * pricing.output_per_million
    ) / 1_000_000
    return round(cost, _PRECISION)


def reset_cost_warnings() -> None:
    """Clear the one-time-unknown-cost warning cache (test helper)."""
    _WARNED.clear()
