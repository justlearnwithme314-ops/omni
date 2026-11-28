"""Multi-tier regex-matched LLM pricing catalog modelled on Langfuse's `default-model-prices.json`.

Prices are in USD per token (e.g., `3e-6` = $3.00 / 1M tokens) and support:
- Case-insensitive `match_pattern` regexes covering Anthropic, OpenAI, Gemini, DeepSeek,
  Mistral, xAI (Grok), Groq, OpenRouter, AWS Bedrock regional prefixes, and Vertex AI `@` tags.
- Conditional `pricing_tiers` evaluated in ascending `priority` order (e.g., long-context
  >200K / >272K token tiers and `service_tier` / `speed` attribute tiers), falling back to
  the default tier (`is_default=True`, `priority=0`).
- Optional `<agent-dir>/pricing.json` overrides.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_CACHE_LOCK_FREE: Dict[str, Tuple[int, List[Dict[str, Any]]]] = {}


def _tier(
    name: str,
    prices: Dict[str, float],
    *,
    priority: int = 0,
    is_default: bool = False,
    conditions: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    return {
        "name": name,
        "is_default": is_default,
        "priority": priority,
        "conditions": list(conditions or []),
        "prices": dict(prices),
    }


def _cond_tokens(threshold: int, pattern: str = "(input|prompt|cached|cache_write)", op: str = "gt") -> Dict[str, Any]:
    return {"usageDetailPattern": pattern, "operator": op, "value": threshold, "caseSensitive": False}


def _cond_param(key: str, values: List[str], source: str = "model_parameters") -> Dict[str, Any]:
    return {"source": source, "key": key, "operator": "in", "values": list(values)}


def _entry(model_name: str, match_pattern: str, tiers: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "model_name": model_name,
        "match_pattern": match_pattern,
        "_re": re.compile(match_pattern),
        "pricing_tiers": tiers,
    }


def _anthropic_pattern(slug: str, extras: str = "") -> str:
    esc = re.escape(slug).replace(r"\-", "[-.]")
    alt = f"{esc}{extras}" if extras else esc
    region = r"(?:(?:eu|us|ca|apac|au|jp|global)\.)?"
    prefix = r"(?:(?:openrouter/|bedrock/|vertex_ai/)?(?:anthropic/)?)?"
    return rf"(?i)^{prefix}(?:{alt}|{region}anthropic\.{esc}(?:-[a-z0-9]+)?(?:-v\d+(?::\d+)?)?|{esc}(?:-v\d+)?@[a-zA-Z0-9._-]+)$"


def _openai_pattern(slug: str, suffix: str = "") -> str:
    esc = re.escape(slug)
    prefix = r"(?:(?:openrouter/|azure/)?(?:openai/)?|(?:us|eu|global)\.openai\.)"
    return rf"(?i)^{prefix}?{esc}{suffix}$"


def _google_pattern(slug: str, suffix: str = "") -> str:
    esc = re.escape(slug)
    prefix = r"(?:(?:openrouter/|vertex_ai/)?(?:google(?:ai)?/)?)?"
    return rf"(?i)^{prefix}{esc}{suffix}(?:@[a-zA-Z0-9._-]+)?$"


def _provider_pattern(providers: str, slug_regex: str) -> str:
    return rf"(?i)^(?:(?:openrouter/)?(?:{providers})/)?{slug_regex}$"


# Canonical default pricing catalog (USD per token). Ordered specific -> general within each family.
DEFAULT_MODEL_PRICES: List[Dict[str, Any]] = [
    # --- Anthropic Claude ---
    _entry(
        "claude-opus-4-6",
        _anthropic_pattern("claude-opus-4-6"),
        [
            _tier("Standard", {"input": 5e-6, "output": 2.5e-5, "cache_read": 5e-7, "cache_write": 6.25e-6}, is_default=True),
            _tier("Large Context (>200K)", {"input": 1e-5, "output": 3.75e-5, "cache_read": 1e-6, "cache_write": 1.25e-5},
                  priority=1, conditions=[_cond_tokens(200_000)]),
        ],
    ),
    _entry(
        "claude-opus-4-5",
        _anthropic_pattern("claude-opus-4-5", r"(?:-\d{8})?"),
        [
            _tier("Standard", {"input": 5e-6, "output": 2.5e-5, "cache_read": 5e-7, "cache_write": 6.25e-6}, is_default=True),
        ],
    ),
    _entry(
        "claude-opus-4-1",
        _anthropic_pattern("claude-opus-4-1", r"(?:-\d{8})?"),
        [
            _tier("Standard", {"input": 1.5e-5, "output": 7.5e-5, "cache_read": 1.5e-6, "cache_write": 1.875e-5}, is_default=True),
        ],
    ),
    _entry(
        "claude-opus-4",
        _anthropic_pattern("claude-opus-4", r"(?:-\d{8}|-latest)?"),
        [
            _tier("Standard", {"input": 1.5e-5, "output": 7.5e-5, "cache_read": 1.5e-6, "cache_write": 1.875e-5}, is_default=True),
        ],
    ),
    _entry(
        "claude-opus-5-5",
        _anthropic_pattern("claude-opus-5-5"),
        [
            _tier("Standard", {"input": 4e-6, "output": 2e-5, "cache_read": 2e-7, "cache_write": 5e-6}, is_default=True),
            _tier("Fast mode", {"input": 8e-6, "output": 4e-5, "cache_read": 4e-7, "cache_write": 1e-5},
                  priority=1, conditions=[_cond_param("speed", ["fast"])]),
        ],
    ),
    _entry(
        "claude-fable-5-2",
        _anthropic_pattern("claude-fable-5-2"),
        [
            _tier("Standard", {"input": 8e-6, "output": 4e-5, "cache_read": 2e-7, "cache_write": 1e-5}, is_default=True),
            _tier("Fast mode", {"input": 1.6e-5, "output": 8e-5, "cache_read": 4e-7, "cache_write": 2e-5},
                  priority=1, conditions=[_cond_param("speed", ["fast"])]),
        ],
    ),
    _entry(
        "claude-sonnet-5-5",
        _anthropic_pattern("claude-sonnet-5-5"),
        [
            _tier("Standard", {"input": 2e-6, "output": 1e-5, "cache_read": 1e-7, "cache_write": 2.5e-6}, is_default=True),
            _tier("Large Context (>200K)", {"input": 4e-6, "output": 1.5e-5, "cache_read": 2e-7, "cache_write": 5e-6},
                  priority=1, conditions=[_cond_tokens(200_000)]),
        ],
    ),
    _entry(
        "claude-sonnet-4-6",
        _anthropic_pattern("claude-sonnet-4-6"),
        [
            _tier("Standard", {"input": 3e-6, "output": 1.5e-5, "cache_read": 3e-7, "cache_write": 3.75e-6}, is_default=True),
            _tier("Large Context (>200K)", {"input": 6e-6, "output": 2.25e-5, "cache_read": 6e-7, "cache_write": 7.5e-6},
                  priority=1, conditions=[_cond_tokens(200_000)]),
        ],
    ),
    _entry(
        "claude-sonnet-4-5",
        _anthropic_pattern("claude-sonnet-4-5", r"(?:-\d{8})?"),
        [
            _tier("Standard", {"input": 3e-6, "output": 1.5e-5, "cache_read": 3e-7, "cache_write": 3.75e-6}, is_default=True),
            _tier("Large Context (>200K)", {"input": 6e-6, "output": 2.25e-5, "cache_read": 6e-7, "cache_write": 7.5e-6},
                  priority=1, conditions=[_cond_tokens(200_000)]),
        ],
    ),
    _entry(
        "claude-sonnet-4",
        _anthropic_pattern("claude-sonnet-4", r"(?:-\d{8}|-latest)?"),
        [
            _tier("Standard", {"input": 3e-6, "output": 1.5e-5, "cache_read": 3e-7, "cache_write": 3.75e-6}, is_default=True),
            _tier("Large Context (>200K)", {"input": 6e-6, "output": 2.25e-5, "cache_read": 6e-7, "cache_write": 7.5e-6},
                  priority=1, conditions=[_cond_tokens(200_000)]),
        ],
    ),
    _entry(
        "claude-haiku-5-5",
        _anthropic_pattern("claude-haiku-5-5"),
        [
            _tier("Standard", {"input": 1e-7, "output": 5e-7, "cache_read": 1e-8, "cache_write": 1.25e-7}, is_default=True),
            _tier("Large Context (>100K)", {"input": 5e-7, "output": 2.5e-6, "cache_read": 5e-8, "cache_write": 6.25e-7},
                  priority=1, conditions=[_cond_tokens(100_000)]),
        ],
    ),
    _entry(
        "claude-haiku-4-5",
        _anthropic_pattern("claude-haiku-4-5", r"(?:-\d{8})?"),
        [
            _tier("Standard", {"input": 1e-6, "output": 5e-6, "cache_read": 1e-7, "cache_write": 1.25e-6}, is_default=True),
        ],
    ),
    _entry(
        "claude-3-7-sonnet",
        _anthropic_pattern("claude-3-7-sonnet", r"(?:-\d{8}|-latest)?"),
        [
            _tier("Standard", {"input": 3e-6, "output": 1.5e-5, "cache_read": 3e-7, "cache_write": 3.75e-6}, is_default=True),
        ],
    ),
    _entry(
        "claude-3-5-sonnet",
        _anthropic_pattern("claude-3-5-sonnet", r"(?:-\d{8}|-latest)?"),
        [
            _tier("Standard", {"input": 3e-6, "output": 1.5e-5, "cache_read": 3e-7, "cache_write": 3.75e-6}, is_default=True),
        ],
    ),
    _entry(
        "claude-3-5-haiku",
        _anthropic_pattern("claude-3-5-haiku", r"(?:-\d{8}|-latest)?"),
        [
            _tier("Standard", {"input": 8e-7, "output": 4e-6, "cache_read": 8e-8, "cache_write": 1e-6}, is_default=True),
        ],
    ),
    _entry(
        "claude-3-opus",
        _anthropic_pattern("claude-3-opus", r"(?:-\d{8}|-latest)?"),
        [
            _tier("Standard", {"input": 1.5e-5, "output": 7.5e-5, "cache_read": 1.5e-6, "cache_write": 1.875e-5}, is_default=True),
        ],
    ),
    _entry(
        "claude-3-haiku",
        _anthropic_pattern("claude-3-haiku", r"(?:-\d{8})?"),
        [
            _tier("Standard", {"input": 2.5e-7, "output": 1.25e-6, "cache_read": 3e-8, "cache_write": 3e-7}, is_default=True),
        ],
    ),

    # --- OpenAI GPT & Reasoning ---
    _entry(
        "gpt-5.4-pro",
        _openai_pattern("gpt-5.4-pro", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 3e-5, "output": 1.8e-4, "reasoning": 1.8e-4}, is_default=True),
            _tier("Flex · Large Context (>272K)", {"input": 3e-5, "output": 1.35e-4, "reasoning": 1.35e-4},
                  priority=1, conditions=[_cond_param("service_tier", ["flex"]), _cond_tokens(272_000, "(input)")]),
            _tier("Flex", {"input": 1.5e-5, "output": 9e-5, "reasoning": 9e-5},
                  priority=2, conditions=[_cond_param("service_tier", ["flex"])]),
            _tier("Large Context (>272K)", {"input": 6e-5, "output": 2.7e-4, "reasoning": 2.7e-4},
                  priority=3, conditions=[_cond_tokens(272_000, "(input)")]),
        ],
    ),
    _entry(
        "gpt-5.4-mini",
        _openai_pattern("gpt-5.4-mini", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 7.5e-7, "output": 4.5e-6, "cache_read": 7.5e-8, "cache_write": 7.5e-7, "reasoning": 4.5e-6}, is_default=True),
            _tier("Fast mode", {"input": 1.5e-6, "output": 9e-6, "cache_read": 1.5e-7, "cache_write": 1.5e-6, "reasoning": 9e-6},
                  priority=1, conditions=[_cond_param("service_tier", ["fast", "priority"])]),
            _tier("Flex", {"input": 3.75e-7, "output": 2.25e-6, "cache_read": 3.75e-8, "cache_write": 3.75e-7, "reasoning": 2.25e-6},
                  priority=2, conditions=[_cond_param("service_tier", ["flex"])]),
        ],
    ),
    _entry(
        "gpt-5.4-nano",
        _openai_pattern("gpt-5.4-nano", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 2e-7, "output": 1.25e-6, "cache_read": 2e-8, "cache_write": 2e-7, "reasoning": 1.25e-6}, is_default=True),
            _tier("Flex", {"input": 1e-7, "output": 6.25e-7, "cache_read": 1e-8, "cache_write": 1e-7, "reasoning": 6.25e-7},
                  priority=1, conditions=[_cond_param("service_tier", ["flex"])]),
        ],
    ),
    _entry(
        "gpt-5.4",
        _openai_pattern("gpt-5.4", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 2.5e-6, "output": 1.5e-5, "cache_read": 2.5e-7, "cache_write": 2.5e-6, "reasoning": 1.5e-5}, is_default=True),
            _tier("Flex · Large Context (>272K)", {"input": 2.5e-6, "output": 1.125e-5, "cache_read": 2.5e-7, "cache_write": 2.5e-6, "reasoning": 1.125e-5},
                  priority=1, conditions=[_cond_param("service_tier", ["flex"]), _cond_tokens(272_000, "(input|cache_write)")]),
            _tier("Fast mode", {"input": 5e-6, "output": 3e-5, "cache_read": 5e-7, "cache_write": 5e-6, "reasoning": 3e-5},
                  priority=2, conditions=[_cond_param("service_tier", ["fast", "priority"])]),
            _tier("Flex", {"input": 1.25e-6, "output": 7.5e-6, "cache_read": 1.3e-7, "cache_write": 1.25e-6, "reasoning": 7.5e-6},
                  priority=3, conditions=[_cond_param("service_tier", ["flex"])]),
            _tier("Large Context (>272K)", {"input": 5e-6, "output": 2.25e-5, "cache_read": 5e-7, "cache_write": 5e-6, "reasoning": 2.25e-5},
                  priority=4, conditions=[_cond_tokens(272_000, "(input|cache_write)")]),
        ],
    ),
    _entry(
        "gpt-5-mini",
        _openai_pattern("gpt-5-mini", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 2.5e-7, "output": 2e-6, "cache_read": 2.5e-8, "cache_write": 2.5e-7, "reasoning": 2e-6}, is_default=True),
            _tier("Fast mode", {"input": 4.5e-7, "output": 3.6e-6, "cache_read": 4.5e-8, "cache_write": 4.5e-7, "reasoning": 3.6e-6},
                  priority=1, conditions=[_cond_param("service_tier", ["fast", "priority"])]),
            _tier("Flex", {"input": 1.25e-7, "output": 1e-6, "cache_read": 1.25e-8, "cache_write": 1.25e-7, "reasoning": 1e-6},
                  priority=2, conditions=[_cond_param("service_tier", ["flex"])]),
        ],
    ),
    _entry(
        "gpt-5-nano",
        _openai_pattern("gpt-5-nano", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 5e-8, "output": 4e-7, "cache_read": 5e-9, "cache_write": 5e-8, "reasoning": 4e-7}, is_default=True),
        ],
    ),
    _entry(
        "gpt-5-pro",
        _openai_pattern("gpt-5-pro", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 1.5e-5, "output": 1.2e-4, "reasoning": 1.2e-4}, is_default=True),
        ],
    ),
    _entry(
        "gpt-5",
        _openai_pattern("gpt-5", r"(?:\.\d+(?:-codex)?|-\d{4}-\d{2}-\d{2}|-chat-latest)?"),
        [
            _tier("Standard", {"input": 1.25e-6, "output": 1e-5, "cache_read": 1.25e-7, "cache_write": 1.25e-6, "reasoning": 1e-5}, is_default=True),
            _tier("Fast mode", {"input": 2.5e-6, "output": 2e-5, "cache_read": 2.5e-7, "cache_write": 2.5e-6, "reasoning": 2e-5},
                  priority=1, conditions=[_cond_param("service_tier", ["fast", "priority"])]),
            _tier("Flex", {"input": 6.25e-7, "output": 5e-6, "cache_read": 6.25e-8, "cache_write": 6.25e-7, "reasoning": 5e-6},
                  priority=2, conditions=[_cond_param("service_tier", ["flex"])]),
        ],
    ),
    _entry(
        "gpt-4.1-mini",
        _openai_pattern("gpt-4.1-mini", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 4e-7, "output": 1.6e-6, "cache_read": 1e-7, "cache_write": 4e-7}, is_default=True),
            _tier("Fast mode", {"input": 7e-7, "output": 2.8e-6, "cache_read": 1.75e-7, "cache_write": 7e-7},
                  priority=1, conditions=[_cond_param("service_tier", ["fast", "priority"])]),
        ],
    ),
    _entry(
        "gpt-4.1-nano",
        _openai_pattern("gpt-4.1-nano", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 1e-7, "output": 4e-7, "cache_read": 2.5e-8, "cache_write": 1e-7}, is_default=True),
        ],
    ),
    _entry(
        "gpt-4.1",
        _openai_pattern("gpt-4.1", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 2e-6, "output": 8e-6, "cache_read": 5e-7, "cache_write": 2e-6}, is_default=True),
            _tier("Fast mode", {"input": 3.5e-6, "output": 1.4e-5, "cache_read": 8.75e-7, "cache_write": 3.5e-6},
                  priority=1, conditions=[_cond_param("service_tier", ["fast", "priority"])]),
        ],
    ),
    _entry(
        "gpt-4o-mini",
        _openai_pattern("gpt-4o-mini", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 1.5e-7, "output": 6e-7, "cache_read": 7.5e-8, "cache_write": 1.5e-7}, is_default=True),
            _tier("Fast mode", {"input": 2.5e-7, "output": 1e-6, "cache_read": 1.25e-7, "cache_write": 2.5e-7},
                  priority=1, conditions=[_cond_param("service_tier", ["fast", "priority"])]),
        ],
    ),
    _entry(
        "gpt-4o",
        _openai_pattern("gpt-4o", r"(?:-\d{4}-\d{2}-\d{2}|-latest)?"),
        [
            _tier("Standard", {"input": 2.5e-6, "output": 1e-5, "cache_read": 1.25e-6, "cache_write": 2.5e-6}, is_default=True),
            _tier("Fast mode", {"input": 4.25e-6, "output": 1.7e-5, "cache_read": 2.125e-6, "cache_write": 4.25e-6},
                  priority=1, conditions=[_cond_param("service_tier", ["fast", "priority"])]),
        ],
    ),
    _entry(
        "o4-mini",
        _openai_pattern("o4-mini", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 1.1e-6, "output": 4.4e-6, "cache_read": 2.75e-7, "cache_write": 1.1e-6, "reasoning": 4.4e-6}, is_default=True),
            _tier("Fast mode", {"input": 2e-6, "output": 8e-6, "cache_read": 5e-7, "cache_write": 2e-6, "reasoning": 8e-6},
                  priority=1, conditions=[_cond_param("service_tier", ["fast", "priority"])]),
            _tier("Flex", {"input": 5.5e-7, "output": 2.2e-6, "cache_read": 1.38e-7, "cache_write": 5.5e-7, "reasoning": 2.2e-6},
                  priority=2, conditions=[_cond_param("service_tier", ["flex"])]),
        ],
    ),
    _entry(
        "o3-mini",
        _openai_pattern("o3-mini", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 1.1e-6, "output": 4.4e-6, "cache_read": 5.5e-7, "cache_write": 1.1e-6, "reasoning": 4.4e-6}, is_default=True),
        ],
    ),
    _entry(
        "o3-pro",
        _openai_pattern("o3-pro", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 2e-5, "output": 8e-5, "reasoning": 8e-5}, is_default=True),
        ],
    ),
    _entry(
        "o3",
        _openai_pattern("o3", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 2e-6, "output": 8e-6, "cache_read": 5e-7, "cache_write": 2e-6, "reasoning": 8e-6}, is_default=True),
            _tier("Fast mode", {"input": 3.5e-6, "output": 1.4e-5, "cache_read": 8.75e-7, "cache_write": 3.5e-6, "reasoning": 1.4e-5},
                  priority=1, conditions=[_cond_param("service_tier", ["fast", "priority"])]),
            _tier("Flex", {"input": 1e-6, "output": 4e-6, "cache_read": 2.5e-7, "cache_write": 1e-6, "reasoning": 4e-6},
                  priority=2, conditions=[_cond_param("service_tier", ["flex"])]),
        ],
    ),
    _entry(
        "o1-mini",
        _openai_pattern("o1-mini", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 1.1e-6, "output": 4.4e-6, "cache_read": 5.5e-7, "cache_write": 1.1e-6, "reasoning": 4.4e-6}, is_default=True),
        ],
    ),
    _entry(
        "o1-pro",
        _openai_pattern("o1-pro", r"(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 1.5e-4, "output": 6e-4, "reasoning": 6e-4}, is_default=True),
        ],
    ),
    _entry(
        "o1",
        _openai_pattern("o1", r"(?:-preview)?(?:-\d{4}-\d{2}-\d{2})?"),
        [
            _tier("Standard", {"input": 1.5e-5, "output": 6e-5, "cache_read": 7.5e-6, "cache_write": 1.5e-5, "reasoning": 6e-5}, is_default=True),
        ],
    ),

    # --- Google Gemini ---
    _entry(
        "gemini-3-pro-preview",
        _google_pattern("gemini-3", r"(?:\.1)?-pro(?:-preview)?(?:-customtools)?"),
        [
            _tier("Standard", {"input": 2e-6, "output": 1.2e-5, "cache_read": 2e-7, "reasoning": 1.2e-5}, is_default=True),
            _tier("Priority Large Context (>200K)", {"input": 7.2e-6, "output": 3.24e-5, "cache_read": 7.2e-7, "reasoning": 3.24e-5},
                  priority=1, conditions=[_cond_param("service_tier", ["priority", "ON_DEMAND_PRIORITY"]), _cond_tokens(200_000)]),
            _tier("Priority", {"input": 3.6e-6, "output": 2.16e-5, "cache_read": 3.6e-7, "reasoning": 2.16e-5},
                  priority=2, conditions=[_cond_param("service_tier", ["priority", "ON_DEMAND_PRIORITY"])]),
            _tier("Large Context (>200K)", {"input": 4e-6, "output": 1.8e-5, "cache_read": 4e-7, "reasoning": 1.8e-5},
                  priority=3, conditions=[_cond_tokens(200_000)]),
        ],
    ),
    _entry(
        "gemini-3-flash",
        _provider_pattern("google(?:ai)?|vertex_ai", r"gemini-3(?:\.[5678])?-flash(?:-preview)?(?:@[a-zA-Z0-9._-]+)?"),
        [
            _tier("Standard", {"input": 7.5e-7, "output": 3.75e-6, "cache_read": 7.5e-8, "reasoning": 3.75e-6}, is_default=True),
            _tier("Priority", {"input": 1.35e-6, "output": 6.75e-6, "cache_read": 1.35e-7, "reasoning": 6.75e-6},
                  priority=1, conditions=[_cond_param("service_tier", ["priority", "ON_DEMAND_PRIORITY"])]),
            _tier("Flex", {"input": 3.75e-7, "output": 1.875e-6, "cache_read": 3.75e-8, "reasoning": 1.875e-6},
                  priority=2, conditions=[_cond_param("service_tier", ["flex", "ON_DEMAND_FLEX"])]),
        ],
    ),
    _entry(
        "gemini-2.5-pro",
        _google_pattern("gemini-2.5-pro"),
        [
            _tier("Standard", {"input": 1.25e-6, "output": 1e-5, "cache_read": 1.25e-7, "reasoning": 1e-5}, is_default=True),
            _tier("Priority Large Context (>200K)", {"input": 4.5e-6, "output": 2.7e-5, "cache_read": 4.5e-7, "reasoning": 2.7e-5},
                  priority=1, conditions=[_cond_param("service_tier", ["priority", "ON_DEMAND_PRIORITY"]), _cond_tokens(200_000)]),
            _tier("Priority", {"input": 2.25e-6, "output": 1.8e-5, "cache_read": 2.25e-7, "reasoning": 1.8e-5},
                  priority=2, conditions=[_cond_param("service_tier", ["priority", "ON_DEMAND_PRIORITY"])]),
            _tier("Large Context (>200K)", {"input": 2.5e-6, "output": 1.5e-5, "cache_read": 2.5e-7, "reasoning": 1.5e-5},
                  priority=3, conditions=[_cond_tokens(200_000)]),
        ],
    ),
    _entry(
        "gemini-2.5-flash-lite",
        _google_pattern("gemini-2.5-flash-lite"),
        [
            _tier("Standard", {"input": 1e-7, "output": 4e-7, "cache_read": 1e-8, "reasoning": 4e-7}, is_default=True),
        ],
    ),
    _entry(
        "gemini-2.5-flash",
        _google_pattern("gemini-2.5-flash"),
        [
            _tier("Standard", {"input": 3e-7, "output": 2.5e-6, "cache_read": 3e-8, "reasoning": 2.5e-6}, is_default=True),
            _tier("Priority", {"input": 5.4e-7, "output": 4.5e-6, "cache_read": 5.4e-8, "reasoning": 4.5e-6},
                  priority=1, conditions=[_cond_param("service_tier", ["priority", "ON_DEMAND_PRIORITY"])]),
        ],
    ),
    _entry(
        "gemini-2.0-flash",
        _provider_pattern("google(?:ai)?|vertex_ai", r"gemini-2\.0-flash(?:-\d+)?(?:@[a-zA-Z0-9._-]+)?"),
        [
            _tier("Standard", {"input": 1e-7, "output": 4e-7, "cache_read": 2.5e-8}, is_default=True),
        ],
    ),

    # --- DeepSeek ---
    _entry(
        "deepseek-reasoner",
        _provider_pattern("deepseek", r"deepseek-(?:reasoner|r1(?:-[a-z0-9-]+)?)"),
        [
            _tier("Standard", {"input": 5.5e-7, "output": 2.19e-6, "cache_read": 1.4e-7, "reasoning": 2.19e-6}, is_default=True),
        ],
    ),
    _entry(
        "deepseek-chat",
        _provider_pattern("deepseek", r"deepseek-(?:chat|v3(?:-[a-z0-9-]+)?|coder)"),
        [
            _tier("Standard", {"input": 2.7e-7, "output": 1.1e-6, "cache_read": 7e-8}, is_default=True),
        ],
    ),

    # --- Mistral ---
    _entry(
        "mistral-large",
        _provider_pattern("mistral(?:ai)?", r"mistral-large(?:-[a-z0-9.-]+)?"),
        [
            _tier("Standard", {"input": 2e-6, "output": 6e-6}, is_default=True),
        ],
    ),
    _entry(
        "mistral-small",
        _provider_pattern("mistral(?:ai)?", r"(?:mistral-small|ministral|codestral)(?:-[a-z0-9.-]+)?"),
        [
            _tier("Standard", {"input": 2e-7, "output": 6e-7}, is_default=True),
        ],
    ),

    # --- xAI Grok ---
    _entry(
        "grok-4",
        _provider_pattern("xai|x-ai", r"grok-4(?:-[a-z0-9.-]+)?"),
        [
            _tier("Standard", {"input": 3e-6, "output": 1.5e-5, "cache_read": 7.5e-7, "reasoning": 1.5e-5}, is_default=True),
            _tier("Large Context (>128K)", {"input": 6e-6, "output": 3e-5, "cache_read": 1.5e-6, "reasoning": 3e-5},
                  priority=1, conditions=[_cond_tokens(128_000)]),
        ],
    ),
    _entry(
        "grok-3-mini",
        _provider_pattern("xai|x-ai", r"grok-3-mini(?:-[a-z0-9.-]+)?"),
        [
            _tier("Standard", {"input": 3e-7, "output": 5e-7, "cache_read": 7.5e-8, "reasoning": 5e-7}, is_default=True),
        ],
    ),
    _entry(
        "grok-3",
        _provider_pattern("xai|x-ai", r"grok-3(?:-[a-z0-9.-]+)?"),
        [
            _tier("Standard", {"input": 3e-6, "output": 1.5e-5, "cache_read": 7.5e-7}, is_default=True),
        ],
    ),

    # --- Groq / Llama / OpenRouter / Bedrock Llama ---
    _entry(
        "llama-3.3-70b",
        _provider_pattern("groq|meta-llama|bedrock", r"(?:(?:us|eu)\.)?(?:meta\.)?llama-?3(?:\.|-)3-70b(?:-[a-z0-9.:-]+)?"),
        [
            _tier("Standard", {"input": 5.9e-7, "output": 7.9e-7}, is_default=True),
        ],
    ),
    _entry(
        "llama-3.1-8b",
        _provider_pattern("groq|meta-llama|bedrock", r"(?:(?:us|eu)\.)?(?:meta\.)?llama-?3(?:\.|-)1-8b(?:-[a-z0-9.:-]+)?"),
        [
            _tier("Standard", {"input": 5e-8, "output": 8e-8}, is_default=True),
        ],
    ),
]


def _normalize_price_map(raw: Dict[str, Any], per_million: bool = False) -> Dict[str, float]:
    """Map Langfuse / Omni price keys onto canonical keys (`input`, `output`, `cache_read`, `cache_write`, `reasoning`)."""
    scale = 1e-6 if per_million else 1.0
    aliases = {
        "input": "input",
        "input_tokens": "input",
        "prompt_token_count": "input",
        "output": "output",
        "output_tokens": "output",
        "candidates_token_count": "output",
        "cache_read": "cache_read",
        "cacheRead": "cache_read",
        "input_cache_read": "cache_read",
        "input_cached_tokens": "cache_read",
        "cache_read_input_tokens": "cache_read",
        "cached_content_token_count": "cache_read",
        "cache_write": "cache_write",
        "cacheWrite": "cache_write",
        "input_cache_creation": "cache_write",
        "cache_write_tokens": "cache_write",
        "input_cache_write_tokens": "cache_write",
        "cache_creation_input_tokens": "cache_write",
        "reasoning": "reasoning",
        "reasoning_tokens": "reasoning",
        "output_reasoning": "reasoning",
        "output_reasoning_tokens": "reasoning",
        "thoughtsTokenCount": "reasoning",
    }
    out: Dict[str, float] = {}
    for k, v in (raw or {}).items():
        canon = aliases.get(k)
        if canon and isinstance(v, (int, float)):
            out.setdefault(canon, float(v) * scale)
    return out


def _coerce_custom_entry(raw: Dict[str, Any], fallback_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    name = str(raw.get("model_name") or raw.get("modelName") or fallback_name or "").strip()
    pattern = str(raw.get("match_pattern") or raw.get("matchPattern") or "").strip()
    if not pattern and name:
        pattern = rf"(?i)^(?:[^/]+/)?{re.escape(name)}$"
    if not pattern:
        return None
    per_million = bool(raw.get("per_million") or raw.get("perMillion"))
    raw_tiers = raw.get("pricing_tiers") or raw.get("pricingTiers")
    tiers: List[Dict[str, Any]] = []
    if isinstance(raw_tiers, list) and raw_tiers:
        for i, t in enumerate(raw_tiers):
            if not isinstance(t, dict):
                continue
            tiers.append({
                "name": str(t.get("name") or ("Standard" if i == 0 else f"Tier {i}")),
                "is_default": bool(t.get("is_default", t.get("isDefault", i == 0))),
                "priority": int(t.get("priority", 0 if i == 0 else i)),
                "conditions": list(t.get("conditions") or []),
                "prices": _normalize_price_map(t.get("prices") or {}, per_million=per_million),
            })
    else:
        prices = _normalize_price_map(raw.get("prices") or raw, per_million=per_million)
        tiers.append(_tier("Standard", prices, priority=0, is_default=True))
    try:
        compiled = re.compile(pattern)
    except re.error:
        return None
    return {
        "model_name": name or pattern,
        "match_pattern": pattern,
        "_re": compiled,
        "pricing_tiers": tiers,
    }


def load_pricing_overrides(agent_dir: Optional[Any]) -> List[Dict[str, Any]]:
    """Load optional `<agent-dir>/pricing.json` overrides (cached by mtime)."""
    if not agent_dir:
        return []
    path = Path(agent_dir) / "pricing.json"
    if not path.is_file():
        return []
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return []
    key = str(path)
    cached = _CACHE_LOCK_FREE.get(key)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries: List[Dict[str, Any]] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                e = _coerce_custom_entry(item)
                if e:
                    entries.append(e)
    elif isinstance(data, dict):
        items = data.get("models") if isinstance(data.get("models"), list) else None
        if items is not None:
            for item in items:
                if isinstance(item, dict):
                    e = _coerce_custom_entry(item)
                    if e:
                        entries.append(e)
        else:
            for name, spec in data.items():
                if isinstance(spec, dict):
                    e = _coerce_custom_entry(spec, fallback_name=str(name))
                    if e:
                        entries.append(e)
    _CACHE_LOCK_FREE[key] = (mtime, entries)
    return entries


def normalize_usage(usage: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """Normalize Omni / OpenAI / Anthropic / Gemini usage dicts to canonical integer buckets."""
    u = usage or {}

    def first(*keys: str) -> int:
        for k in keys:
            v = u.get(k)
            if v is not None and isinstance(v, (int, float)):
                return max(0, int(v))
        return 0

    return {
        "input": first("input", "input_tokens", "prompt_tokens", "promptTokenCount"),
        "output": first("output", "output_tokens", "completion_tokens", "candidatesTokenCount"),
        "cache_read": first(
            "cache_read", "cacheRead", "input_cache_read", "input_cached_tokens",
            "cache_read_input_tokens", "cached_content_token_count",
        ),
        "cache_write": first(
            "cache_write", "cacheWrite", "input_cache_creation", "cache_creation_input_tokens",
            "cache_write_tokens", "input_cache_write_tokens",
        ),
        "reasoning": first(
            "reasoning", "reasoning_tokens", "reasoningTokens",
            "output_reasoning", "output_reasoning_tokens", "thoughtsTokenCount",
        ),
    }


def _evaluate_condition(
    cond: Dict[str, Any],
    usage_for_match: Dict[str, int],
    model_parameters: Dict[str, Any],
    metadata: Dict[str, Any],
) -> bool:
    if "source" in cond:
        bag = model_parameters if cond["source"] == "model_parameters" else metadata
        key = str(cond.get("key") or "")
        if key not in bag:
            return False
        val = str(bag[key])
        op = cond.get("operator", "in")
        values = [str(v) for v in (cond.get("values") or [])]
        if op == "in":
            return val in values
        if op in ("eq", "equals"):
            return val == str(cond.get("value", ""))
        return False
    pattern = str(cond.get("usageDetailPattern") or "")
    if not pattern:
        return False
    flags = 0 if cond.get("caseSensitive") else re.IGNORECASE
    try:
        rx = re.compile(pattern, flags)
    except re.error:
        return False
    total = sum(v for k, v in usage_for_match.items() if rx.search(k))
    thresh = float(cond.get("value", 0))
    op = cond.get("operator", "gt")
    if op == "gt":
        return total > thresh
    if op == "gte":
        return total >= thresh
    if op == "lt":
        return total < thresh
    if op == "lte":
        return total <= thresh
    if op == "eq":
        return total == thresh
    if op == "neq":
        return total != thresh
    return False


def _select_tier(
    tiers: List[Dict[str, Any]],
    usage_details: Dict[str, int],
    model_parameters: Optional[Dict[str, Any]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    if not tiers:
        return None
    # Keys designed so Langfuse patterns `(input|prompt|cached)`, `(input|cache_write)`, `(input|cache_read)` stay disjoint.
    usage_for_match = {
        "input": usage_details["input"],
        "output": usage_details["output"],
        "cache_read_cached": usage_details["cache_read"],
        "cache_write": usage_details["cache_write"],
        "output_reasoning": usage_details["reasoning"],
    }
    mp = {str(k): v for k, v in (model_parameters or {}).items() if v is not None}
    md = {str(k): v for k, v in (metadata or {}).items() if v is not None}
    non_default = sorted((t for t in tiers if not t.get("is_default")), key=lambda t: int(t.get("priority", 0)))
    for tier in non_default:
        conds = tier.get("conditions") or []
        if conds and all(_evaluate_condition(c, usage_for_match, mp, md) for c in conds):
            return tier
    for tier in tiers:
        if tier.get("is_default"):
            return tier
    return tiers[0]


def match_model_price(
    model_id: Optional[str],
    usage: Optional[Dict[str, Any]],
    provider: Optional[str] = None,
    agent_dir: Optional[Any] = None,
    model_parameters: Optional[Dict[str, Any]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve `model_id` (optionally prefixed by `provider`) and return usage + itemized costs."""
    usage_details = normalize_usage(usage)
    zero_costs = {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0, "reasoning": 0.0, "total": 0.0}
    mid = str(model_id or "").strip()
    if not mid:
        return {"usage_details": usage_details, "cost_details": zero_costs, "matched_model": None, "matched_tier": None}

    candidates = []
    prov = str(provider or "").strip()
    if prov and not mid.lower().startswith(prov.lower() + "/"):
        candidates.append(f"{prov}/{mid}")
    candidates.append(mid)

    catalog = load_pricing_overrides(agent_dir) + DEFAULT_MODEL_PRICES
    matched_entry: Optional[Dict[str, Any]] = None
    for cand in candidates:
        for entry in catalog:
            if entry["_re"].match(cand):
                matched_entry = entry
                break
        if matched_entry is not None:
            break

    if matched_entry is None:
        return {"usage_details": usage_details, "cost_details": zero_costs, "matched_model": None, "matched_tier": None}

    tier = _select_tier(matched_entry["pricing_tiers"], usage_details, model_parameters=model_parameters, metadata=metadata)
    prices = (tier or {}).get("prices") or {}
    cost_details: Dict[str, float] = {}
    for bucket in ("input", "output", "cache_read", "cache_write", "reasoning"):
        cost_details[bucket] = round(usage_details[bucket] * float(prices.get(bucket, 0.0)), 10)
    cost_details["total"] = round(sum(cost_details.values()), 10)
    return {
        "usage_details": usage_details,
        "cost_details": cost_details,
        "matched_model": matched_entry["model_name"],
        "matched_tier": (tier or {}).get("name"),
    }
