"""API-equivalent cost estimates and context windows per model.

Prices are USD per million tokens at standard (non-batch, short-context) rates, checked on
2026-12-21 against:
  https://platform.claude.com/docs/en/about-claude/pricing
  https://developers.openai.com/api/docs/pricing
Override or extend them in config.toml under [pricing] and [context_window].
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, NamedTuple

from agent_top.config import get_config


class Rates(NamedTuple):
    input: float
    output: float
    cache_read: float
    cache_write: float


# Keys are fragments of the model name, "." written as "-"; the longest match wins.
# Claude cache writes use the 1-hour rate, the only one Claude Code was observed to use.
# Haiku 5.5 is priced per request size; the rate here is the one for prompts up to 100k tokens.
_RATES: dict[str, Rates] = {
    "fable": Rates(8, 40, 0.20, 16),
    "fable-5-1": Rates(10, 50, 0.25, 20),
    "fable-5": Rates(10, 50, 1.00, 20),
    "fable-5-2": Rates(8, 40, 0.20, 16),
    "opus": Rates(4, 20, 0.20, 8),
    "opus-5-6": Rates(4, 20, 0.20, 8),
    "opus-5-5": Rates(4, 20, 0.20, 8),
    "opus-5": Rates(5, 25, 0.50, 10),
    "opus-4-8": Rates(5, 25, 0.50, 10),
    "opus-4-7": Rates(5, 25, 0.50, 10),
    "opus-4-6": Rates(5, 25, 0.50, 10),
    "opus-4-5": Rates(5, 25, 0.50, 10),
    "opus-4": Rates(15, 75, 1.50, 30),
    "sonnet": Rates(2, 10, 0.10, 4),
    "sonnet-5-6": Rates(2, 10, 0.10, 4),
    "sonnet-5-5": Rates(2, 10, 0.10, 4),
    "sonnet-5": Rates(2, 10, 0.20, 4),
    "sonnet-4": Rates(3, 15, 0.30, 6),
    "haiku": Rates(0.10, 0.50, 0.01, 0.20),
    "haiku-5-5": Rates(0.10, 0.50, 0.01, 0.20),
    "haiku-4-5": Rates(1, 5, 0.10, 2),
    "gpt-6-3-astra": Rates(8, 40, 0.40, 10),
    "gpt-6-2-astra": Rates(8, 40, 0.40, 10),
    "gpt-6-astra": Rates(10, 50, 1.00, 12.5),
    "gpt-6-2-sol": Rates(2, 10, 0.10, 2.5),
    "gpt-6-1-sol": Rates(2, 10, 0.10, 2.5),
    "gpt-6-sol": Rates(2, 10, 0.20, 2.5),
    "gpt-6-1-terra": Rates(1, 5, 0.05, 1.25),
    "gpt-6-luna": Rates(0.10, 0.50, 0.01, 0.125),
}

_DEFAULT_WINDOW = 200_000
_WINDOWS: dict[str, int] = {
    "fable": 1_000_000,
    "opus": 1_000_000,
    "opus-4": 200_000,
    "opus-4-6": 1_000_000,
    "opus-4-7": 1_000_000,
    "opus-4-8": 1_000_000,
    "sonnet": 1_000_000,
    "sonnet-4": 200_000,
    "sonnet-4-6": 1_000_000,
    "haiku": 1_000_000,
    "haiku-4-5": 200_000,
}


def _normalize(name: str) -> str:
    return name.lower().replace(".", "-")


def _longest_match(table: Mapping[str, Any], model: str) -> Any | None:
    name = _normalize(model or "")
    keys = [k for k in table if k and _normalize(k) in name]
    return table[max(keys, key=len)] if keys else None


def rates_for(model: str) -> Rates | None:
    """Rates for a model, or None if unknown (its cost is then reported as zero, not guessed)."""
    custom = _longest_match(get_config()["pricing"], model)
    if isinstance(custom, dict):
        try:
            return Rates(*(float(custom.get(f, 0)) for f in Rates._fields))
        except (TypeError, ValueError):
            pass
    return _longest_match(_RATES, model)


def context_window(model: str) -> int:
    custom = _longest_match(get_config()["context_window"], model)
    if isinstance(custom, int) and custom > 0:
        return custom
    if "1m" in (model or "").lower():
        return 1_000_000
    return _longest_match(_WINDOWS, model) or _DEFAULT_WINDOW


def estimate_cost(row: Mapping[str, Any]) -> tuple[float, float]:
    """Return (cost, cache savings) in USD for a sessions row."""

    def num(key: str) -> float:
        return float(row.get(key) or 0)

    read, write = num("tokens_cache_read"), num("tokens_cache_write")
    if not read and not write:
        read = num("tokens_cache")  # recorded before the read/write split
    rates = rates_for(str(row.get("model") or ""))
    actual = num("cost_usd")
    if rates is None:
        return round(actual, 4), 0.0
    cost = (
        num("tokens_in") * rates.input
        + num("tokens_out") * rates.output
        + read * rates.cache_read
        + write * rates.cache_write
    ) / 1e6
    savings = read * max(0.0, rates.input - rates.cache_read) / 1e6
    return round(actual or cost, 4), round(savings, 4)


def model_name(raw: object) -> str:
    """OpenCode stores the model as JSON: {"id": ..., "providerID": ...}."""
    text = str(raw or "")
    if text.startswith("{"):
        try:
            return str(json.loads(text).get("id") or "")
        except (json.JSONDecodeError, AttributeError):
            pass
    return text
