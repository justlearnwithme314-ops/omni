"""Dynamic model catalog discovery & last-known-good caching (Antigravity, Google, Anthropic, OpenAI-compat).

Supports:
- `google-antigravity` via Cloud Code Assist `POST /v1internal:fetchAvailableModels` (normalizing & grouping
  `*-low|medium|high|xhigh|minimal|thinking|tiered` variants into single public model entries with `wireVariants`)
- Extension-registered providers implementing `refreshModels(context)` (such as `plugins/pi/pi-antigravity`)
- `google` Generative Language API (`/models`), `anthropic` (`/v1/models`), and OpenAI-compatible (`/models`)
- Atomic last-known-good disk cache in `<agent-dir>/model-catalog-cache.json` with configurable TTL
  (`OMNI_MODEL_CATALOG_TTL_SECONDS`, default 4h) and offline guards (`PI_OFFLINE`, `OMNI_OFFLINE`).
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_TTL_SECONDS = 4 * 3600
DISCOVERY_TIMEOUT = 8.0
CACHE_FILE = "model-catalog-cache.json"
MODELS_STORE_FILE = "models-store.json"

ANTIGRAVITY_ENDPOINTS = (
    "https://daily-cloudcode-pa.googleapis.com",
    "https://daily-cloudcode-pa.sandbox.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
)

_THINKING_SUFFIXES: Tuple[Tuple[str, str], ...] = (
    ("extra-high", "xhigh"),
    ("extra-low", "low"),
    ("xhigh", "xhigh"),
    ("thinking", "high"),
    ("minimal", "minimal"),
    ("medium", "medium"),
    ("high", "high"),
    ("low", "low"),
)
_DISPLAY_LEVEL_RE = (
    (re.compile(r"\(\s*extra\s*high\s*\)", re.I), "xhigh"),
    (re.compile(r"\(\s*extra\s*low\s*\)", re.I), "low"),
    (re.compile(r"\(\s*xhigh\s*\)", re.I), "xhigh"),
    (re.compile(r"\(\s*thinking\s*\)", re.I), "high"),
    (re.compile(r"\(\s*minimal\s*\)", re.I), "minimal"),
    (re.compile(r"\(\s*medium\s*\)", re.I), "medium"),
    (re.compile(r"\(\s*high\s*\)", re.I), "high"),
    (re.compile(r"\(\s*low\s*\)", re.I), "low"),
)
_SKIP_ID_RE = re.compile(r"^(?:MODEL_|chat_|tab_)", re.I)
_VALID_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*$", re.I)


def catalog_ttl_seconds() -> float:
    raw = os.environ.get("OMNI_MODEL_CATALOG_TTL_SECONDS") or os.environ.get("ANTIGRAVITY_CATALOG_REFRESH_INTERVAL_MS")
    if not raw:
        return float(DEFAULT_TTL_SECONDS)
    try:
        val = float(raw)
        if os.environ.get("OMNI_MODEL_CATALOG_TTL_SECONDS") is None:
            val = val / 1000.0
        return max(0.0, val)
    except ValueError:
        return float(DEFAULT_TTL_SECONDS)


def is_offline() -> bool:
    return ("PI_OFFLINE" in os.environ and os.environ.get("PI_OFFLINE") != "0") or (
        os.environ.get("OMNI_OFFLINE", "").lower() in ("1", "true", "yes")
    )


def _http_json(url: str, *, method: str = "GET", body: Optional[Dict[str, Any]] = None,
               headers: Optional[Dict[str, str]] = None, timeout: float = DISCOVERY_TIMEOUT) -> Tuple[int, Any, str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Accept": "application/json", **(headers or {})}
    if data is not None and "Content-Type" not in hdrs:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            txt = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, (json.loads(txt) if txt.strip() else {}), txt
            except ValueError:
                return resp.status, None, txt
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        return e.code, None, txt
    except urllib.error.URLError as e:
        raise RuntimeError(f"request to {url} failed: {e.reason}") from None


# ================================================================================================ Cache Store
def load_cached_catalog(agent_dir: Path) -> Dict[str, Dict[str, Any]]:
    path = Path(agent_dir) / CACHE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cached_provider(agent_dir: Path, provider: str, models: List[Dict[str, Any]]) -> None:
    if not models:
        return
    p = Path(agent_dir) / CACHE_FILE
    data = load_cached_catalog(agent_dir)
    data[provider] = {"checkedAt": time.time(), "models": list(models)}
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def load_models_store(agent_dir: Path) -> Dict[str, Any]:
    path = Path(agent_dir) / MODELS_STORE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_models_store(agent_dir: Path, store: Dict[str, Any]) -> None:
    p = Path(agent_dir) / MODELS_STORE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


# ================================================================================================ Antigravity Normalization
# OMP `catalog/src/discovery/antigravity.ts`: ids the backend lists but never serves
ANTIGRAVITY_DISCOVERY_DENYLIST = {"chat_20706", "chat_23310", "gemini-2.5-pro"}


def _is_selectable_antigravity_id(rid: str, info: Any) -> bool:
    if not rid or not _VALID_ID_RE.match(rid) or _SKIP_ID_RE.match(rid) or rid in ANTIGRAVITY_DISCOVERY_DENYLIST:
        return False
    # rows the backend marks unavailable are listed but answer 404 "Requested entity was not found"
    if isinstance(info, dict) and info.get("disabled") is True:
        return False
    if "image" in rid.lower():
        return False
    if isinstance(info, dict):
        if info.get("isInternal") is True or info.get("apiProvider") == "API_PROVIDER_INTERNAL":
            return False
        label = str(info.get("displayName") or info.get("label") or info.get("name") or "")
        if "image" in label.lower():
            return False
    return True


def _parse_thinking_suffix(rid: str) -> Tuple[str, Optional[str]]:
    low = rid.lower()
    for suf, lvl in _THINKING_SUFFIXES:
        marker = "-" + suf
        if low.endswith(marker) and len(rid) > len(marker):
            return rid[:-len(marker)], lvl
    return rid, None


def _level_from_display(label: str) -> Optional[str]:
    if not label:
        return None
    for pat, lvl in _DISPLAY_LEVEL_RE:
        if pat.search(label):
            return lvl
    return None


def _clean_display_name(raw: str, public_id: str) -> str:
    base = raw or public_id.replace("-", " ").title()
    for pat, _ in _DISPLAY_LEVEL_RE:
        base = pat.sub("", base)
    base = re.sub(r"\s*\(\s*\)\s*", " ", base).strip()
    if "(antigravity)" not in base.lower():
        base = f"{base} (Antigravity)"
    return base


def _recommended_ids(agent_model_sorts: Any) -> Optional[set]:
    if not isinstance(agent_model_sorts, list) or not agent_model_sorts:
        return None
    ids = set()
    for sort in agent_model_sorts:
        if not isinstance(sort, dict):
            continue
        for grp in sort.get("groups") or []:
            if isinstance(grp, dict):
                for mid in grp.get("modelIds") or []:
                    if isinstance(mid, str) and mid:
                        ids.add(mid)
    return ids or None


# OMP `antigravityWireProfileOf`: fetchAvailableModels `thinkingLevel` -> wire thinkingConfig.thinkingLevel
_ANTIGRAVITY_THINKING_LEVELS = {1: "LOW", 2: "MEDIUM", 3: "HIGH"}


def antigravity_wire_profile(info: Dict[str, Any]) -> Dict[str, Any]:
    """The request constants the native client takes from one roster row: the `model_enum` label, the fixed output
    cap and the SKU's thinking setting (empty when the row has none)."""
    out: Dict[str, Any] = {}
    if isinstance(info.get("model"), str) and info["model"]:
        out["modelEnum"] = info["model"]
    if isinstance(info.get("maxOutputTokens"), (int, float)) and info["maxOutputTokens"] > 0:
        out["maxOutputTokens"] = int(info["maxOutputTokens"])
    lvl = _ANTIGRAVITY_THINKING_LEVELS.get(info.get("thinkingLevel")) if isinstance(info.get("thinkingLevel"), int) else None
    if lvl:
        out["thinkingLevel"] = lvl
    if isinstance(info.get("thinkingBudget"), (int, float)):
        out["thinkingBudget"] = int(info["thinkingBudget"])
    return out


def build_antigravity_models(
    raw_models: Dict[str, Any],
    agent_model_sorts: Any = None,
    *,
    base_url: str = "https://daily-cloudcode-pa.googleapis.com",
    provider: str = "google-antigravity",
) -> List[Dict[str, Any]]:
    """Normalize Antigravity `fetchAvailableModels` response into Pi-compatible `Model` dicts."""
    if not isinstance(raw_models, dict) or not raw_models:
        return []
    rec_ids = _recommended_ids(agent_model_sorts)

    def _collect(filter_ids: Optional[set]) -> Dict[str, Dict[str, Any]]:
        groups: Dict[str, Dict[str, Any]] = {}
        for rid, info in raw_models.items():
            if not _is_selectable_antigravity_id(rid, info):
                continue
            if filter_ids is not None and rid not in filter_ids:
                continue
            info_dict = info if isinstance(info, dict) else {}
            display = str(info_dict.get("displayName") or info_dict.get("label") or info_dict.get("name") or "").strip()

            if rid.endswith("-tiered"):
                public_id = rid[:-len("-tiered")]
                lvl: Optional[str] = None
                is_unsuffixed = True
            else:
                public_id, suffix_lvl = _parse_thinking_suffix(rid)
                lvl = _level_from_display(display) or suffix_lvl
                is_unsuffixed = lvl is None

            g = groups.setdefault(public_id, {
                "id": public_id,
                "variants": {},
                "profiles": {},
                "unsuffixed": None,
                "display_names": [],
                "supports_thinking": None,
                "supports_images": None,
                "context_window": None,
                "max_tokens": None,
            })
            if display:
                g["display_names"].append(display)
            cw = info_dict.get("maxTokens")
            if isinstance(cw, int) and cw > 0:
                g["context_window"] = min(g["context_window"], cw) if g["context_window"] else cw
            mo = info_dict.get("maxOutputTokens")
            if isinstance(mo, int) and mo > 0:
                g["max_tokens"] = min(g["max_tokens"], mo) if g["max_tokens"] else mo
            if info_dict.get("supportsThinking") is True:
                g["supports_thinking"] = True
            elif info_dict.get("supportsThinking") is False and g["supports_thinking"] is not True:
                g["supports_thinking"] = False
            if info_dict.get("supportsImages") is False:
                g["supports_images"] = False
            elif info_dict.get("supportsImages") is True and g["supports_images"] is None:
                g["supports_images"] = True

            profile = antigravity_wire_profile(info_dict)
            if profile:
                g["profiles"][rid] = profile
            if lvl:
                g["variants"][lvl] = rid
            elif is_unsuffixed and g["unsuffixed"] is None:
                g["unsuffixed"] = rid
        return groups

    # OMP lists every row that is not disabled, internal or denylisted; "recommended" only orders Antigravity's own
    # picker, and filtering by it hides models the account can use (e.g. gemini-3.8-flash-tiered)
    groups = _collect(None)

    models: List[Dict[str, Any]] = []
    for public_id in sorted(groups):
        g = groups[public_id]
        variants = dict(g["variants"])
        if g["unsuffixed"]:
            variants.setdefault("default", g["unsuffixed"])
        has_thinking_variants = any(k != "default" for k in variants)
        if g["supports_thinking"] is False and not has_thinking_variants:
            reasoning = False
        elif g["supports_thinking"] is True or has_thinking_variants:
            reasoning = True
        else:
            reasoning = bool(re.search(r"gemini|claude|opus|sonnet|gpt-oss", public_id, re.I))

        models.append({
            "id": public_id,
            "name": _clean_display_name(g["display_names"][0] if g["display_names"] else "", public_id),
            "provider": provider,
            "api": "google-antigravity",
            "baseUrl": base_url.rstrip("/"),
            "reasoning": reasoning,
            "input": ["text", "image"] if g["supports_images"] is not False else ["text"],
            "contextWindow": int(g["context_window"] or (400_000 if "claude" in public_id.lower() else 1_048_576)),
            "maxTokens": int(g["max_tokens"] or 65_536),
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            "wireVariants": variants,
            **({"wireProfiles": g["profiles"]} if g["profiles"] else {}),
            "source": "discovered",
        })
    return models


# ================================================================================================ Provider Fetchers
def _extract_antigravity_creds(token_or_key: str, default_project: str = "aicode-consumers") -> Tuple[str, str]:
    raw = str(token_or_key or "").strip()
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and obj.get("token"):
                return str(obj["token"]), str(obj.get("projectId") or default_project or "aicode-consumers")
        except ValueError:
            pass
    return raw, default_project or "aicode-consumers"


def _antigravity_endpoint_candidates(base_url: str = "") -> Tuple[str, ...]:
    env_url = (os.environ.get("OMNI_ANTIGRAVITY_BASE_URL") or "").strip().rstrip("/")
    if env_url:
        return (env_url,)
    explicit = (base_url or "").strip().rstrip("/")
    if explicit and explicit not in ANTIGRAVITY_ENDPOINTS:
        return (explicit,) + ANTIGRAVITY_ENDPOINTS
    return ANTIGRAVITY_ENDPOINTS


def fetch_google_antigravity_models(
    token: str,
    project_id: str = "aicode-consumers",
    base_url: str = "",
) -> List[Dict[str, Any]]:
    access, proj = _extract_antigravity_creds(token, project_id)
    from .oauth import antigravity_headers
    headers = antigravity_headers(access)
    if os.environ.get("OMNI_ANTIGRAVITY_USER_AGENT"):
        headers["User-Agent"] = os.environ["OMNI_ANTIGRAVITY_USER_AGENT"]
    last_err = "no response from Antigravity endpoints"
    for endpoint in _antigravity_endpoint_candidates(base_url):
        url = f"{endpoint}/v1internal:fetchAvailableModels"
        try:
            status, data, txt = _http_json(url, method="POST", body={"project": proj} if proj else {}, headers=headers)
        except Exception as exc:
            last_err = str(exc)
            continue
        if status >= 400 or not isinstance(data, dict):
            last_err = f"HTTP {status}: {txt[:200]}"
            continue
        raw_models = data.get("models")
        if isinstance(raw_models, dict) and raw_models:
            built = build_antigravity_models(raw_models, data.get("agentModelSorts"), base_url=endpoint)
            if built:
                return built
        last_err = "empty model catalog"
    raise RuntimeError(f"google-antigravity discovery failed ({last_err})")


def fetch_google_models(api_key: str, base_url: str = "https://generativelanguage.googleapis.com/v1beta") -> List[Dict[str, Any]]:
    base = (base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
    url = f"{base}/models?key={urllib.parse.quote(api_key)}"
    status, data, txt = _http_json(url)
    if status >= 400 or not isinstance(data, dict):
        raise RuntimeError(f"google discovery HTTP {status}: {txt[:200]}")
    out: List[Dict[str, Any]] = []
    for item in data.get("models") or []:
        if not isinstance(item, dict):
            continue
        methods = item.get("supportedGenerationMethods") or []
        if methods and "generateContent" not in methods:
            continue
        mid = str(item.get("name") or "").removeprefix("models/")
        if not mid or "embedding" in mid.lower():
            continue
        out.append({
            "id": mid,
            "name": str(item.get("displayName") or mid),
            "provider": "google",
            "api": "google-generative-ai",
            "baseUrl": base,
            "reasoning": bool(item.get("thinking", "2.5" in mid or "3" in mid)),
            "input": ["text", "image"],
            "contextWindow": int(item.get("inputTokenLimit") or 1_048_576),
            "maxTokens": int(item.get("outputTokenLimit") or 65_536),
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            "source": "discovered",
        })
    return out


def fetch_anthropic_models(
    api_key: str,
    base_url: str = "https://api.anthropic.com",
    *,
    is_oauth: bool = False,
) -> List[Dict[str, Any]]:
    base = (base_url or "https://api.anthropic.com").rstrip("/")
    headers = {"anthropic-version": "2023-06-01"}
    if is_oauth or api_key.startswith("sk-ant-oat"):
        headers["Authorization"] = f"Bearer {api_key}"
        headers["anthropic-beta"] = "oauth-2025-04-20"
    else:
        headers["x-api-key"] = api_key
    status, data, txt = _http_json(f"{base}/v1/models", headers=headers)
    if status >= 400 or not isinstance(data, dict):
        raise RuntimeError(f"anthropic discovery HTTP {status}: {txt[:200]}")
    out: List[Dict[str, Any]] = []
    for item in data.get("data") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        mid = str(item["id"])
        out.append({
            "id": mid,
            "name": str(item.get("display_name") or mid),
            "provider": "anthropic",
            "api": "anthropic-messages",
            "baseUrl": base,
            "reasoning": True,
            "input": ["text", "image"],
            "contextWindow": 200_000,
            "maxTokens": 64_000,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            "source": "discovered",
        })
    return out


def fetch_openai_compat_models(
    provider: str,
    api_key: Optional[str],
    base_url: str,
    *,
    api: str = "openai-completions",
    headers: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    base = (base_url or "").rstrip("/")
    if not base:
        return []
    req_headers = dict(headers or {})
    if api_key:
        req_headers.setdefault("Authorization", f"Bearer {api_key}")
    url = f"{base}/models"
    status, data, txt = _http_json(url, headers=req_headers)
    if status >= 400 or not isinstance(data, dict):
        raise RuntimeError(f"{provider} discovery HTTP {status}: {txt[:200]}")
    raw_list = data.get("data") if isinstance(data.get("data"), list) else data.get("models")
    out: List[Dict[str, Any]] = []
    for item in raw_list or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        mid = str(item["id"])
        ctx = int(item.get("context_length") or item.get("contextWindow") or 128_000)
        out.append({
            "id": mid,
            "name": str(item.get("name") or mid),
            "provider": provider,
            "api": api,
            "baseUrl": base,
            "reasoning": bool(item.get("reasoning", any(t in mid.lower() for t in ("o1", "o3", "o4", "gpt-5", "gpt-6", "reasoner", "r1")))),
            "input": ["text", "image"] if any(t in mid.lower() for t in ("4o", "gpt-5", "gpt-6", "vision", "gemini", "claude")) else ["text"],
            "contextWindow": ctx,
            "maxTokens": int(item.get("max_output_tokens") or item.get("maxTokens") or 16_384),
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            "source": "discovered",
        })
    return out


# ================================================================================================ Refresh Orchestrator
def refresh_provider(
    session: Any,
    provider: str,
    *,
    force: bool = False,
    allow_network: bool = True,
) -> Dict[str, Any]:
    """Refresh models for `provider` (extension provider or built-in), updating registry & last-known-good cache."""
    if is_offline():
        allow_network = False

    ext = getattr(session, "ext", None)
    if ext is not None and provider in getattr(ext, "refreshable_providers", ()):
        try:
            res = ext.refresh_provider_models(provider, force=force, allow_network=allow_network)
            return {
                "ok": bool(res.get("ok", True)),
                "provider": provider,
                "count": int(res.get("count") or 0),
                "cached": bool(res.get("cached", False)),
                "source": "extension",
            }
        except Exception as exc:
            return {"ok": False, "provider": provider, "error": str(exc)}

    info = session.registry.provider_info(provider)
    if provider == "faux":
        return {"ok": True, "provider": provider, "count": 1, "cached": True}
    acp = str(info.get("api") or "") == "acp"

    cache = load_cached_catalog(session.agent_dir)
    entry = cache.get(provider)
    ttl = catalog_ttl_seconds()
    now = time.time()
    if (
        not force
        and isinstance(entry, dict)
        and isinstance(entry.get("models"), list)
        and entry["models"]
        and (now - float(entry.get("checkedAt") or 0)) < ttl
    ):
        session.registry.set_discovered_models(provider, entry["models"])
        return {"ok": True, "provider": provider, "count": len(entry["models"]), "cached": True}

    if not allow_network:
        if isinstance(entry, dict) and entry.get("models"):
            session.registry.set_discovered_models(provider, entry["models"])
            return {"ok": True, "provider": provider, "count": len(entry["models"]), "cached": True}
        return {"ok": True, "provider": provider, "count": 0, "cached": True, "offline": True}

    api = str(info.get("api") or "openai-completions")
    base_url = str(info.get("baseUrl") or "")
    no_auth = bool(info.get("noAuth"))
    key = session.auth.get_api_key(provider)
    if not key and not no_auth:
        return {"ok": False, "provider": provider, "error": f"not signed in to {provider}"}

    try:
        if acp:                                         # an ACP agent (OpenCode) lists its own models
            from .acp_client import list_models
            settings = session.settings.get("opencodeCli") if hasattr(session, "settings") else None
            models = list_models(provider, settings if isinstance(settings, dict) else None)
        elif provider == "google-antigravity" or api == "google-antigravity":
            extra = session.auth.credential_extra(provider)
            proj = str(extra.get("projectId") or "aicode-consumers")
            models = fetch_google_antigravity_models(str(key or ""), proj, base_url=base_url)
        elif provider == "google" or api == "google-generative-ai":
            models = fetch_google_models(str(key or ""), base_url=base_url)
        elif provider == "anthropic" or api == "anthropic-messages":
            auth_entry = session.auth.entry(provider) or {}
            models = fetch_anthropic_models(str(key or ""), base_url=base_url, is_oauth=(auth_entry.get("type") == "oauth"))
        elif api in ("openai-completions", "openai-responses", "github-copilot") and base_url:
            models = fetch_openai_compat_models(provider, key, base_url, api=api, headers=info.get("headers"))
        else:
            return {"ok": True, "provider": provider, "count": 0, "cached": True, "unsupported": True}
    except Exception as exc:
        return {"ok": False, "provider": provider, "error": str(exc)}

    if models:
        save_cached_provider(session.agent_dir, provider, models)
        session.registry.set_discovered_models(provider, models)
    return {"ok": True, "provider": provider, "count": len(models), "cached": False}
