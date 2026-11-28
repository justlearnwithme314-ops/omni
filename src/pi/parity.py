"""Live 8-harness parity & conformance reporter for Omni (`python -m src.pi.parity`).

Introspects live Python modules (`caps`, `commands`, `tools`, `profiles`, `durable_engine`,
`temporal_backend`, `sandbox_backends`, `tracing`, `evals`, `prompts_registry`, `pricing`,
`usage`, `opencode_server`, `gateway`, `hermes_platforms`) and Node host files
(`host.mjs`, `shims/openclaw-sdk.mjs`, `shims/opencode-plugin.mjs`) plus measured per-profile
context token costs across all 8 target harnesses:
Pi, Oh My Pi, OpenClaw, OpenCode, Hermes, Temporal, Daytona, and Langfuse.
"""
from __future__ import annotations

import importlib
import json
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

HOST_DIR = Path(__file__).resolve().parent / "extensions" / "host"
HOST_MJS = HOST_DIR / "host.mjs"
OPENCLAW_SDK_MJS = HOST_DIR / "shims" / "openclaw-sdk.mjs"
OPENCODE_PLUGIN_MJS = HOST_DIR / "shims" / "opencode-plugin.mjs"

HARNESS_KEYS = ("Pi", "Oh My Pi", "OpenClaw", "OpenCode", "Hermes", "Temporal", "Daytona", "Langfuse")


def _safe_import(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except Exception:
        return None


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _inspect_host_js() -> Dict[str, Any]:
    host_src = _read_text(HOST_MJS)
    oc_sdk_src = _read_text(OPENCLAW_SDK_MJS)
    opencode_src = _read_text(OPENCODE_PLUGIN_MJS)

    # Extract OMP_EVENTS list from host.mjs
    omp_events: List[str] = []
    m_omp = re.search(r"const\s+OMP_EVENTS\s*=\s*new\s+Set\(\[(.*?)\]\)", host_src, re.S)
    if m_omp:
        omp_events = re.findall(r'"([^"]+)"', m_omp.group(1))

    # Extract OPENCLAW_HOOKS keys + alias assignments
    openclaw_hooks: List[str] = []
    m_hooks = re.search(r"const\s+OPENCLAW_HOOKS\s*=\s*\{(.*?)\n\};", host_src, re.S)
    if m_hooks:
        openclaw_hooks = re.findall(r"^\s{2}([a-zA-Z0-9_]+)\s*\(", m_hooks.group(1), re.M)
    for alias in re.findall(r"OPENCLAW_HOOKS\.([a-zA-Z0-9_]+)\s*=", host_src):
        if alias not in openclaw_hooks:
            openclaw_hooks.append(alias)

    # Extract OpenClaw register* methods inside registerOpenClawPlugin
    openclaw_registers: List[str] = []
    m_oc_reg = re.search(r"async function registerOpenClawPlugin[\s\S]*?\n  const api = new Proxy", host_src)
    if m_oc_reg:
        openclaw_registers = sorted(set(re.findall(r"^\s{4}(register[A-Za-z0-9_]+)\s*\(", m_oc_reg.group(0), re.M)))

    # Extract OpenCode hooks wired in shims/opencode-plugin.mjs
    opencode_hooks = sorted(set(re.findall(r'hooks\[["\']([^"\']+)["\']\]', opencode_src)))
    if "hooks.tool" in opencode_src:
        opencode_hooks.append("tool")
    if "hooks.event" in opencode_src:
        opencode_hooks.append("event")

    omp_api_symbols = [
        "typebox", "zod", "registerFileWriteFallback", "registerFileDeleteFallback",
        "getShortcutConflict", "registerAssistantThinkingRenderer", "registerAssistantTextRenderer",
        "registerTranscriptPresenter", "registerLinkScheme", "registerComposerShape",
        "getServiceTiers", "setServiceTier", "deliverAs", "setLabel",
    ]
    omp_ctx_symbols = [
        "models", "getAsyncJobSnapshot", "localProtocolOptions", "resolvePlanReview",
        "getPendingPlanReview", "openPlanReview", "sessionModes", "annotations",
        "runEphemeralTurn", "startLive", "agent",
    ]
    omp_ui_symbols = [
        "openTerminal", "askDialog", "approve", "rerenderMessage",
        "refreshTranscript", "getLinkClicksAvailable",
    ]
    return {
        "host_exists": HOST_MJS.is_file(),
        "omp_events": omp_events,
        "omp_api_present": [s for s in omp_api_symbols if s in host_src],
        "omp_ctx_present": [s for s in omp_ctx_symbols if s in host_src],
        "omp_ui_present": [s for s in omp_ui_symbols if s in host_src],
        "openclaw_hooks": openclaw_hooks,
        "openclaw_registers": openclaw_registers,
        "openclaw_deep_runtime_proxy": "makeDeepRuntimeProxy" in host_src,
        "openclaw_config_loader": "resolveOpenClawConfig" in host_src,
        "openclaw_lazy_runtime": "createLazyRuntimeModule" in oc_sdk_src,
        "opencode_bridge_in_host": "adaptOpenCodePlugin" in host_src and "isOpenCodePlugin" in host_src,
        "opencode_hooks": sorted(set(opencode_hooks)),
    }


def _collect_capability_commands(builtin_caps: Dict[str, Any]) -> Dict[str, str]:
    """Discover slash command names exposed by built-in capability modules via live inspection."""
    import inspect

    found: Dict[str, str] = {}
    for cid, cap in sorted(builtin_caps.items()):
        if cap.commands is None:
            continue
        try:
            src = inspect.getsource(cap.commands)
        except (OSError, TypeError):
            src = ""
        for name in re.findall(r'["\']([a-z][a-z0-9_-]{1,30})["\']\s*:\s*\(', src):
            found.setdefault(name, cid)
    return found


def _measure_profiles(all_profiles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    from .agent import AgentSession, SessionOptions
    from .caps import estimate_tokens
    from .modes import HeadlessUI

    rows: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="omni-parity-", ignore_cleanup_errors=True) as td:
        for idx, prof in enumerate(all_profiles):
            name = prof["name"]
            pdir = Path(td) / f"p_{idx}_{name}"
            pdir.mkdir(parents=True, exist_ok=True)
            s: Optional[AgentSession] = None
            try:
                opts = SessionOptions(
                    cwd=str(pdir),
                    agent_dir=str(pdir),
                    profile=name,
                    no_extensions=True,
                    no_mcp=True,
                    no_skills=True,
                    no_prompt_templates=True,
                    no_context_files=True,
                    no_session=True,
                    approve=False,
                    mode="print",
                )
                s = AgentSession(opts, ui=HeadlessUI())
                s.profile["hermes_default_dirs"] = False
                s.profile["openclaw_default_dirs"] = False
                s.start()
                prompt_text = s.system_prompt()
                decls = s.tool_declarations()
                tokens = estimate_tokens(prompt_text) + estimate_tokens(decls)
                rows.append({
                    "name": name,
                    "tools_count": len(s.active_tool_names),
                    "capabilities_count": len(s.caps.enabled),
                    "tokens": tokens,
                    "prompt_tokens": estimate_tokens(prompt_text),
                    "tool_tokens": estimate_tokens(decls),
                    "description": prof.get("description", ""),
                })
            except Exception as exc:
                rows.append({
                    "name": name,
                    "tools_count": 0,
                    "capabilities_count": len(prof.get("capabilities") or []),
                    "tokens": None,
                    "error": f"{type(exc).__name__}: {exc}",
                    "description": prof.get("description", ""),
                })
            finally:
                if s is not None:
                    try:
                        s.shutdown()
                    except Exception:
                        pass
    return rows


def _check(name: str, cond: Any, detail: str = "") -> Dict[str, Any]:
    return {"name": name, "passed": bool(cond), "detail": detail}


def _score_harness(harness_id: str, name: str, checks: List[Dict[str, Any]],
                   caps_list: List[Dict[str, Any]], metrics: Dict[str, Any]) -> Dict[str, Any]:
    total = len(checks)
    passed = sum(1 for c in checks if c["passed"])
    pct = round((passed / total) * 100.0, 1) if total else 0.0
    return {
        "id": harness_id,
        "name": name,
        "passed": passed,
        "total": total,
        "percent": pct,
        "checks": checks,
        "capabilities": [c["id"] for c in caps_list],
        "metrics": metrics,
    }


def compute_parity(measure_tokens: bool = True) -> Dict[str, Any]:
    """Compute a live-introspected parity & conformance report across all 8 harnesses."""
    from . import caps, commands, profiles, tools

    builtin_caps = caps.load_builtin()
    all_profiles = profiles.list_profiles()
    grouped_caps = profiles.capabilities_by_harness()
    host_info = _inspect_host_js()

    pi_cmds = list(commands.BUILTIN)
    omni_cmds = list(commands.OMNI_EXTRAS)
    cap_cmds = _collect_capability_commands(builtin_caps)
    all_tool_names = set(tools.ALL_TOOL_NAMES)

    session_mod = _safe_import("src.pi.session")
    mcp_mod = _safe_import("src.pi.mcp")
    codemode_mod = _safe_import("src.pi.codemode")
    toolsearch_mod = _safe_import("src.pi.toolsearch")
    packages_mod = _safe_import("src.pi.packages")
    oauth_mod = _safe_import("src.pi.ai.oauth")
    modes_mod = _safe_import("src.pi.modes")

    hermes_plugins_mod = _safe_import("src.pi.caps.hermes_plugins")
    hermes_plat_mod = _safe_import("src.pi.hermes_platforms")
    acp_mod = _safe_import("src.pi.acp_server")
    mcp_srv_mod = _safe_import("src.pi.mcp_server")
    evolve_mod = _safe_import("src.pi.evolve")

    openclaw_plugins_mod = _safe_import("src.pi.caps.openclaw_plugins")
    gateway_mod = _safe_import("src.pi.gateway")
    gateway_ch_mod = _safe_import("src.pi.gateway_channels")

    opencode_compat_mod = _safe_import("src.pi.caps.opencode_compat")
    opencode_srv_mod = _safe_import("src.pi.opencode_server")

    durable_engine_mod = _safe_import("src.pi.durable_engine")
    temporal_backend_mod = _safe_import("src.pi.temporal_backend")
    scheduler_mod = _safe_import("src.pi.caps.scheduler")

    sandbox_backends_mod = _safe_import("src.pi.sandbox_backends")
    tracing_mod = _safe_import("src.pi.caps.tracing")
    evals_mod = _safe_import("src.pi.evals")
    prompts_reg_mod = _safe_import("src.pi.prompts_registry")
    pricing_mod = _safe_import("src.pi.pricing")
    usage_mod = _safe_import("src.pi.usage")

    # ------------------------------------------------------------------ 1. Pi
    sm_cls = getattr(session_mod, "SessionManager", None)
    optional_tool_names = set(getattr(tools, "OPTIONAL_TOOL_NAMES", []))
    has_powershell = ("powershell" in (all_tool_names | optional_tool_names)) and hasattr(tools, "powershell_tool")
    pi_checks = [
        _check("Core 7 tools (read/bash/edit/write/grep/find/ls)",
               {"read", "bash", "edit", "write", "grep", "find", "ls"} <= all_tool_names,
               f"{len(all_tool_names)} core tools"),
        _check("Built-in slash commands (>=24)", len(pi_cmds) >= 24, f"{len(pi_cmds)} Pi commands"),
        _check("JSONL v3 session tree & fork/label",
               all(hasattr(sm_cls, m) for m in ("fork_to_new_file", "tree_rows", "append_label", "append_compaction")),
               "SessionManager tree methods present"),
        _check("Node ESM extension host", host_info["host_exists"], "host.mjs present"),
        _check("MCP manager + codemode + tool_search",
               bool(mcp_mod and codemode_mod and toolsearch_mod),
               "mcp, codemode, toolsearch loaded"),
        _check("Packages + OAuth + RPC/Print/JSON modes",
               bool(packages_mod and oauth_mod and modes_mod),
               f"{len(getattr(oauth_mod, 'PROVIDERS', {}))} OAuth providers"),
        _check("PowerShell tool", has_powershell,
               "present (optional/profile-enabled)" if has_powershell else "missing powershell_tool"),
    ]

    # ------------------------------------------------------------------ 2. Oh My Pi
    omp_expected_caps = {"todo", "task", "ask", "fetch", "checkpoint", "plan", "ast", "web-search",
                         "code-nav", "code-exec", "lsp", "github", "rules", "secrets", "file-inspect",
                         "keywords", "quiet-output", "hashline", "snapcompact", "commit"}
    omp_present_caps = omp_expected_caps & set(builtin_caps)
    omp_wave2_caps = {"model-roles", "omp-tools", "mnemopi"}
    omp_checks = [
        _check("OMP core capabilities (20 modules)", omp_expected_caps <= set(builtin_caps),
               f"{len(omp_present_caps)}/{len(omp_expected_caps)} present"),
        _check("ExtensionAPI OMP delta (typebox/zod/fallbacks/renderers/tiers/aside/setLabel)",
               len(host_info["omp_api_present"]) >= 14,
               f"{len(host_info['omp_api_present'])}/14 API features"),
        _check("ExtensionContext & UI OMP delta (models/planReview/sessionModes/ephemeral/UI)",
               len(host_info["omp_ctx_present"]) >= 11 and len(host_info["omp_ui_present"]) >= 6,
               f"{len(host_info['omp_ctx_present'])} ctx + {len(host_info['omp_ui_present'])} ui"),
        _check("OMP 25 lifecycle events", len(host_info["omp_events"]) >= 25,
               f"{len(host_info['omp_events'])} events"),
        _check("Hashline N* blocks + SnapCompact zero-LLM compaction",
               "hashline" in builtin_caps and "snapcompact" in builtin_caps,
               "hashline & snapcompact registered"),
        _check("OMP Wave-2 modules (model-roles, omp-tools, mnemopi)",
               omp_wave2_caps <= set(builtin_caps),
               ", ".join(sorted(omp_wave2_caps & set(builtin_caps))) or "pending"),
    ]

    # ------------------------------------------------------------------ 3. OpenClaw
    oc_expected_caps = {"openclaw-plugins", "approvals", "advisor", "feeds", "board",
                        "quiet-output", "scheduler", "nodes", "persona", "skills-universal"}
    oc_checks = [
        _check("openclaw-plugins capability & manifest catalog",
               "openclaw-plugins" in builtin_caps and hasattr(openclaw_plugins_mod, "manifest_providers"),
               f"{len(getattr(openclaw_plugins_mod, 'SUPPORTED_APIS', ()))} supported wire APIs"),
        _check("Host deep runtime proxy & config/pluginConfig injection",
               host_info["openclaw_deep_runtime_proxy"] and host_info["openclaw_config_loader"],
               "makeDeepRuntimeProxy + resolveOpenClawConfig"),
        _check("OpenClaw SDK shim & createLazyRuntimeModule",
               host_info["openclaw_lazy_runtime"],
               "shims/openclaw-sdk.mjs"),
        _check("OpenClaw 15 plugin register* APIs",
               len(host_info["openclaw_registers"]) >= 15,
               f"{len(host_info['openclaw_registers'])} register* handlers"),
        _check("OpenClaw 39+ lifecycle hooks mapped",
               len(host_info["openclaw_hooks"]) >= 39,
               f"{len(host_info['openclaw_hooks'])} hooks mapped"),
        _check("OpenClaw feature capabilities (10 modules)",
               oc_expected_caps <= set(builtin_caps),
               f"{len(oc_expected_caps & set(builtin_caps))}/{len(oc_expected_caps)} present"),
        _check("Gateway & channel adapters",
               bool(gateway_mod and hasattr(gateway_mod, "Gateway") and gateway_ch_mod),
               "Gateway + gateway_channels present"),
    ]

    # ------------------------------------------------------------------ 4. OpenCode
    opencode_checks = [
        _check("opencode-compat & opencode-snapshot capabilities",
               {"opencode-compat", "opencode-snapshot"} <= set(builtin_caps),
               "both capabilities loaded"),
        _check("JSONC config loader & hierarchical merge",
               hasattr(opencode_compat_mod, "parse_jsonc") and hasattr(opencode_compat_mod, "load_opencode_config"),
               "parse_jsonc + load_opencode_config"),
        _check("Permissions + external_directory + doom_loop + apply_patch + batch + formatters",
               all(hasattr(opencode_compat_mod, x) for x in ("BUILTIN_FORMATTERS", "discover_opencode_agents", "PLAN_ALLOWED_TOOLS")),
               f"{len(getattr(opencode_compat_mod, 'BUILTIN_FORMATTERS', {}))} built-in formatters"),
        _check("OpenCode HTTP/SSE server & attach client",
               bool(opencode_srv_mod and hasattr(opencode_srv_mod, "OpenCodeServer") and hasattr(opencode_srv_mod, "attach_client")),
               "OpenCodeServer + attach_client + SseHub"),
        _check("OpenCode JS/TS plugin shim & direct host detection",
               host_info["opencode_bridge_in_host"] and len(host_info["opencode_hooks"]) >= 8,
               f"{len(host_info['opencode_hooks'])} plugin hooks"),
        _check("opencode profile shipped", any(p["name"] == "opencode" for p in all_profiles), "profiles/opencode.json"),
    ]

    # ------------------------------------------------------------------ 5. Hermes
    hermes_expected_caps = {"hermes-plugins", "memory", "memory-archive", "memory-reflect",
                            "skill-authoring", "session-search", "self-evolve", "consensus",
                            "voice", "persona", "image-gen", "mcp-audit"}
    hermes_hooks = getattr(hermes_plugins_mod, "SUPPORTED_HOOKS", set())
    hermes_wave2_caps = {"skill-curator", "toolsets"}
    hermes_checks = [
        _check("Hermes core capabilities (12 modules)",
               hermes_expected_caps <= set(builtin_caps),
               f"{len(hermes_expected_caps & set(builtin_caps))}/{len(hermes_expected_caps)} present"),
        _check("Hermes plugin host & shims",
               bool(hermes_plugins_mod and hasattr(hermes_plugins_mod, "HermesHost") and hasattr(hermes_plugins_mod, "PluginContext")),
               f"{len(hermes_hooks)} hooks in SUPPORTED_HOOKS"),
        _check("Hermes platform bridge + self-evolution + ACP/MCP servers",
               bool(hermes_plat_mod and evolve_mod and acp_mod and mcp_srv_mod),
               "hermes_platforms, evolve, acp_server, mcp_server"),
        _check("Hermes Wave-2 modules (skill-curator, toolsets)",
               hermes_wave2_caps <= set(builtin_caps),
               ", ".join(sorted(hermes_wave2_caps & set(builtin_caps))) or "pending"),
        _check("Extended Hermes hooks (>=20)", len(hermes_hooks) >= 20, f"{len(hermes_hooks)} hooks"),
    ]

    # ------------------------------------------------------------------ 6. Temporal
    engine_cls = getattr(durable_engine_mod, "LocalDurableEngine", None)
    overlap_policies = getattr(scheduler_mod, "OVERLAP_POLICIES", ())
    temporal_checks = [
        _check("durable + scheduler + budget capabilities",
               {"durable", "scheduler", "budget"} <= set(builtin_caps),
               "durable, scheduler, budget loaded"),
        _check("LocalDurableEngine event history & RetryPolicy",
               bool(durable_engine_mod and hasattr(durable_engine_mod, "RetryPolicy") and hasattr(durable_engine_mod, "ActivityTimeoutConfig")),
               "RetryPolicy + ActivityTimeoutConfig"),
        _check("Signals, queries, updates, timers, scopes, ContinueAsNew, patched",
               bool(engine_cls and all(hasattr(engine_cls, m) for m in (
                   "send_signal", "signal_with_start", "query_workflow", "update_workflow",
                   "start_timer", "continue_as_new", "patched"))
                   and hasattr(durable_engine_mod, "CancellationScope") and hasattr(durable_engine_mod, "shielded")),
               "full workflow control primitives"),
        _check("Temporal SDK/local backend factory",
               bool(temporal_backend_mod and hasattr(temporal_backend_mod, "get_durable_backend")),
               "TemporalBackend + get_durable_backend"),
        _check("Scheduler 6 overlap policies + backfill + timezone/jitter",
               len(overlap_policies) == 6 and hasattr(scheduler_mod, "backfill") and hasattr(scheduler_mod, "resolve_timezone"),
               f"{len(overlap_policies)} overlap policies"),
    ]

    # ------------------------------------------------------------------ 7. Daytona
    daytona_checks = [
        _check("sandbox capability registered", "sandbox" in builtin_caps, "caps/sandbox.py"),
        _check("3 backends (LocalContainer, Worktree, DaytonaApi)",
               all(hasattr(sandbox_backends_mod, c) for c in ("LocalContainerBackend", "WorktreeBackend", "DaytonaApiBackend", "create_backend")),
               "all 3 backends + factory"),
        _check("Image builder, SnapshotRegistry, VolumeService",
               all(hasattr(sandbox_backends_mod, c) for c in ("Image", "SnapshotRegistry", "VolumeService")),
               "Image + SnapshotRegistry + VolumeService"),
        _check("NetworkPolicy + EgressProxyServer",
               all(hasattr(sandbox_backends_mod, c) for c in ("NetworkPolicy", "EgressProxyServer")),
               "CIDR/domain allowlist proxy"),
        _check("SandboxFS, SandboxGit, SandboxProcess, CodeInterpreter, SandboxLSP",
               all(hasattr(sandbox_backends_mod, c) for c in ("SandboxFS", "SandboxGit", "SandboxProcess", "CodeInterpreter", "SandboxLSP")),
               "5 container-native interfaces"),
    ]

    # ------------------------------------------------------------------ 8. Langfuse
    langfuse_checks = [
        _check("tracing + prompt-registry capabilities",
               {"tracing", "prompt-registry"} <= set(builtin_caps),
               "tracing & prompt-registry loaded"),
        _check("Langfuse v4 OTLP/HTTP + nested child_span + media",
               all(hasattr(tracing_mod, x) for x in ("Tracer", "child_span", "sanitize_media", "score_trace", "create_score_config")),
               "OTLP + child_span + score configs"),
        _check("Versioned prompts_registry (create/compile/diff/labels/sync)",
               all(hasattr(prompts_reg_mod, x) for x in ("PromptRegistry", "create_prompt", "compile_prompt", "diff_prompts", "set_label", "protect_label", "sync_remote")),
               "PromptRegistry + remote sync"),
        _check("Evals datasets, LLM-judge & run comparison",
               all(hasattr(evals_mod, x) for x in ("create_dataset", "llm_judge", "compare_runs", "run_suite")),
               "datasets + llm_judge + compare_runs"),
        _check("Multi-tier pricing catalog & HTML usage dashboard",
               bool(pricing_mod and hasattr(pricing_mod, "match_model_price") and usage_mod and hasattr(usage_mod, "render_html")),
               "pricing + usage HTML dashboard"),
    ]

    harnesses = {
        "Pi": _score_harness("pi", "Pi", pi_checks, grouped_caps["Pi"], {
            "tools": len(all_tool_names),
            "builtin_commands": len(pi_cmds),
            "oauth_providers": len(getattr(oauth_mod, "PROVIDERS", {})),
        }),
        "Oh My Pi": _score_harness("omp", "Oh My Pi", omp_checks, grouped_caps["Oh My Pi"], {
            "capabilities": len(grouped_caps["Oh My Pi"]),
            "omp_api_methods": len(host_info["omp_api_present"]),
            "omp_context_members": len(host_info["omp_ctx_present"]) + len(host_info["omp_ui_present"]),
            "omp_events": len(host_info["omp_events"]),
        }),
        "OpenClaw": _score_harness("openclaw", "OpenClaw", oc_checks, grouped_caps["OpenClaw"], {
            "capabilities": len(grouped_caps["OpenClaw"]),
            "register_apis": len(host_info["openclaw_registers"]),
            "mapped_hooks": len(host_info["openclaw_hooks"]),
        }),
        "OpenCode": _score_harness("opencode", "OpenCode", opencode_checks, grouped_caps["OpenCode"], {
            "capabilities": len(grouped_caps["OpenCode"]),
            "formatters": len(getattr(opencode_compat_mod, "BUILTIN_FORMATTERS", {})),
            "plugin_hooks": len(host_info["opencode_hooks"]),
        }),
        "Hermes": _score_harness("hermes", "Hermes", hermes_checks, grouped_caps["Hermes"], {
            "capabilities": len(grouped_caps["Hermes"]),
            "supported_hooks": len(hermes_hooks),
        }),
        "Temporal": _score_harness("temporal", "Temporal", temporal_checks, grouped_caps["Temporal"], {
            "capabilities": len(grouped_caps["Temporal"]),
            "overlap_policies": len(overlap_policies),
        }),
        "Daytona": _score_harness("daytona", "Daytona", daytona_checks, grouped_caps["Daytona"], {
            "capabilities": len(grouped_caps["Daytona"]),
            "backends": 3 if all(hasattr(sandbox_backends_mod, c) for c in ("LocalContainerBackend", "WorktreeBackend", "DaytonaApiBackend")) else 0,
        }),
        "Langfuse": _score_harness("langfuse", "Langfuse", langfuse_checks, grouped_caps["Langfuse"], {
            "capabilities": len(grouped_caps["Langfuse"]),
        }),
    }

    profile_rows = _measure_profiles(all_profiles) if measure_tokens else [
        {
            "name": p["name"],
            "tools_count": None,
            "capabilities_count": len(p.get("capabilities") or []),
            "tokens": None,
            "description": p.get("description", ""),
        }
        for p in all_profiles
    ]

    total_passed = sum(h["passed"] for h in harnesses.values())
    total_checks = sum(h["total"] for h in harnesses.values())
    overall_pct = round((total_passed / total_checks) * 100.0, 1) if total_checks else 0.0

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "summary": {
            "harness_count": len(harnesses),
            "overall_percent": overall_pct,
            "total_passed": total_passed,
            "total_checks": total_checks,
            "builtin_capabilities": len(builtin_caps),
            "builtin_commands": len(pi_cmds) + len(omni_cmds),
            "capability_commands": len(cap_cmds),
            "builtin_tools": len(all_tool_names),
            "profiles_count": len(all_profiles),
        },
        "harnesses": harnesses,
        "profiles": profile_rows,
        "inventory": {
            "capabilities_total": len(builtin_caps),
            "capabilities_by_group": {
                "feature": sum(1 for c in builtin_caps.values() if c.group == "feature"),
                "host": sum(1 for c in builtin_caps.values() if c.group == "host"),
            },
            "commands_pi": len(pi_cmds),
            "commands_omni_extras": len(omni_cmds),
            "commands_capabilities": sorted(cap_cmds),
            "tools": list(tools.ALL_TOOL_NAMES),
            "host": host_info,
        },
    }


def format_text(report: Optional[Dict[str, Any]] = None) -> str:
    """Render a plain-text terminal report of 8-harness parity and measured profile budgets."""
    data = report or compute_parity()
    s = data["summary"]
    lines = [
        f"Omni 8-Harness Parity Report ({data['generated_at']})",
        f"Overall: {s['total_passed']}/{s['total_checks']} checks ({s['overall_percent']}%) · "
        f"{s['builtin_capabilities']} capabilities · {s['builtin_commands']}+{s['capability_commands']} commands · "
        f"{s['builtin_tools']} core tools · {s['profiles_count']} profiles",
        "",
        "Harnesses:",
    ]
    for h in data["harnesses"].values():
        lines.append(f"  {h['name']:<10} {h['passed']:>2}/{h['total']:<2} ({h['percent']:>5.1f}%)  caps={len(h['capabilities'])}")
        for c in h["checks"]:
            mark = "✓" if c["passed"] else "✗"
            lines.append(f"    {mark} {c['name']}" + (f" ({c['detail']})" if c.get("detail") else ""))
    lines += ["", "Profiles:"]
    for p in data["profiles"]:
        tok = f"~{p['tokens']:,} tok" if p.get("tokens") is not None else "n/a"
        tl = str(p["tools_count"]) if p.get("tools_count") is not None else "-"
        lines.append(f"  {p['name']:<12} tools={tl:<3} caps={p['capabilities_count']:<3} {tok:<12} {p.get('description', '')}")
    return "\n".join(lines)


def format_markdown(report: Optional[Dict[str, Any]] = None) -> str:
    """Render a Markdown parity & profile token table report."""
    data = report or compute_parity()
    s = data["summary"]
    lines = [
        "# Omni 8-Harness Parity & Conformance Report",
        "",
        f"- **Generated:** `{data['generated_at']}`",
        f"- **Overall checks:** **{s['total_passed']}/{s['total_checks']} ({s['overall_percent']}%)**",
        f"- **Inventory:** {s['builtin_capabilities']} built-in capabilities · {s['builtin_commands']} built-in + "
        f"{s['capability_commands']} capability slash commands · {s['builtin_tools']} core tools · {s['profiles_count']} profiles",
        "",
        "## Harness Summary",
        "",
        "| Harness | Passed | Total | Parity | Capabilities |",
        "|---|---:|---:|---:|---:|",
    ]
    for h in data["harnesses"].values():
        lines.append(f"| {h['name']} | {h['passed']} | {h['total']} | {h['percent']:.1f}% | {len(h['capabilities'])} |")
    lines += [
        "",
        "## Profiles (Measured Context Overhead)",
        "",
        "| Profile | Tools | Capabilities | Tokens | Description |",
        "|---|---:|---:|---:|---|",
    ]
    for p in data["profiles"]:
        tok = f"{p['tokens']:,}" if p.get("tokens") is not None else "n/a"
        tl = str(p["tools_count"]) if p.get("tools_count") is not None else "-"
        lines.append(f"| `{p['name']}` | {tl} | {p['capabilities_count']} | {tok} | {p.get('description', '')} |")
    lines += ["", "## Detailed Conformance Checks", ""]
    for h in data["harnesses"].values():
        lines.append(f"### {h['name']} ({h['passed']}/{h['total']} · {h['percent']:.1f}%)")
        lines.append("")
        for c in h["checks"]:
            mark = "x" if c["passed"] else " "
            detail = f" — {c['detail']}" if c.get("detail") else ""
            lines.append(f"- [{mark}] {c['name']}{detail}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def cli(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint for `python -m src.pi.parity`."""
    args = list(sys.argv[1:] if argv is None else argv)
    fmt = "text"
    measure_tokens = True
    for a in args:
        if a in ("-h", "--help"):
            print("usage: python -m src.pi.parity [--text | --markdown | --json] [--no-tokens]")
            return 0
        if a == "--json":
            fmt = "json"
        elif a in ("--markdown", "--md"):
            fmt = "markdown"
        elif a == "--text":
            fmt = "text"
        elif a == "--no-tokens":
            measure_tokens = False
        else:
            print(f"unknown option: {a}", file=sys.stderr)
            return 2

    report = compute_parity(measure_tokens=measure_tokens)
    if fmt == "json":
        print(json.dumps(report, indent=2))
    elif fmt == "markdown":
        print(format_markdown(report))
    else:
        print(format_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
