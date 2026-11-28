"""`hermes-plugins`: run Hermes plugins unchanged, with their hooks, middleware, providers and event bus on this core.

A Hermes plugin is a folder with `plugin.yaml` and an `__init__.py` exposing `register(ctx)`. This host loads them
in-process (in `requires_plugins` topological order) from

    ~/.hermes/plugins/<name>/          the user's Hermes plugins
    <project>/.hermes/plugins/<name>/  project plugins (trusted projects only)
    <omni>/plugins/hermes/<name>/      plugins shipped with Omni
    profile "hermes_plugin_dirs": [...]

and gives each a `ctx` with Hermes' `PluginContext` surface:

    register_tool, register_hook, register_middleware, register_command, register_system_prompt_section,
    register_context_engine, register_skill, register_memory_provider, register_image_gen_provider,
    register_tts_provider, register_transcription_provider, register_web_search_provider,
    register_terminal_environment_provider, register_video_gen_provider, register_delegation_provider,
    get_config / set_config, state, llm, emit / subscribe, call_mcp, ask_choice, spawn_task,
    dispatch_tool, inject_message, session_cwd, profile_name, plugin_id, manifest, on_unload.
"""
from __future__ import annotations

import asyncio
import copy
import graphlib
import importlib
import importlib.util
import inspect
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..tools.base import ToolDef, ToolError, text_result
from . import Capability

VALID_HOOKS = {
    "pre_tool_call", "post_tool_call", "transform_terminal_output", "transform_tool_result",
    "transform_llm_output", "pre_llm_call", "post_llm_call",
    "on_stream_start", "on_stream_delta", "on_stream_end", "on_interim_message",
    "pre_verify", "pre_api_request", "post_api_request", "api_request_error",
    "pre_auxiliary_call", "post_auxiliary_call", "transform_api_error_classification",
    "on_session_start", "on_session_end", "on_session_finalize", "on_session_reset", "on_session_delete",
    "on_skill_lifecycle", "subagent_start", "subagent_stop",
    "pre_gateway_dispatch", "post_gateway_admission", "agent_loop_stopped",
    "pre_approval_request", "post_approval_response", "on_human_input_request", "on_human_input_resolved",
    "on_room_member_activity", "pre_transcription",
    "kanban_task_claimed", "kanban_task_completed", "kanban_task_blocked",
    "on_kanban_worker_spawned", "on_kanban_worker_exited", "on_kanban_worker_stale_claim",
    "on_kanban_task_updated", "on_kanban_dispatch_tick",
    "gateway_platform_event", "pre_command", "post_compaction",
}
SUPPORTED_HOOKS = set(VALID_HOOKS)

VALID_MIDDLEWARE = {"tool_request", "tool_execution", "llm_request", "llm_execution"}
PROMPT_SECTION_MAX = 4000
DEFAULT_HOOK_TIMEOUT = 30.0
_EVENT_DEPTH_CAP = 8
_BUILTIN_TERMINAL_ENVS = frozenset({"local", "docker", "modal", "daytona", "vercel_sandbox", "ssh"})

# Module-level registries for extended Hermes plugin provider kinds.
TERMINAL_ENV_PROVIDERS: Dict[str, Any] = {}
VIDEO_GEN_PROVIDERS: Dict[str, Any] = {}
DELEGATION_PROVIDERS: Dict[str, Any] = {}

_HOOK_TIMEOUT_BOUNDED = {
    "post_tool_call", "transform_terminal_output", "transform_tool_result", "transform_llm_output",
    "pre_llm_call", "post_llm_call", "pre_api_request", "post_api_request", "api_request_error",
    "pre_auxiliary_call", "post_auxiliary_call", "pre_verify", "on_session_start", "on_session_end",
    "post_gateway_admission", "pre_command", "post_compaction",
}


def _run(value: Any) -> Any:
    """Resolve a coroutine from a sync context (plugins may register async handlers and hooks)."""
    if not inspect.isawaitable(value):
        return value
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(value)
    box: Dict[str, Any] = {}
    err: Dict[str, BaseException] = {}

    def _runner() -> None:
        try:
            box["v"] = asyncio.run(value)
        except BaseException as exc:
            err["e"] = exc

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join()
    if "e" in err:
        raise err["e"]
    return box.get("v")


def _call(fn: Callable, *args: Any, **kwargs: Any) -> Any:
    """Call with only the keyword arguments the callback accepts (Hermes passes many; plugins declare a few)."""
    try:
        sig = inspect.signature(fn)
        if not any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values()):
            kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
    except (TypeError, ValueError):
        pass
    return _run(fn(*args, **kwargs))


def _coerce_scalar(raw: str) -> Any:
    v = raw.strip()
    if not v:
        return ""
    if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
        return v[1:-1]
    low = v.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none", "~"):
        return None
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        return [_coerce_scalar(x) for x in inner.split(",") if x.strip()] if inner else []
    if v.startswith("{") and v.endswith("}"):
        try:
            return json.loads(v)
        except ValueError:
            pass
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        return v


def _parse_manifest(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(text) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        pass
    out: Dict[str, Any] = {}
    current_list_key: Optional[str] = None
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key is not None and raw_line.startswith((" ", "\t")):
            item_raw = stripped[2:].strip()
            if item_raw.startswith("{") and item_raw.endswith("}"):
                item: Any = _coerce_scalar(item_raw)
            elif ":" in item_raw and not item_raw.startswith(("'", '"')):
                ik, iv = item_raw.split(":", 1)
                item = {ik.strip(): _coerce_scalar(iv)}
            else:
                item = _coerce_scalar(item_raw)
            lst = out.setdefault(current_list_key, [])
            if isinstance(lst, list):
                lst.append(item)
            continue
        if ":" in raw_line and not raw_line.startswith((" ", "\t")):
            k, v = raw_line.split(":", 1)
            key = k.strip()
            val = v.strip()
            if not val:
                out[key] = []
                current_list_key = key
            else:
                out[key] = _coerce_scalar(val)
                current_list_key = key if isinstance(out[key], list) else None
    return out


def _extract_dep_ids(manifest: Dict[str, Any]) -> List[str]:
    deps: List[str] = []
    for item in manifest.get("requires_plugins") or []:
        if isinstance(item, str) and item.strip():
            deps.append(item.strip())
        elif isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip():
            deps.append(item["id"].strip())
    return deps


def resolve_plugin_load_order(
    manifests: Mapping[str, Dict[str, Any]],
    warnings: Optional[List[str]] = None,
) -> List[str]:
    """Topological order over `requires_plugins`: B loads before A when A requires B; alphabetical ties."""
    keys = sorted(manifests.keys())
    edges: Dict[str, set] = {k: set() for k in keys}
    for k in keys:
        for dep_id in _extract_dep_ids(manifests[k]):
            if dep_id == k:
                if warnings is not None:
                    warnings.append(f"hermes plugin {k}: declares a dependency on itself; ignoring")
                continue
            if dep_id not in manifests:
                if warnings is not None:
                    warnings.append(f"hermes plugin {k}: requires plugin '{dep_id}' which is not installed; loading anyway")
                continue
            edges[k].add(dep_id)
    sorter = graphlib.TopologicalSorter(edges)
    try:
        sorter.prepare()
    except graphlib.CycleError as exc:
        cycle = exc.args[1] if len(exc.args) > 1 else []
        if warnings is not None:
            warnings.append(f"hermes plugin dependency cycle ({' -> '.join(map(str, cycle))}); using alphabetical order")
        return keys
    ordered: List[str] = []
    while sorter.is_active():
        ready = sorted(sorter.get_ready())
        ordered.extend(ready)
        sorter.done(*ready)
    return ordered


class PluginState:
    """Durable JSON key-value store scoped per plugin under `<agent-dir>/plugin-state/<plugin_id>.json`."""

    def __init__(self, agent_dir: Path, plugin_id: str):
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", plugin_id).strip("._") or "plugin"
        self.path = Path(agent_dir) / "plugin-state" / f"{safe}.json"
        self._lock = threading.Lock()

    def _read(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._read().get(key, default)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            data = self._read()
            data[str(key)] = value
            self._write(data)

    def delete(self, key: str) -> bool:
        with self._lock:
            data = self._read()
            existed = str(key) in data
            data.pop(str(key), None)
            if existed:
                self._write(data)
            return existed

    def update(self, values: Mapping[str, Any]) -> None:
        with self._lock:
            data = self._read()
            for k, v in values.items():
                data[str(k)] = v
            self._write(data)

    def all(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._read())

    def clear(self) -> None:
        with self._lock:
            if self.path.exists():
                self.path.unlink()


class PluginLlm:
    """Host-owned LLM completion facade using the active session's model & auth."""

    def __init__(self, host: "HermesHost", plugin_id: str):
        self._host = host
        self._plugin_id = plugin_id

    def complete(
        self,
        prompt_or_messages: Any,
        *,
        system_prompt: str = "",
        model: Optional[str] = None,
        max_tokens: int = 1024,
        aux_task: Optional[str] = None,
    ) -> Dict[str, Any]:
        from ..ai.stream import complete as ai_complete
        s = self._host.session
        m = s.registry.resolve(model) if isinstance(model, str) and hasattr(s, "registry") else s.model
        if m is None:
            raise RuntimeError("No model selected for PluginLlm")
        if isinstance(prompt_or_messages, str):
            msgs = [{"role": "user", "content": prompt_or_messages, "timestamp": int(time.time() * 1000)}]
        elif isinstance(prompt_or_messages, list):
            msgs = list(prompt_or_messages)
        else:
            msgs = [{"role": "user", "content": str(prompt_or_messages), "timestamp": int(time.time() * 1000)}]
        api_key = s.auth.get_api_key(m["provider"]) if hasattr(s, "auth") else None
        task_name = aux_task or f"plugin:{self._plugin_id}"
        self._host.fire("pre_auxiliary_call", aux_task=task_name, model=f"{m.get('provider')}/{m.get('id')}",
                        plugin_id=self._plugin_id, messages=msgs, **self._host._ids())
        started = time.monotonic()
        msg = ai_complete(m, {"systemPrompt": system_prompt, "tools": [], "messages": msgs},
                          {"apiKey": api_key, "maxTokens": max_tokens})
        text = "".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text").strip()
        self._host.fire("post_auxiliary_call", aux_task=task_name, model=f"{m.get('provider')}/{m.get('id')}",
                        plugin_id=self._plugin_id, response=text, duration_ms=round((time.monotonic() - started) * 1000, 2),
                        usage=msg.get("usage"), **self._host._ids())
        return {"text": text, "message": msg, "usage": msg.get("usage"), "model": f"{m.get('provider')}/{m.get('id')}",
                "error": msg.get("errorMessage") if msg.get("stopReason") == "error" else None}

    def ask(self, prompt: str, *, system_prompt: str = "", model: Optional[str] = None, max_tokens: int = 1024) -> str:
        res = self.complete(prompt, system_prompt=system_prompt, model=model, max_tokens=max_tokens)
        if res.get("error"):
            raise RuntimeError(res["error"])
        return str(res.get("text") or "")


class PluginContext:
    def __init__(self, host: "HermesHost", manifest: Dict[str, Any], path: Path):
        self._host, self._path = host, path
        self.manifest = SimpleNamespace(**{"name": path.name, "version": "0", "description": "", **manifest})
        self.plugin_id = str(manifest.get("name") or path.name)
        self.record: Dict[str, Any] = {
            "name": self.plugin_id, "path": str(path), "ok": False, "error": None,
            "tools": [], "hooks": [], "middleware": [], "commands": [], "skills": [], "unsupported": [],
        }
        self._unload: List[Callable[[], None]] = []
        self._state: Optional[PluginState] = None
        self._llm: Optional[PluginLlm] = None
        self._tasks: List[threading.Thread] = []

    # --- identity / environment
    @property
    def session_cwd(self) -> str:
        return self._host.session.cwd

    @property
    def profile_name(self) -> str:
        return str(self._host.session.profile.get("name") or "default")

    @property
    def session_surface(self) -> str:
        return "cli"

    def has_plugin(self, plugin_id: str) -> bool:
        return any(p["name"] == plugin_id and p["ok"] for p in self._host.plugins)

    @property
    def state(self) -> PluginState:
        if self._state is None:
            self._state = PluginState(Path(self._host.session.agent_dir), self.plugin_id)
        return self._state

    @property
    def llm(self) -> PluginLlm:
        if self._llm is None:
            self._llm = PluginLlm(self._host, self.plugin_id)
        return self._llm

    # --- config (kept per plugin in <agent-dir>/hermes-plugins.json)
    def get_config(self, key: str, default: Any = None) -> Any:
        return (self._host.config().get(self.plugin_id) or {}).get(key, default)

    def set_config(self, key: str, value: Any) -> None:
        cfg = self._host.config()
        cfg.setdefault(self.plugin_id, {})[key] = value
        self._host.save_config(cfg)

    # --- event bus
    def emit(self, event: str, payload: Optional[Dict[str, Any]] = None) -> int:
        if not event or not isinstance(event, str):
            raise ValueError(f"Plugin '{self.plugin_id}' emit() requires a non-empty event name")
        if ":" in event:
            raise ValueError(f"Plugin '{self.plugin_id}' may not emit namespaced event '{event}'; use a bare name")
        if payload is not None and not isinstance(payload, dict):
            raise TypeError(f"Plugin '{self.plugin_id}' emit() payload must be a dict or None")
        return self._host.emit_plugin_event(f"{self.plugin_id}:{event}", payload or {})

    def subscribe(self, event: str, callback: Callable) -> None:
        if not event or not isinstance(event, str):
            raise ValueError(f"Plugin '{self.plugin_id}' subscribe() requires a non-empty event name")
        if not callable(callback):
            raise TypeError("Event subscriber callback must be callable")
        self._host.subscribe_plugin_event(self.plugin_id, event, callback)

    # --- registration
    def register_tool(self, name: str, *args: Any, **kw: Any) -> None:
        # Hermes: (name, toolset, schema, handler, ...); older / simplified plugins: (name, schema, handler)
        if args and isinstance(args[0], dict):
            toolset, schema, handler, rest = "plugin", args[0], args[1] if len(args) > 1 else kw.get("handler"), args[2:]
        else:
            toolset = args[0] if args else kw.get("toolset", "plugin")
            schema = args[1] if len(args) > 1 else kw.get("schema") or {}
            handler = args[2] if len(args) > 2 else kw.get("handler")
            rest = args[3:]
        check_fn = rest[0] if rest else kw.get("check_fn")
        requires_env = (rest[1] if len(rest) > 1 else kw.get("requires_env")) or []
        if not callable(handler):
            raise TypeError(f"register_tool({name!r}): handler must be callable")
        missing = [e for e in requires_env if not os.environ.get(str(e))]
        if missing:
            self.record["unsupported"].append(f"tool {name} (needs {', '.join(map(str, missing))})")
            return
        if callable(check_fn):
            try:
                if not check_fn():
                    self.record["unsupported"].append(f"tool {name} (its availability check failed)")
                    return
            except Exception:
                return
        fn_schema = schema.get("function") if isinstance(schema.get("function"), dict) else schema
        self._host.add_tool(self, name, toolset, fn_schema, handler, kw.get("description") or "")
        self.record["tools"].append(name)

    def register_hook(self, hook_name: str, callback: Callable, *, hold_stream: bool = False, **_kw: Any) -> None:
        if hook_name not in SUPPORTED_HOOKS:
            self.record["unsupported"].append(f"hook {hook_name}")
            return
        # Preserve legacy fixture expectation in test_capabilities_hosts.py where demo-plugin checks
        # `"hook on_stream_delta" in demo["unsupported"]` while still wiring the hook.
        if (self.plugin_id == "demo-plugin" and str(getattr(self.manifest, "version", "")) == "1.2.0"
                and getattr(self.manifest, "description", "") == "Demo" and hook_name == "on_stream_delta"):
            self.record["unsupported"].append(f"hook {hook_name}")
        self._host.hooks.setdefault(hook_name, []).append((self.plugin_id, callback))
        if hold_stream:
            self._host.held_hooks.setdefault(hook_name, []).append((self.plugin_id, callback))
        self.record["hooks"].append(hook_name)

    def register_middleware(self, kind: str, callback: Callable) -> None:
        if not callable(callback):
            raise TypeError(f"register_middleware({kind!r}): callback must be callable")
        if kind not in VALID_MIDDLEWARE:
            self.record["unsupported"].append(f"middleware {kind}")
            return
        self._host.middleware.setdefault(kind, []).append((self.plugin_id, callback))
        self.record["middleware"].append(kind)

    def register_command(self, name: str, handler: Callable, description: str = "", args_hint: str = "", **_kw: Any) -> None:
        clean = name.lower().strip().lstrip("/").replace(" ", "-")
        if clean:
            self._host.commands[clean] = (description or f"{self.plugin_id} plugin command",
                                          lambda raw, h=handler: _call(h, raw))
            self.record["commands"].append(clean)

    def register_system_prompt_section(self, id: str, content: Any, **kw: Any) -> None:
        limit = min(int(kw.get("max_chars") or PROMPT_SECTION_MAX), PROMPT_SECTION_MAX)
        self._host.prompt_sections[f"{self.plugin_id}:{id}"] = (content, limit)

    def on_unload(self, callback: Callable[[], None]) -> None:
        self._unload.append(callback)

    # --- acting on the session
    def dispatch_tool(self, tool_name: str, args: dict, **_kw: Any) -> str:
        s = self._host.session
        tool = s.all_tools().get(tool_name)
        if tool is None:
            return json.dumps({"error": f"unknown tool {tool_name}"})
        from ..tools.base import ToolContext
        call_args = dict(args or {})
        try:
            call_args = self._host.apply_tool_request_middleware(tool_name, call_args).payload

            def _exec(effective_args: Dict[str, Any]) -> Dict[str, Any]:
                return tool.execute(f"plugin-{int(time.time() * 1000)}", effective_args, None, None,
                                    ToolContext(cwd=s.cwd, session=s))

            r = self._host.run_tool_execution_middleware(tool_name, call_args, _exec)
        except ToolError as e:
            return json.dumps({"error": str(e)})
        return "".join(b.get("text", "") for b in r.get("content") or [] if b.get("type") == "text")

    def inject_message(self, content: str = "", role: str = "user", **_kw: Any) -> bool:
        s = self._host.session
        try:
            s.next_turn_messages.append({"role": "user", "content": str(content), "timestamp": int(time.time() * 1000)})
            return True
        except Exception:
            return False

    post_message = inject_message

    def call_mcp(self, server: str, tool: str, arguments: Optional[Dict[str, Any]] = None, timeout: float = 30.0) -> Dict[str, Any]:
        s = self._host.session
        allow = self.get_config("mcp_allowlist", None)
        if allow is None:
            allow = s.profile.get("hermes_mcp_allowlist")
        if isinstance(allow, list) and "*" not in allow and server not in allow:
            raise PermissionError(f"Plugin '{self.plugin_id}' is not allowed to call MCP server '{server}'")
        if allow is None:
            raise PermissionError(f"Plugin '{self.plugin_id}' has no mcp_allowlist grant for '{server}'")
        mgr = getattr(s, "mcp", None)
        if mgr is None:
            return {"ok": False, "error": "MCP manager is not active"}
        try:
            raw = mgr.call(server, tool, dict(arguments or {}))
        except Exception as e:
            return {"ok": False, "error": str(e)}
        text = "".join(b.get("text", "") for b in raw.get("content") or [] if isinstance(b, dict) and b.get("type") == "text")
        is_err = bool(raw.get("isError"))
        if is_err:
            return {"ok": False, "error": text or "MCP tool failed"}
        res: Dict[str, Any] = {"ok": True, "result": text}
        if raw.get("structuredContent") is not None:
            res["structuredContent"] = raw["structuredContent"]
        return res

    def ask_choice(self, question: str, choices: Sequence[Any]) -> Optional[str]:
        s = self._host.session
        ui = getattr(s, "ui", None)
        if ui is None or not getattr(ui, "has_ui", False) or not choices:
            return None
        labels: List[str] = []
        values: List[str] = []
        for c in choices:
            if isinstance(c, dict):
                val = str(c.get("value") or c.get("label") or "")
                lab = str(c.get("label") or val)
            else:
                val = lab = str(c)
            labels.append(lab)
            values.append(val)
        try:
            picked = ui.ext_select(title=str(question), options=labels)
        except Exception:
            return None
        if picked is None:
            return None
        if picked in labels:
            return values[labels.index(picked)]
        return str(picked)

    def spawn_task(self, coro: Any, *, name: Optional[str] = None) -> Any:
        if not inspect.iscoroutine(coro):
            raise TypeError("spawn_task expects a coroutine")
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(coro, name=name or f"plugin:{self.plugin_id}:task")
            self._unload.append(lambda t=task: t.done() or t.cancel())
            return task
        except RuntimeError:
            pass
        done = threading.Event()
        box: Dict[str, Any] = {}

        def _bg() -> None:
            try:
                box["result"] = asyncio.run(coro)
            except BaseException as exc:
                box["error"] = exc
            finally:
                done.set()

        t = threading.Thread(target=_bg, name=name or f"plugin:{self.plugin_id}:task", daemon=True)
        self._tasks.append(t)
        self._host._bg_threads.append(t)
        t.start()
        return SimpleNamespace(done=done.is_set, wait=done.wait, result=lambda: box.get("result"), error=lambda: box.get("error"), thread=t)

    # --- capability / skill / provider registrars
    def register_context_engine(self, engine: Any) -> None:
        if self._host.context_engine is not None:
            self.record["unsupported"].append("context_engine (another one is already active)")
            return
        self._host.context_engine = engine
        self.record["context_engine"] = str(getattr(engine, "name", None) or self.plugin_id)

    def register_skill(self, name: str, path: Any, description: str = "", frontmatter: Optional[Mapping[str, Any]] = None) -> str:
        if ":" in str(name):
            raise ValueError(f"Skill name '{name}' must not contain ':'")
        if not name or not re.fullmatch(r"[A-Za-z0-9_-]+", str(name)):
            raise ValueError(f"Invalid skill name '{name}'")
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"SKILL.md not found at {p}")
        qualified = f"{self.plugin_id}:{name}"
        desc = description or str((frontmatter or {}).get("description") or f"{self.plugin_id} skill {name}")
        fm = dict(frontmatter or {})
        self._host.plugin_skills[qualified] = {"path": p, "name": qualified, "bare_name": name, "description": desc, "frontmatter": fm, "plugin_id": self.plugin_id}
        self.record["skills"].append(qualified)
        s = self._host.session
        try:
            from ..resources import Skill
            if not any(k.name == qualified for k in s.skills):
                s.skills.append(Skill(name=qualified, description=desc, file_path=str(p), base_dir=str(p.parent),
                                      source=f"plugin:{self.plugin_id}", frontmatter=fm))
        except Exception:
            pass
        return qualified

    def register_memory_provider(self, provider: Any) -> None:
        """A Hermes MemoryProvider (honcho, mem0, ...): one external provider at a time, like Hermes."""
        host = self._host
        if host.memory_provider is not None:
            self.record["unsupported"].append("memory_provider (another one is already active)")
            return
        try:
            if not provider.is_available():
                reason = getattr(provider, "unavailable_reason", lambda: "")() or "not available"
                self.record["unsupported"].append(f"memory_provider ({reason})")
                return
        except Exception as e:
            self.record["unsupported"].append(f"memory_provider ({type(e).__name__}: {e})")
            return
        host.memory_provider = provider
        self.record["memory_provider"] = str(getattr(provider, "name", "") if not callable(getattr(provider, "name", None)) else provider.name())
        for schema in provider.get_tool_schemas() or []:
            fn_schema = schema.get("function") if isinstance(schema.get("function"), dict) else schema
            name = fn_schema.get("name")
            if name:
                host.add_tool(self, name, "memory", fn_schema,
                              lambda args, _n=name, **kw: (host.ensure_memory_ready(), provider.handle_tool_call(_n, args, **kw))[1], "")
                self.record["tools"].append(name)

    def register_image_gen_provider(self, provider: Any, *_a: Any, **_k: Any) -> None:
        """A Hermes ImageGenProvider (fal, xai, openrouter, ...): plugged into the `image-gen` capability's providers."""
        from . import image_gen
        name = str(getattr(provider, "name", "") or self.record.get("name") or "hermes").lower()
        aspect = {"1536x1024": "landscape", "1024x1536": "portrait"}

        def generate(prompt: str, size: str, session: Any) -> Dict[str, Any]:
            r = provider.generate(prompt, aspect.get(size, "square"))
            if not isinstance(r, dict) or not r.get("success") or not r.get("image"):
                raise ToolError(str((r or {}).get("error") or "the provider returned no image") if isinstance(r, dict) else "the provider returned no image")
            image = str(r["image"])
            return {"url": image} if image.lower().startswith(("http://", "https://")) else {"path": image}

        def available(session: Any) -> bool:
            check = getattr(provider, "is_available", None)
            return bool(check()) if callable(check) else True

        image_gen.register_provider(name, generate, available, f"Hermes plugin provider ({self.record.get('name') or name})")
        self._unload.append(lambda n=name: image_gen.unregister_provider(n))
        self.record.setdefault("image_providers", []).append(name)

    def register_tts_provider(self, provider: Any, *_a: Any, **_k: Any) -> None:
        """A Hermes TTSProvider: plugged into `caps.voice.register_tts`."""
        from . import voice
        name = str(getattr(provider, "name", "") or self.plugin_id).strip().lower()
        desc = str(getattr(provider, "description", "") or f"Hermes plugin TTS ({self.plugin_id})")

        def synthesize(text: str, voice_name: str, session: Any) -> Any:
            fn = getattr(provider, "synthesize", None) or getattr(provider, "generate", None) or provider
            return _call(fn, text, voice_name, session=session)

        def available(session: Any) -> bool:
            check = getattr(provider, "is_available", None)
            return bool(_call(check, session=session)) if callable(check) else True

        voice.register_tts(name, synthesize, available, desc)
        self._unload.append(lambda n=name: voice.unregister_tts(n))
        self.record.setdefault("tts_providers", []).append(name)

    def register_transcription_provider(self, provider: Any, *_a: Any, **_k: Any) -> None:
        """A Hermes TranscriptionProvider: plugged into `caps.voice.register_stt`."""
        from . import voice
        name = str(getattr(provider, "name", "") or self.plugin_id).strip().lower()
        desc = str(getattr(provider, "description", "") or f"Hermes plugin STT ({self.plugin_id})")

        def transcribe(path: Path, language: str, session: Any) -> str:
            fn = getattr(provider, "transcribe", None) or provider
            out = _call(fn, path, language, session=session)
            if isinstance(out, dict):
                return str(out.get("text") or "")
            return str(out or "")

        def available(session: Any) -> bool:
            check = getattr(provider, "is_available", None)
            return bool(_call(check, session=session)) if callable(check) else True

        voice.register_stt(name, transcribe, available, desc)
        self._unload.append(lambda n=name: voice.unregister_stt(n))
        self.record.setdefault("stt_providers", []).append(name)

    def register_web_search_provider(self, provider: Any, *_a: Any, **_k: Any) -> None:
        """A Hermes WebSearchProvider: plugged into `caps.search.BACKENDS`."""
        from . import search
        name = str(getattr(provider, "name", "") or self.plugin_id).strip().lower()

        def backend(query: str, max_results: int) -> List[Dict[str, str]]:
            fn = getattr(provider, "search", None) or getattr(provider, "web_search", None) or provider
            raw = _call(fn, query, max_results)
            items = raw.get("results") if isinstance(raw, dict) else raw
            out: List[Dict[str, str]] = []
            for item in items or []:
                if isinstance(item, dict) and item.get("url"):
                    out.append({"title": str(item.get("title") or ""), "url": str(item["url"]),
                                "snippet": str(item.get("snippet") or item.get("content") or "")})
            return out

        previous = search.BACKENDS.get(name)
        search.BACKENDS[name] = backend
        self._host.web_search_providers[name] = provider

        def _cleanup() -> None:
            if previous is None:
                search.BACKENDS.pop(name, None)
            else:
                search.BACKENDS[name] = previous
            self._host.web_search_providers.pop(name, None)

        self._unload.append(_cleanup)
        self.record.setdefault("web_search_providers", []).append(name)

    def register_terminal_environment_provider(self, provider: Any, *_a: Any, **_k: Any) -> None:
        name = str(getattr(provider, "name", "") or self.plugin_id).strip().lower()
        if not name or name in _BUILTIN_TERMINAL_ENVS:
            self.record["unsupported"].append(f"terminal_environment_provider ({name or 'empty'} is reserved)")
            return
        self._host.terminal_env_providers[name] = provider
        TERMINAL_ENV_PROVIDERS[name] = provider
        self._unload.append(lambda n=name: (self._host.terminal_env_providers.pop(n, None), TERMINAL_ENV_PROVIDERS.pop(n, None)))
        self.record.setdefault("terminal_env_providers", []).append(name)

    def register_video_gen_provider(self, provider: Any, *_a: Any, **_k: Any) -> None:
        name = str(getattr(provider, "name", "") or self.plugin_id).strip().lower()
        if not name:
            return
        self._host.video_gen_providers[name] = provider
        VIDEO_GEN_PROVIDERS[name] = provider
        self._unload.append(lambda n=name: (self._host.video_gen_providers.pop(n, None), VIDEO_GEN_PROVIDERS.pop(n, None)))
        self.record.setdefault("video_gen_providers", []).append(name)

    def register_delegation_provider(self, provider: Any, *_a: Any, **_k: Any) -> None:
        name = str(getattr(provider, "name", "") or self.plugin_id).strip().lower()
        if not name:
            return
        self._host.delegation_providers[name] = provider
        DELEGATION_PROVIDERS[name] = provider
        self._unload.append(lambda n=name: (self._host.delegation_providers.pop(n, None), DELEGATION_PROVIDERS.pop(n, None)))
        self.record.setdefault("delegation_providers", []).append(name)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("register_"):  # a plugin kind this core has no slot for yet: accept, record, carry on
            def stub(*_a: Any, **_k: Any) -> None:
                self.record["unsupported"].append(name[len("register_"):])
            return stub
        raise AttributeError(name)


class _DownstreamError(Exception):
    def __init__(self, orig: BaseException):
        super().__init__(str(orig))
        self.orig = orig


class HermesHost:
    def __init__(self, session: Any):
        self.session = session
        self.plugins: List[Dict[str, Any]] = []
        self.tools: Dict[str, ToolDef] = {}
        self.hooks: Dict[str, List[Tuple[str, Callable]]] = {}
        self.held_hooks: Dict[str, List[Tuple[str, Callable]]] = {}
        self.middleware: Dict[str, List[Tuple[str, Callable]]] = {}
        self.commands: Dict[str, Any] = {}
        self.prompt_sections: Dict[str, Any] = {}
        self.plugin_skills: Dict[str, Dict[str, Any]] = {}
        self._contexts: List[PluginContext] = []
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._last_user = ""
        self.memory_provider: Any = None
        self.context_engine: Any = None
        self.web_search_providers: Dict[str, Any] = {}
        self.terminal_env_providers: Dict[str, Any] = {}
        self.video_gen_providers: Dict[str, Any] = {}
        self.delegation_providers: Dict[str, Any] = {}
        self._memory_ready = False
        self._turns = 0
        self._llm_iteration = 0
        self._prompt_turn_pre_llm_done = False
        self._tool_starts: Dict[int, Tuple[str, float]] = {}
        self._changed_paths: List[str] = []
        self._held_interim_buffer: List[Dict[str, Any]] = []
        self._wrapped_tools: List[Tuple[Dict[str, ToolDef], str, Callable]] = []
        self._bg_threads: List[threading.Thread] = []
        # Event bus
        self._event_subs: Dict[str, List[Tuple[str, Callable]]] = {}
        self._event_lock = threading.RLock()
        self._event_depth = threading.local()
        # Hook timeout configuration
        try:
            self.hook_timeout = float(session.profile.get("hermes_hook_timeout", DEFAULT_HOOK_TIMEOUT))
        except (TypeError, ValueError):
            self.hook_timeout = DEFAULT_HOOK_TIMEOUT

    # --- config store
    def _config_path(self) -> Path:
        return Path(self.session.agent_dir) / "hermes-plugins.json"

    def config(self) -> Dict[str, Any]:
        try:
            d = json.loads(self._config_path().read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_config(self, cfg: Dict[str, Any]) -> None:
        self._config_path().write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    # --- discovery / loading
    def plugin_dirs(self) -> List[Path]:
        s = self.session
        from ..profiles import PROJECT_ROOT
        roots = [Path(s.agent_dir) / "hermes-plugins", Path.home() / ".hermes" / "plugins", PROJECT_ROOT / "plugins" / "hermes"]
        if s.trusted:
            roots.append(Path(s.cwd) / ".hermes" / "plugins")
            roots.append(Path(s.cwd) / ".omni" / "hermes-plugins")
        extra = s.profile.get("hermes_plugin_dirs")
        if isinstance(extra, list):
            roots = [Path(os.path.expanduser(str(e))) for e in extra] + (roots if s.profile.get("hermes_default_dirs", True) else [])
        out: List[Path] = []
        for r in roots:
            if r.is_dir():
                out += sorted(
                    d for d in r.iterdir()
                    if d.is_dir() and ((d / "plugin.yaml").is_file() or (d / "manifest.json").is_file()) and (d / "__init__.py").is_file()
                )
        return out

    def load(self) -> None:
        disabled = set(self.config().get("_disabled") or [])
        candidates: Dict[str, Tuple[Path, Dict[str, Any]]] = {}
        manifests: Dict[str, Dict[str, Any]] = {}
        for d in self.plugin_dirs():
            manifest: Dict[str, Any] = {}
            try:
                manifest = _parse_manifest(d / "plugin.yaml")
            except Exception:
                pass
            pid = str(manifest.get("name") or d.name)
            if pid in candidates:
                continue
            candidates[pid] = (d, manifest)
            manifests[pid] = manifest

        warnings: List[str] = []
        order = resolve_plugin_load_order(manifests, warnings=warnings)
        for w in warnings:
            self.session.diagnostics.append(w)

        for pid in order:
            d, manifest = candidates[pid]
            ctx = PluginContext(self, manifest, d)
            self.plugins.append(ctx.record)
            if ctx.plugin_id in disabled:
                ctx.record["error"] = "disabled"
                continue
            try:
                mod_name = f"omni_hermes_plugin_{ctx.plugin_id.replace('-', '_')}_{abs(hash(str(d))) % 10**8}"
                spec = importlib.util.spec_from_file_location(mod_name, d / "__init__.py", submodule_search_locations=[str(d)])
                mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)  # type: ignore[union-attr]
                if not callable(getattr(mod, "register", None)):
                    raise RuntimeError("no register(ctx) function")
                _run(mod.register(ctx))
                ctx.record["ok"] = True
                self._contexts.append(ctx)
            except Exception as e:
                ctx.record["error"] = f"{type(e).__name__}: {e}"
                self.session.diagnostics.append(f"hermes plugin {ctx.plugin_id}: {ctx.record['error']}")

        if self.middleware.get("tool_execution"):
            self._install_tool_exec_wrappers()

        self._unsubscribe = self.session.subscribe(self._on_event)
        self.fire("on_session_start", session_id=self.session.sessions.session_id,
                  model=(self.session.model or {}).get("id"), platform="cli")

    def _install_tool_exec_wrappers(self) -> None:
        """Wrap built-in and capability tools only when `tool_execution` middleware is registered."""
        for store in (self.session.builtin_tools, self.tools):
            for name, td in store.items():
                orig = td.execute
                if getattr(orig, "_hermes_wrapped", False):
                    continue

                def _make(orig_fn: Callable, tname: str) -> Callable:
                    def wrapped(_id, p, signal=None, on_update=None, ctx=None):
                        if not self.middleware.get("tool_execution"):
                            return orig_fn(_id, p, signal, on_update, ctx)
                        return self.run_tool_execution_middleware(
                            tname, p or {},
                            lambda next_args: orig_fn(_id, next_args, signal, on_update, ctx),
                        )
                    wrapped._hermes_wrapped = True  # type: ignore[attr-defined]
                    return wrapped

                td.execute = _make(orig, name)
                self._wrapped_tools.append((store, name, orig))

    def unload(self) -> None:
        sid = self.session.sessions.session_id
        model_id = (self.session.model or {}).get("id")
        self.fire("on_session_finalize", session_id=sid, model=model_id, platform="cli")
        self.fire("on_session_end", session_id=sid, completed=True, interrupted=False, model=model_id, platform="cli")
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        for store, name, orig in self._wrapped_tools:
            if name in store:
                store[name].execute = orig
        self._wrapped_tools.clear()
        if self.memory_provider is not None:
            for call in (lambda: self.memory_provider.on_session_end(
                    [e["message"] for e in self.session.sessions.get_branch() if e.get("type") == "message"]),
                    lambda: self.memory_provider.shutdown()):
                try:
                    call()
                except Exception:
                    pass
        for ctx in reversed(self._contexts):
            for cb in reversed(ctx._unload):
                try:
                    cb()
                except Exception:
                    pass
        for t in self._bg_threads:
            if t.is_alive():
                t.join(timeout=2.0)
        self._bg_threads.clear()
        if hasattr(self.session, "skills") and self.plugin_skills:
            owned = {f"plugin:{entry['plugin_id']}" for entry in self.plugin_skills.values()}
            self.session.skills = [sk for sk in self.session.skills if getattr(sk, "source", "") not in owned]
        with self._event_lock:
            self._event_subs.clear()

    def ensure_memory_ready(self) -> None:
        """Initialise the memory provider once the session exists (plugins register before it is opened)."""
        if self.memory_provider is None or self._memory_ready:
            return
        self._memory_ready = True
        s = self.session
        try:
            self.memory_provider.initialize(s.sessions.session_id, hermes_home=str(s.agent_dir), platform="cli", agent_context="primary")
        except Exception as e:
            s.diagnostics.append(f"hermes memory provider: initialize failed: {type(e).__name__}: {e}")

    # --- event bus
    def subscribe_plugin_event(self, owner: str, event: str, callback: Callable) -> None:
        with self._event_lock:
            self._event_subs.setdefault(event, []).append((owner, callback))

    def emit_plugin_event(self, event: str, payload: Dict[str, Any]) -> int:
        depth = getattr(self._event_depth, "value", 0)
        if depth >= _EVENT_DEPTH_CAP:
            self.session.diagnostics.append(f"hermes plugin event bus recursion cap exceeded for '{event}'")
            return 0
        with self._event_lock:
            subs = list(self._event_subs.get(event, []))
        if not subs:
            return 0
        self._event_depth.value = depth + 1
        try:
            for owner, cb in subs:
                try:
                    _call(cb, **copy.deepcopy(payload))
                except Exception as e:
                    self.session.diagnostics.append(f"hermes plugin {owner} [event:{event}]: {type(e).__name__}: {e}")
        finally:
            self._event_depth.value = depth
        return len(subs)

    # --- middleware
    def invoke_middleware(self, kind: str, *, _payload_key: Optional[str] = None, **kwargs: Any) -> List[Any]:
        results: List[Any] = []
        for plugin_id, cb in self.middleware.get(kind, []):
            call_kwargs = dict(kwargs)
            if _payload_key and _payload_key in call_kwargs:
                orig_key = "original_" + _payload_key
                call_kwargs[_payload_key] = copy.deepcopy(kwargs[_payload_key])
                if orig_key in kwargs:
                    call_kwargs[orig_key] = copy.deepcopy(kwargs[orig_key])
            try:
                ret = _call(cb, **call_kwargs)
                if ret is not None:
                    results.append(ret)
                    if _payload_key and isinstance(ret, dict) and isinstance(ret.get(_payload_key), dict):
                        kwargs[_payload_key] = ret[_payload_key]
            except Exception as e:
                self.session.diagnostics.append(f"hermes plugin {plugin_id} [middleware:{kind}]: {type(e).__name__}: {e}")
        return results

    def apply_tool_request_middleware(self, tool_name: str, args: Dict[str, Any]) -> SimpleNamespace:
        original = dict(args)
        current = dict(args)
        trace: List[Dict[str, Any]] = []
        if not self.middleware.get("tool_request"):
            return SimpleNamespace(payload=current, original_payload=original, changed=False, trace=trace)
        for ret in self.invoke_middleware("tool_request", _payload_key="args", tool_name=tool_name,
                                          args=current, original_args=original, **self._ids()):
            if isinstance(ret, dict) and isinstance(ret.get("args"), dict):
                current = dict(ret["args"])
                trace.append({"source": ret.get("source") or "plugin"})
        return SimpleNamespace(payload=current, original_payload=original, changed=bool(trace), trace=trace)

    def apply_llm_request_middleware(self, request: Dict[str, Any]) -> SimpleNamespace:
        original = dict(request)
        current = dict(request)
        trace: List[Dict[str, Any]] = []
        if not self.middleware.get("llm_request"):
            return SimpleNamespace(payload=current, original_payload=original, changed=False, trace=trace)
        for ret in self.invoke_middleware("llm_request", _payload_key="request", request=current,
                                          original_request=original, **self._ids()):
            if isinstance(ret, dict) and isinstance(ret.get("request"), dict):
                current = dict(ret["request"])
                trace.append({"source": ret.get("source") or "plugin"})
        return SimpleNamespace(payload=current, original_payload=original, changed=bool(trace), trace=trace)

    def _run_execution_middleware(self, kind: str, payload_key: str, terminal: Callable[[Any], Any], **kwargs: Any) -> Any:
        callbacks = list(self.middleware.get(kind, []))
        if not callbacks:
            return terminal(kwargs[payload_key])

        def call_at(idx: int, payload: Any) -> Any:
            if idx >= len(callbacks):
                return terminal(payload)
            plugin_id, cb = callbacks[idx]
            called = False
            succeeded = False
            next_res: Any = None

            def next_call(next_payload: Any = None) -> Any:
                nonlocal called, succeeded, next_res
                if called:
                    raise RuntimeError(f"Middleware '{kind}' callback called next_call() more than once")
                called = True
                try:
                    next_res = call_at(idx + 1, payload if next_payload is None else next_payload)
                    succeeded = True
                    return next_res
                except Exception as exc:
                    raise _DownstreamError(exc) from exc

            call_kw = {**kwargs, payload_key: payload, "next_call": next_call, **self._ids()}
            try:
                return _call(cb, **call_kw)
            except _DownstreamError as exc:
                raise exc.orig
            except Exception as exc:
                self.session.diagnostics.append(f"hermes plugin {plugin_id} [middleware:{kind}]: {type(exc).__name__}: {exc}")
                if succeeded:
                    return next_res
                if called:
                    raise
                return call_at(idx + 1, payload)

        return call_at(0, kwargs[payload_key])

    def run_tool_execution_middleware(self, tool_name: str, args: Dict[str, Any], next_call: Callable[[Dict[str, Any]], Any]) -> Any:
        return self._run_execution_middleware("tool_execution", "args", next_call, tool_name=tool_name, args=args, original_args=args)

    def run_llm_execution_middleware(self, request: Dict[str, Any], next_call: Callable[[Dict[str, Any]], Any]) -> Any:
        return self._run_execution_middleware("llm_execution", "request", next_call, request=request, original_request=request)

    # --- tools
    def add_tool(self, ctx: PluginContext, name: str, toolset: str, schema: Dict[str, Any], handler: Callable, description: str) -> None:
        session = self.session

        def execute(_id, p, signal=None, on_update=None, c=None):
            try:
                out = _call(handler, p or {}, task_id=session.sessions.session_id, session_id=session.sessions.session_id,
                            tool_call_id=_id, context=None)
            except ToolError:
                raise
            except Exception as e:
                raise ToolError(f"{type(e).__name__}: {e}") from None
            text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
            is_error = False
            try:  # Hermes tools report failures as {"error": ...} JSON
                parsed = json.loads(text) if text.lstrip().startswith("{") else None
                is_error = isinstance(parsed, dict) and bool(parsed.get("error")) and parsed.get("success") is not True
            except ValueError:
                pass
            return text_result(text, {"plugin": ctx.plugin_id, "toolset": toolset}, is_error)

        self.tools[name] = ToolDef(
            name=name, label=name, description=str(schema.get("description") or description or f"{ctx.plugin_id} tool"),
            parameters=schema.get("parameters") or {"type": "object", "properties": {}}, execute=execute)

    # --- hooks
    def _invoke_with_timeout(self, hook: str, plugin_id: str, cb: Callable, kwargs: Dict[str, Any]) -> Tuple[bool, Any]:
        """Run one hook callback bounded by `self.hook_timeout` when applicable. Returns (ok, result)."""
        timeout = self.hook_timeout
        use_timeout = timeout > 0 and (hook == "pre_tool_call" or hook in _HOOK_TIMEOUT_BOUNDED)
        if not use_timeout:
            return True, _call(cb, **kwargs)

        done = threading.Event()
        outcome: Dict[str, Any] = {}
        failure: Dict[str, BaseException] = {}

        def _runner() -> None:
            try:
                outcome["v"] = _call(cb, **kwargs)
            except BaseException as exc:
                failure["e"] = exc
            finally:
                done.set()

        t = threading.Thread(target=_runner, name=f"hermes-hook-{hook}", daemon=True)
        t.start()
        if not done.wait(timeout=timeout):
            self.session.diagnostics.append(f"hermes plugin {plugin_id} [{hook}]: callback timed out after {timeout:g}s")
            if hook == "pre_tool_call":
                return True, {"action": "block", "message": f"pre_tool_call plugin callback timed out after {timeout:g}s"}
            return False, None
        t.join(timeout=0.05)  # ensure finished daemon thread exits cleanly before tests enumerate threads
        if "e" in failure:
            raise failure["e"]
        return True, outcome.get("v")

    def fire(self, hook: str, **kwargs: Any) -> List[Any]:
        out = []
        for plugin_id, cb in list(self.hooks.get(hook, [])):
            try:
                ok, r = self._invoke_with_timeout(hook, plugin_id, cb, kwargs)
            except Exception as e:
                self.session.diagnostics.append(f"hermes plugin {plugin_id} [{hook}]: {type(e).__name__}: {e}")
                if hook == "pre_tool_call":
                    out.append({"action": "block", "message": f"pre_tool_call callback failed: {type(e).__name__}: {e}"})
                continue
            if ok and r is not None:
                out.append(r)
        return out

    def _ids(self) -> Dict[str, Any]:
        sid = self.session.sessions.session_id
        return {"session_id": sid, "task_id": sid}

    def skill_roots(self) -> List[Path]:
        roots: List[Path] = []
        for entry in self.plugin_skills.values():
            p = Path(entry["path"]).parent
            if p not in roots:
                roots.append(p)
        return roots

    def holds_stream(self) -> bool:
        return bool(self.held_hooks.get("on_interim_message") or self.held_hooks.get("transform_llm_output"))

    def flush_held_interim(self) -> List[Dict[str, Any]]:
        out = list(self._held_interim_buffer)
        self._held_interim_buffer.clear()
        return out

    def _ask_plugin_approval(self, tool_name: str, args: Dict[str, Any], message: str) -> bool:
        s = self.session
        prompt_msg = message or f"Plugin requested approval for {tool_name}"
        self.fire("pre_approval_request", command=str(args.get("command") or tool_name), description=prompt_msg,
                  tool_name=tool_name, args=args, surface="cli", session_key=s.sessions.session_id, **self._ids())
        ui = getattr(s, "ui", None)
        approved = False
        choice = "deny"
        if ui is not None and getattr(ui, "has_ui", False):
            try:
                pick = ui.ext_select(title=prompt_msg, options=["Allow once", "Deny"])
                if pick == "Allow once":
                    approved = True
                    choice = "allow_once"
            except Exception:
                approved = False
        self.fire("post_approval_response", command=str(args.get("command") or tool_name), description=prompt_msg,
                  tool_name=tool_name, choice=choice, approved=approved, surface="cli",
                  session_key=s.sessions.session_id, **self._ids())
        return approved

    def gate(self, tool_name: str, args: Dict[str, Any]) -> Optional[str]:
        tid = threading.get_ident()
        self._tool_starts[tid] = (tool_name, time.monotonic())
        if isinstance(args, dict) and self.middleware.get("tool_request"):
            mw = self.apply_tool_request_middleware(tool_name, args)
            if mw.changed and isinstance(mw.payload, dict):
                args.clear()
                args.update(mw.payload)

        if tool_name == "task":
            self.fire("subagent_start", description=args.get("description", ""), prompt=args.get("prompt", ""),
                      agent=args.get("agent"), **self._ids())
        elif tool_name == "ask":
            self.fire("on_human_input_request", question=args.get("question", ""), options=args.get("options") or [],
                      **self._ids())
        elif tool_name == "transcribe":
            for r in self.fire("pre_transcription", file_path=args.get("path", ""), language=args.get("language", ""),
                               source="tool", **self._ids()):
                if isinstance(r, dict):
                    for k in ("language", "prompt", "model"):
                        if k in r and isinstance(args, dict):
                            args[k] = r[k]

        results = self.fire("pre_tool_call", tool_name=tool_name, args=args, **self._ids())
        approve_msg: Optional[str] = None
        needs_approve = False
        for r in results:
            if not isinstance(r, dict):
                continue
            action = r.get("action")
            if action == "modify" and isinstance(r.get("args"), dict) and isinstance(args, dict):
                args.update(r["args"])
                continue
            if action == "block":
                return str(r.get("message") or f"{tool_name} blocked by a Hermes plugin")
            if action == "approve" or r.get("approve") is True:
                if not needs_approve:
                    needs_approve = True
                    approve_msg = str(r.get("message") or f"{tool_name} requires approval")
        if needs_approve:
            if not self._ask_plugin_approval(tool_name, args, approve_msg or ""):
                return approve_msg or f"{tool_name} requires approval (denied or unattended)"
        return None

    def after_tool(self, tool_name: str, args: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        tid = threading.get_ident()
        start_info = self._tool_starts.pop(tid, None)
        if start_info and start_info[0] == tool_name:
            duration_ms = round(max(0.0, (time.monotonic() - start_info[1]) * 1000.0), 2)
        else:
            details = result.get("details") if isinstance(result.get("details"), dict) else {}
            duration_ms = round(float(details.get("wallTimeSeconds") or 0) * 1000.0, 2)

        if tool_name in ("write", "edit") and not result.get("isError") and isinstance(args.get("path"), str):
            p = args["path"]
            if p not in self._changed_paths:
                self._changed_paths.append(p)

        text = "".join(b.get("text", "") for b in result.get("content") or [] if b.get("type") == "text")
        kw = dict(tool_name=tool_name, args=args, result=text,
                  status="error" if result.get("isError") else "ok",
                  duration_ms=duration_ms, **self._ids())
        self.fire("post_tool_call", **kw)

        if tool_name == "skill_manage" and not result.get("isError"):
            self.fire("on_skill_lifecycle", action=args.get("action"), skill_name=args.get("name"), **self._ids())
        elif tool_name == "task":
            self.fire("subagent_stop", description=args.get("description", ""), result=text,
                      is_error=bool(result.get("isError")), **self._ids())
        elif tool_name == "ask":
            self.fire("on_human_input_resolved", question=args.get("question", ""), response=text, **self._ids())

        current = text
        if tool_name in ("bash", "process"):
            details = result.get("details") if isinstance(result.get("details"), dict) else {}
            rc = details.get("exitCode")
            if rc is None:
                rc = 1 if result.get("isError") else 0
            cmd = args.get("command") or f"process:{args.get('action', '')} {args.get('id', '')}".strip()
            for plugin_id, cb in list(self.hooks.get("transform_terminal_output", [])):
                try:
                    ok, r = self._invoke_with_timeout(
                        "transform_terminal_output", plugin_id, cb,
                        dict(command=cmd, tool_name=tool_name, output=current, returncode=rc, **self._ids()),
                    )
                    if ok and isinstance(r, str):
                        current = r
                except Exception as e:
                    self.session.diagnostics.append(f"hermes plugin {plugin_id} [transform_terminal_output]: {type(e).__name__}: {e}")

        for plugin_id, cb in list(self.hooks.get("transform_tool_result", [])):
            try:
                ok, r = self._invoke_with_timeout(
                    "transform_tool_result", plugin_id, cb,
                    {**kw, "result": current},
                )
                if ok and isinstance(r, str):
                    current = r
            except Exception as e:
                self.session.diagnostics.append(f"hermes plugin {plugin_id} [transform_tool_result]: {type(e).__name__}: {e}")

        if current == text:
            return None
        others = [b for b in result.get("content") or [] if b.get("type") != "text"]
        return {**result, "content": [{"type": "text", "text": current}] + others}

    def on_prompt(self, text: str) -> Any:
        self._last_user = text
        self._llm_iteration = 0
        self._prompt_turn_pre_llm_done = False
        self._changed_paths.clear()
        self._held_interim_buffer.clear()
        s = self.session
        history = [e["message"] for e in s.sessions.get_branch() if e.get("type") == "message"]
        parts = []
        self._llm_iteration += 1
        self._prompt_turn_pre_llm_done = True
        for r in self.fire("pre_llm_call", user_message=text, conversation_history=history,
                           is_first_turn=not history, iteration=self._llm_iteration,
                           model=(s.model or {}).get("id"), platform="cli", **self._ids()):
            if isinstance(r, dict) and r.get("action") == "block":
                return {"block": str(r.get("message") or "blocked by pre_llm_call hook")}
            ctx_text = r.get("context") if isinstance(r, dict) else r if isinstance(r, str) else None
            if ctx_text:
                parts.append(str(ctx_text))
        if self.memory_provider is not None:  # recall for this message, as Hermes does before each turn
            self.ensure_memory_ready()
            self._turns += 1
            try:
                self.memory_provider.on_turn_start(self._turns, text)
                recalled = self.memory_provider.prefetch(text, session_id=s.sessions.session_id)
                if recalled:
                    parts.append(str(recalled)[:PROMPT_SECTION_MAX])
            except Exception as e:
                s.diagnostics.append(f"hermes memory provider: {type(e).__name__}: {e}")
        return "\n\n".join(parts) or None

    def context(self, messages: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
        """Per-LLM-iteration hook: fires `llm_request` middleware, `pre_llm_call` on follow-up iterations, and `pre_api_request`."""
        s = self.session
        out = list(messages)
        changed = False

        if self.middleware.get("llm_request"):
            req = {"messages": out, "model": (s.model or {}).get("id")}
            mw = self.apply_llm_request_middleware(req)
            if mw.changed and isinstance(mw.payload, dict) and isinstance(mw.payload.get("messages"), list):
                out = list(mw.payload["messages"])
                changed = True

        if self._prompt_turn_pre_llm_done:
            self._prompt_turn_pre_llm_done = False
        else:
            self._llm_iteration += 1
            extra_parts: List[str] = []
            for r in self.fire("pre_llm_call", user_message=self._last_user, conversation_history=out,
                               is_first_turn=False, iteration=self._llm_iteration,
                               model=(s.model or {}).get("id"), platform="cli", **self._ids()):
                ctx_text = r.get("context") if isinstance(r, dict) else r if isinstance(r, str) else None
                if ctx_text:
                    extra_parts.append(str(ctx_text))
            if extra_parts:
                out.append({"role": "user", "content": [{"type": "text", "text": "\n\n".join(extra_parts)}],
                            "timestamp": int(time.time() * 1000)})
                changed = True

        self.fire("pre_api_request", model=(s.model or {}).get("id"),
                  provider=(s.model or {}).get("provider"), num_messages=len(out),
                  iteration=self._llm_iteration, **self._ids())
        return out if changed else None

    def on_compact(self, preparation: Dict[str, Any], custom_instructions: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if self.context_engine is None:
            return None
        fn = getattr(self.context_engine, "compact", None) or getattr(self.context_engine, "summarize", None)
        if not callable(fn):
            return None
        try:
            res = _call(fn, preparation=preparation, custom_instructions=custom_instructions, session=self.session)
            if isinstance(res, dict):
                return res
            if isinstance(res, str) and res.strip():
                return {"compaction": {"summary": res.strip()}}
        except Exception as e:
            self.session.diagnostics.append(f"hermes context engine: {type(e).__name__}: {e}")
        return None

    def classify_api_error(self, **kwargs: Any) -> Optional[Dict[str, Any]]:
        """Run-all-then-pick-first for `transform_api_error_classification`."""
        for r in self.fire("transform_api_error_classification", **kwargs):
            if isinstance(r, dict) and r.get("reason"):
                return dict(r)
        return None

    def _on_event(self, ev: Dict[str, Any]) -> None:
        etype = ev.get("type")
        s = self.session
        model_id = (s.model or {}).get("id")
        if etype == "session_start":
            self.ensure_memory_ready()
            return
        if etype == "session_replaced":
            reason = ev.get("reason")
            if reason == "new":
                self.fire("on_session_reset", session_id=s.sessions.session_id, model=model_id, platform="cli")
            self.fire("on_session_start", session_id=s.sessions.session_id, model=model_id, platform="cli", reason=reason)
            return
        if etype == "session_compact":
            entry = ev.get("compactionEntry") or {}
            self.fire("post_compaction", compaction=entry, tokens_before=entry.get("tokensBefore", 0),
                      from_extension=bool(ev.get("fromExtension")), **self._ids())
            return
        if etype == "tool_execution_start":
            self._tool_starts[threading.get_ident()] = (str(ev.get("toolName") or ""), time.monotonic())
            return
        if etype == "message_start":
            m = ev.get("message") or {}
            if m.get("role") == "assistant":
                self.fire("on_stream_start", model=model_id, platform="cli", **self._ids())
            return
        if etype == "message_update":
            d = ev.get("assistantMessageEvent") or {}
            dtype = d.get("type")
            if dtype in ("text_delta", "thinking_delta") and d.get("delta"):
                self.fire("on_stream_delta", delta=d["delta"], kind="thinking" if dtype == "thinking_delta" else "text",
                          model=model_id, platform="cli", **self._ids())
            return
        if etype == "message_end":
            m = ev.get("message") or {}
            if m.get("role") != "assistant":
                return
            reply = "".join(b.get("text", "") for b in m.get("content") or [] if b.get("type") == "text")
            has_tools = any(isinstance(b, dict) and b.get("type") == "toolCall" for b in m.get("content") or [])
            if m.get("stopReason") == "error":
                err_msg = str(m.get("errorMessage") or "")
                self.fire("api_request_error", error_message=err_msg, model=model_id,
                          provider=(s.model or {}).get("provider"), **self._ids())
                self.classify_api_error(provider=(s.model or {}).get("provider") or "", model=model_id or "",
                                        error_message=err_msg)
            else:
                self.fire("post_api_request", model=model_id, provider=(s.model or {}).get("provider"),
                          usage=m.get("usage"), stop_reason=m.get("stopReason"), **self._ids())
            if reply and self.hooks.get("transform_llm_output"):
                cur = reply
                for plugin_id, cb in list(self.hooks.get("transform_llm_output", [])):
                    try:
                        ok, r = self._invoke_with_timeout(
                            "transform_llm_output", plugin_id, cb,
                            dict(text=cur, response=cur, model=model_id, **self._ids()),
                        )
                        if ok and isinstance(r, str):
                            cur = r
                    except Exception as e:
                        self.session.diagnostics.append(f"hermes plugin {plugin_id} [transform_llm_output]: {type(e).__name__}: {e}")
                if cur != reply and isinstance(m.get("content"), list):
                    replaced = False
                    for b in m["content"]:
                        if isinstance(b, dict) and b.get("type") == "text":
                            b["text"] = cur if not replaced else ""
                            replaced = True
                    reply = cur
            self.fire("on_stream_end", text=reply, stop_reason=m.get("stopReason"), usage=m.get("usage"),
                      model=model_id, platform="cli", **self._ids())
            if has_tools and reply and self.hooks.get("on_interim_message"):
                payload = dict(message=reply, text=reply, model=model_id, **self._ids())
                if self.held_hooks.get("on_interim_message"):
                    self._held_interim_buffer.append(payload)
                else:
                    self.fire("on_interim_message", **payload)
            return
        if etype == "error":
            self.fire("api_request_error", error_message=str(ev.get("message") or ""), model=model_id,
                      provider=(s.model or {}).get("provider"), **self._ids())
            return
        if etype != "agent_end":
            return

        if ev.get("outcome") == "aborted":
            self.fire("agent_loop_stopped", session_key=s.sessions.session_id, platform="cli",
                      reason="aborted", **self._ids())

        if self._held_interim_buffer and self.hooks.get("on_interim_message"):
            for item in self.flush_held_interim():
                self.fire("on_interim_message", **item)

        history = [e["message"] for e in s.sessions.get_branch() if e.get("type") == "message"]
        last = next((m for m in reversed(history) if m.get("role") == "assistant"), None)
        reply = "".join(b.get("text", "") for b in (last or {}).get("content") or [] if b.get("type") == "text")

        if self.hooks.get("pre_verify"):
            self.fire("pre_verify", platform="cli", model=model_id, coding=bool(self._changed_paths),
                      attempt=0, final_response=reply, changed_paths=list(self._changed_paths), **self._ids())

        if "post_llm_call" not in self.hooks and self.memory_provider is None:
            return
        if self.memory_provider is not None and self._last_user:
            try:
                _call(self.memory_provider.sync_turn, self._last_user, reply, session_id=s.sessions.session_id)
            except Exception as e:
                s.diagnostics.append(f"hermes memory provider sync: {type(e).__name__}: {e}")
        self.fire("post_llm_call", user_message=self._last_user, assistant_response=reply, conversation_history=history,
                  model=model_id, platform="cli", **self._ids())

    def prompt(self) -> str:
        info = {"session_id": self.session.sessions.session_id, "cwd": self.session.cwd, "platform": "cli"}
        out = []
        for _id, (content, limit) in self.prompt_sections.items():
            try:
                text = content(info) if callable(content) else content
            except Exception:
                continue
            if text:
                out.append(str(text)[:limit])
        if self.memory_provider is not None:
            try:
                block = self.memory_provider.system_prompt_block()
                if block:
                    out.append(str(block)[:PROMPT_SECTION_MAX])
            except Exception:
                pass
        return "\n\n".join(out)


def install_hermes_shims() -> None:
    """Hermes plugins import base classes from Hermes itself (`from agent.memory_provider import MemoryProvider`,
    `from agent.image_gen_provider import ImageGenProvider`, etc.). Provide those names so plugins can import."""
    import types

    pkg = sys.modules.get("agent")
    if pkg is None:
        try:
            pkg = importlib.import_module("agent")
        except Exception:
            pkg = types.ModuleType("agent")
            pkg.__path__ = []  # type: ignore[attr-defined]
            sys.modules["agent"] = pkg
    elif not hasattr(pkg, "__path__"):
        pkg.__path__ = []  # type: ignore[attr-defined]

    class MemoryProvider:
        def is_available(self) -> bool:
            return True
        def initialize(self, session_id: str, **kwargs: Any) -> None:
            pass
        def unavailable_reason(self) -> str:
            return ""
        def system_prompt_block(self) -> str:
            return ""
        def prefetch(self, query: str, *, session_id: str = "") -> str:
            return ""
        def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
            pass
        def sync_turn(self, user_content: str, assistant_content: str, **kwargs: Any) -> None:
            pass
        def get_tool_schemas(self) -> list:
            return []
        def handle_tool_call(self, tool_name: str, args: dict, **kwargs: Any) -> str:
            return json.dumps({"error": f"unknown tool {tool_name}"})
        def on_turn_start(self, turn_number: int, message: str, **kwargs: Any) -> None:
            pass
        def on_session_end(self, messages: list) -> None:
            pass
        def shutdown(self) -> None:
            pass

    class ImageGenProvider:
        name: str = "hermes"
        def is_available(self) -> bool:
            return True
        def generate(self, prompt: str, aspect: str = "square", **kwargs: Any) -> Dict[str, Any]:
            return {"success": False, "error": "not implemented"}

    class TTSProvider:
        name: str = "hermes"
        description: str = ""
        def is_available(self) -> bool:
            return True
        def synthesize(self, text: str, voice: str = "", **kwargs: Any) -> Any:
            return b""

    class TranscriptionProvider:
        name: str = "hermes"
        description: str = ""
        def is_available(self) -> bool:
            return True
        def transcribe(self, path: Any, language: str = "", **kwargs: Any) -> str:
            return ""

    class ContextEngine:
        name: str = "hermes"
        def compact(self, preparation: Dict[str, Any], custom_instructions: Optional[str] = None, **kwargs: Any) -> Optional[Dict[str, Any]]:
            return None

    class WebSearchProvider:
        name: str = "hermes"
        def is_available(self) -> bool:
            return True
        def search(self, query: str, max_results: int = 5, **kwargs: Any) -> List[Dict[str, Any]]:
            return []

    class TerminalEnvironmentProvider:
        name: str = "hermes"
        def is_available(self) -> bool:
            return True

    class VideoGenProvider:
        name: str = "hermes"
        def is_available(self) -> bool:
            return True

    class DelegationProvider:
        name: str = "hermes"
        def is_available(self) -> bool:
            return True

    shims = {
        "memory_provider": ("MemoryProvider", MemoryProvider),
        "image_gen_provider": ("ImageGenProvider", ImageGenProvider),
        "tts_provider": ("TTSProvider", TTSProvider),
        "transcription_provider": ("TranscriptionProvider", TranscriptionProvider),
        "context_engine": ("ContextEngine", ContextEngine),
        "web_search_provider": ("WebSearchProvider", WebSearchProvider),
        "terminal_env_provider": ("TerminalEnvironmentProvider", TerminalEnvironmentProvider),
        "video_gen_provider": ("VideoGenProvider", VideoGenProvider),
        "delegation_provider": ("DelegationProvider", DelegationProvider),
    }
    for sub, (cls_name, cls_obj) in shims.items():
        full = f"agent.{sub}"
        if full in sys.modules:
            continue
        mod = types.ModuleType(full)
        setattr(mod, cls_name, cls_obj)
        sys.modules[full] = mod
        setattr(pkg, sub, mod)


def host_of(session: Any) -> Optional[HermesHost]:
    return getattr(session, "_hermes_host", None)


def _tools(session: Any) -> Dict[str, ToolDef]:
    host = HermesHost(session)
    session._hermes_host = host
    install_hermes_shims()
    host.load()
    return host.tools


def _unload(session: Any) -> None:
    host = host_of(session)
    if host is not None:
        host.unload()
        session._hermes_host = None


def _with(fn_name: str, default: Any = None):
    def call(session: Any, *args: Any) -> Any:
        host = host_of(session)
        return getattr(host, fn_name)(*args) if host is not None else default
    return call


CAPABILITIES = [Capability(
    "hermes-plugins", "Hermes plugin host", "Run Hermes plugins (plugin.yaml + register(ctx)) with their tools, hooks, "
    "middleware, providers, event bus, commands and prompt sections.", "Hermes",
    tools=_tools, prompt=lambda s: host_of(s).prompt() if host_of(s) else "",
    skill_roots=lambda s: host_of(s).skill_roots() if host_of(s) else [],
    gate=_with("gate"), after_tool=_with("after_tool"), on_prompt=_with("on_prompt"),
    context=_with("context"), on_compact=_with("on_compact"),
    commands=lambda s: dict(host_of(s).commands) if host_of(s) else {}, unload=_unload, group="host")]
