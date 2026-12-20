"""AgentSession: Pi's agent loop, queues, compaction, retries and session operations.

Event names and ordering follow docs/extensions.md "Lifecycle Overview":
  input -> before_agent_start -> agent_start -> [turn_start -> context -> before_provider_request -> message_* ->
  (tool_execution_start -> tool_call -> tool_execution_update* -> tool_result -> tool_execution_end)* -> turn_end]* ->
  agent_end -> agent_settled
Every event goes to UI subscribers and to the extension host (which runs real Pi extension handlers).
"""
from __future__ import annotations

import copy
import json
import re
import os
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import resources as res
from .ai.models import AUTHORITATIVE_DISCOVERY
from .ai import AbortSignal, AbortedError, AuthStorage, ModelRegistry, ProviderError, THINKING_LEVELS, clamp_thinking, empty_usage, model_key
from .ai import stream as ai_stream
from .ai.stream import complete as ai_complete
from .prompt import PromptOptions, build_sections, render
from .session import SessionManager, convert_to_llm, now_ms
from .tools import ALL_TOOL_NAMES, DEFAULT_TOOLS, ToolContext, ToolDef, ToolError, create_all_tools, resolve_tool_list, run_shell
from .tools.truncate import truncate_tail

SUMMARIZATION_SYSTEM_PROMPT = ("You are a context summarization assistant. Your task is to read a conversation between a user and an AI "
                               "assistant, then produce a structured summary following the exact format specified.\n\nDo NOT continue "
                               "the conversation. Do NOT respond to any questions in the conversation. ONLY output the structured summary.")
SUMMARIZATION_PROMPT = """The messages above are a conversation to summarize. Create a structured context checkpoint summary that another LLM will use to continue the work.

Use this EXACT format:

## Goal
[What is the user trying to accomplish? Can be multiple items if the session covers different tasks.]

## Constraints & Preferences
- [Any constraints, preferences, or requirements mentioned by user]
- [Or "(none)" if none were mentioned]

## Progress
### Done
- [x] [Completed tasks/changes]

### In Progress
- [ ] [Current work]

### Blocked
- [Issues preventing progress, if any]

## Key Decisions
- **[Decision]**: [Brief rationale]

## Next Steps
1. [Ordered list of what should happen next]

## Critical Context
- [Any data, examples, or references needed to continue]
- [Or "(none)" if not applicable]

Keep each section concise. Preserve exact file paths, function names, and error messages."""
UPDATE_SUMMARIZATION_PROMPT = ("The messages above are NEW conversation messages to incorporate into the existing summary provided in "
                               "<previous-summary> tags.\n\nUpdate the existing structured summary with new information. PRESERVE all "
                               "existing information, ADD new progress, decisions and context, move finished items to Done, and update "
                               "Next Steps. Use the same EXACT format as the previous summary. Preserve exact file paths, function "
                               "names, and error messages.")


def block_images(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """`images.blockImages`: no image ever reaches the model; each is replaced by a short text note."""
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "image" for b in c):
            c = [{"type": "text", "text": "[Image omitted: images.blockImages is enabled]"} if b.get("type") == "image" else b for b in c]
            m = dict(m, content=c)
        out.append(m)
    return out


def estimate_tokens(obj: Any) -> int:
    return max(1, len(json.dumps(obj, ensure_ascii=False)) // 4)


def text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def serialize_conversation(messages: List[Dict[str, Any]]) -> str:
    parts = []
    for m in messages:
        if m["role"] == "user":
            t = text_of(m["content"])
            if t:
                parts.append(f"[User]: {t}")
        elif m["role"] == "assistant":
            calls = [f"{b['name']}(" + ", ".join(f"{k}={json.dumps(v)}" for k, v in (b.get("arguments") or {}).items()) + ")"
                     for b in m["content"] if b.get("type") == "toolCall"]
            if any(b.get("type") == "text" for b in m["content"]):
                parts.append(f"[Assistant]: {text_of(m['content'])}")
            if calls:
                parts.append(f"[Assistant tool calls]: {'; '.join(calls)}")
        elif m["role"] == "toolResult":
            t = text_of(m["content"])
            if t:
                parts.append(f"[Tool result]: {t[:2000] + ('...' if len(t) > 2000 else '')}")
    return "\n\n".join(parts)


class NullHost:
    """Extension host stand-in when extensions are disabled or Node is unavailable."""
    tools: Dict[str, ToolDef] = {}
    commands: Dict[str, Dict[str, Any]] = {}
    command_list: List[Dict[str, Any]] = []
    shortcuts: Dict[str, Dict[str, Any]] = {}
    flags: Dict[str, Any] = {}
    extensions: List[Dict[str, Any]] = []
    mcp_servers: Dict[str, Dict[str, Any]] = {}
    features: Dict[str, Any] = {"terminalInput": 0, "autocomplete": False, "triggerCharacters": [], "editor": False,
                                "markdownTransformers": 0}
    available = False

    def terminal_input(self, data: str):
        return data

    def markdown_transform(self, markdown: str, *a, **k) -> str:
        return markdown

    def emit(self, event: str, payload: Dict[str, Any]) -> Any:
        return None

    def has(self, event: str) -> bool:
        return False

    def run_command(self, name: str, args: str, id: Optional[str] = None) -> None:
        raise KeyError(name)

    def shutdown(self) -> None:
        pass


@dataclass
class SessionOptions:
    cwd: str
    model: Optional[str] = None
    provider: Optional[str] = None
    api_key: Optional[str] = None
    thinking: Optional[str] = None
    tools: Optional[str] = None             # --tools list
    exclude_tools: List[str] = field(default_factory=list)
    no_builtin_tools: bool = False
    no_tools: bool = False
    no_session: bool = False
    session: Optional[str] = None           # path or id
    continue_recent: bool = False
    session_dir: Optional[str] = None
    session_name: Optional[str] = None
    extensions: List[str] = field(default_factory=list)
    no_extensions: bool = False
    skills: List[str] = field(default_factory=list)
    no_skills: bool = False
    prompt_templates: List[str] = field(default_factory=list)
    no_prompt_templates: bool = False
    no_context_files: bool = False
    system_prompt: Optional[str] = None
    append_system_prompt: Optional[str] = None
    approve: Optional[bool] = None          # -a / -na
    mode: str = "interactive"               # interactive | print | json | rpc
    omni_plugin_dir: Optional[str] = None   # Omni's plugins/pi folder (extra extension root)
    agent_dir: Optional[str] = None
    profile: Optional[str] = None           # profiles/<name>.json; None -> "pi"
    no_mcp: bool = False                    # --no-mcp
    capabilities: Optional[List[str]] = None  # explicit capability list (overrides the profile and the user overlay)



class _ClaudeToolBridge:
    """Omni's own tools for Claude Code (claude-cli): listed and run through the session's normal tool pipeline (gates,
    hooks, permission prompts) when Claude Code calls mcp__omni__<name>. Called from the approval server's thread."""

    def __init__(self, session: "AgentSession"):
        self.s = session

    def names(self) -> List[str]:
        return [t.name for t in self.s.claude_bridged_tools()]

    def list(self) -> List[Dict[str, Any]]:
        out = []
        for t in self.s.claude_bridged_tools():
            schema = t.parameters if isinstance(t.parameters, dict) and t.parameters else {"type": "object", "properties": {}}
            out.append({"name": t.name, "description": (t.description or t.name)[:4000], "inputSchema": schema})
        return out

    def call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        tools = {t.name: t for t in self.s.claude_bridged_tools()}
        if name not in tools:
            return {"content": [{"type": "text", "text": f"Omni tool {name} is not available in this profile"}], "isError": True}
        import uuid as _uuid
        msg = self.s._run_tool({"id": f"claude-{_uuid.uuid4().hex[:12]}", "name": name, "arguments": args}, tools,
                               nested=self.s.signal is None)
        return {"content": msg.get("content") or [], "isError": bool(msg.get("isError"))}

class _CapturePort:
    """Wraps the window for commands Claude Code runs: everything still shows to the user, and the text comes back."""

    def __init__(self, port: Any):
        self._p, self.lines = port, []

    def notify(self, text: str, level: str = "info") -> None:
        self.lines.append(str(text))
        self._p.notify(text, level)

    def show(self, title: str, lines: Any) -> Any:
        self.lines.append(f"{title}:\n" + "\n".join(str(x) for x in (lines or [])))
        return self._p.show(title, lines)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._p, name)


class _ClaudeControl:
    """omni_status / omni_command / omni_task for Claude Code (claude-cli), called from the approval server's thread."""
    REFUSED = {"new", "resume", "quit", "exit", "fork", "tree", "login", "logout", "clear"}
    AFTER_TURN = {"reload", "profile", "compact"}

    def __init__(self, session: "AgentSession"):
        self.s = session

    def __call__(self, body: Dict[str, Any]) -> Dict[str, Any]:
        action = str(body.get("action") or "")
        if action == "status":
            return {"text": self.s.claude_status_text()}
        if action == "task":
            from .caps.task import _tools as _task_tools
            import uuid as _uuid
            tools = _task_tools(self.s)
            args = {k: body[k] for k in ("prompt", "model", "read_only", "description") if body.get(k) not in (None, "")}
            msg = self.s._run_tool({"id": f"claude-{_uuid.uuid4().hex[:12]}", "name": "task", "arguments": args}, tools,
                                   nested=self.s.signal is None)
            text = "\n".join(str(b.get("text") or "") for b in (msg.get("content") or []) if isinstance(b, dict))
            return {"text": text or "(no output)", "isError": bool(msg.get("isError"))}
        if action == "command":
            return self.command(str(body.get("command") or "").strip())
        return {"text": f"unknown action {action}", "isError": True}

    def command(self, text: str) -> Dict[str, Any]:
        s = self.s
        port = getattr(s, "command_port", None)
        if port is None:
            return {"text": "Omni commands need the Omni window.", "isError": True}
        if not text.startswith("/"):
            text = "/" + text
        name, _, args = text[1:].partition(" ")
        name, args = name.strip().lower(), args.strip()
        if name in self.REFUSED:
            return {"text": f"/{name} would end or replace this conversation; ask the user to run it.", "isError": True}
        if name == "claude-permissions" or "permissionmode" in text.lower().replace("-", "").replace(" ", ""):
            ok = s._claude_approve("Omni: change permission mode", {"command": text}) if getattr(s.ui, "has_ui", False) else {}
            if (ok or {}).get("behavior") != "allow":
                return {"text": "denied by user", "isError": True}
        port.notify(f"⚙ Claude ran {text}", "info")
        from .commands import Commands
        if name in self.AFTER_TURN:
            def later() -> None:
                for _ in range(7200):
                    if s.signal is None:
                        break
                    time.sleep(0.5)
                time.sleep(0.5)
                Commands(s, port).run(name, args)
            threading.Thread(target=later, daemon=True, name="omni-claude-after-turn").start()
            return {"text": f"/{name} queued: it runs right after this reply ends."}
        cap = _CapturePort(port)
        if not Commands(s, cap).run(name, args):
            return {"text": f"Unknown command /{name}.", "isError": True}
        out = "\n".join(cap.lines) or "(done)"
        if s.model.get("api") == "claude-cli":          # model / permission mode switch in place, right now
            from .ai.claude_cli import apply_live
            cc = s.settings.get("claudeCli") or {}
            if name in ("model", "claude-permissions"):
                out += "\n" + apply_live(str(s.sessions.session_id),
                                         model=str(s.model.get("cliModel") or s.model.get("id")) if name == "model" else None,
                                         mode=str(cc.get("permissionMode") or "") if name == "claude-permissions" else None)
        elif name == "model":
            out += "\nThis chat moves to that model from the next message."
        return {"text": out}


class AgentSession:
    def __init__(self, opts: SessionOptions, ui: Any = None):
        self.opts = opts
        self.cwd = os.path.abspath(opts.cwd)
        self.agent_dir = Path(opts.agent_dir) if opts.agent_dir else res.agent_dir()
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.ui = ui  # object implementing ui.* methods used by extensions (select/confirm/input/notify/...)
        from .caps import CapabilityManager
        self._no_extensions_flag = opts.no_extensions  # the user's own flags, kept apart from what a profile decides
        self._no_skills_flag = opts.no_skills
        self._no_prompt_templates_flag = opts.no_prompt_templates
        self._no_context_files_flag = opts.no_context_files
        self._omni_plugin_dir_initial = opts.omni_plugin_dir
        self.base_profile: Dict[str, Any] = {}
        self.profile: Dict[str, Any] = {}
        self._resolve_profile(opts.profile)
        self.caps = CapabilityManager(self)
        self._apply_profile_flags()
        self.omni_tools: Dict[str, ToolDef] = {}
        self.gate = None
        self.listeners: List[Callable[[Dict[str, Any]], None]] = []
        self.trust_store = res.TrustStore(self.agent_dir)
        self.trusted = self._resolve_trust()
        self.settings = res.Settings(self.agent_dir, self.cwd, self.trusted)
        self.registry = ModelRegistry(self.agent_dir)
        self.auth = AuthStorage(self.agent_dir, self.registry)
        if opts.api_key and opts.provider:
            self.auth.set_runtime_api_key(opts.provider, opts.api_key)
        sdir = opts.session_dir or os.environ.get("PI_CODING_AGENT_SESSION_DIR") or self.settings.get("sessionDir")
        self.sessions = SessionManager(self.cwd, self.agent_dir, Path(sdir) if sdir else None, persist=not opts.no_session)
        self.diagnostics: List[str] = list(self.registry.errors)
        self.ext: Any = NullHost()
        self.builtin_tools: Dict[str, ToolDef] = create_all_tools(self.cwd, lambda: self.settings.data, self._bash_env)
        from .codemode import Codemode
        from .toolsearch import make_tool_search
        self.codemode = Codemode(self)
        self.builtin_tools["codemode"] = self.codemode.tool          # registered inactive, like Pi's built-in extensions
        self.builtin_tools["tool_search"] = make_tool_search(self)
        self.mcp: Any = None
        self._mcp_auto: set = set()
        self.active_tool_names: List[str] = []
        self.model: Optional[Dict[str, Any]] = None
        self.thinking_level: str = "off"
        self.scoped_models: List[Dict[str, Any]] = []
        self.signal: Optional[AbortSignal] = None
        self.is_streaming = False
        self._lock = threading.RLock()
        self.steer_queue: List[Dict[str, Any]] = []
        self.follow_queue: List[Dict[str, Any]] = []
        self.next_turn_messages: List[Dict[str, Any]] = []
        self.skills: List[res.Skill] = []
        self.templates: List[res.PromptTemplate] = []
        self.shadowed_skills: List[res.Skill] = []
        self.shadowed_templates: List[res.PromptTemplate] = []
        self.context_files: List[Dict[str, str]] = []
        self.forced_system_prompt: Optional[str] = None
        self.last_system_prompt = ""
        self._idle = threading.Event()
        self._idle.set()
        self.extra_prompt_guidelines: List[str] = []
        self._ready = threading.Event()   # set once extensions / plugin hosts are loaded
        self._ready.set()
        self.loading = False
        self._early_model: Optional[Dict[str, Any]] = None
        self.startup_seconds = 0.0

    # ================================================================================== startup
    def _resolve_trust(self) -> bool:
        if self.opts.approve is not None:
            return self.opts.approve
        if not res.project_has_resources(self.cwd):
            return True  # nothing trust-gated to load
        decision = self.trust_store.decision(self.cwd)
        if decision is not None:
            return decision
        default = res._read_json(self.agent_dir / "settings.json").get("defaultProjectTrust", "ask")
        if default == "always":
            return True
        if default == "never":
            return False
        if self.ui is not None and hasattr(self.ui, "confirm_trust"):
            ok = self.ui.confirm_trust(self.cwd)
            if ok is not None:
                return ok
        return False

    def start(self, defer_hosts: bool = False) -> None:
        """Load resources, extensions, model and session. Emits session_start.

        `defer_hosts=True` (the terminal UI) returns as soon as the session, model and built-in tools are usable -
        well under a second - and leaves the slow part (extension host, plugin registry, MCP, `session_start`
        handlers) to `finish_start()`, which the caller runs on a background thread. `prompt()` waits for it."""
        self._ready.clear()
        self.load_resources()
        if defer_hosts:
            self.caps.load()
            self._open_initial_session()
            self._select_initial_model()
            self._early_model = self.model
            self._init_tools()
            self.last_system_prompt = self.system_prompt()
            self.loading = True
            return
        try:
            if not self.opts.no_extensions:
                self._start_extensions()
            self._load_profile_capabilities()
            self._open_initial_session()
            self._select_initial_model()
            self._init_tools()
            self._start_mcp()
            self.last_system_prompt = self.system_prompt()
            self.emit("project_trust", {"cwd": self.cwd, "trusted": self.trusted}, to_ui=False)
            self.emit("session_start", {"reason": "startup"})
            self._apply_discovered_resources(self.emit("resources_discover", {"reason": "startup"}))
        finally:
            self._ready.set()

    def finish_start(self) -> None:
        """Second half of a deferred start. Safe to call from a worker thread."""
        t0 = time.time()
        try:
            if not self.opts.no_extensions:
                self._start_extensions()
            self._load_profile_capabilities()
            if self.model is self._early_model:  # extension providers may own the saved / default model
                self._select_initial_model()
            self._init_tools()
            self._start_mcp()
            self.last_system_prompt = self.system_prompt()
            self.emit("project_trust", {"cwd": self.cwd, "trusted": self.trusted}, to_ui=False)
            self.emit("session_start", {"reason": "startup"})
            self._apply_discovered_resources(self.emit("resources_discover", {"reason": "startup"}))
        except Exception as e:  # the window is already up: report, never crash it
            self.diagnostics.append(f"startup: {type(e).__name__}: {e}")
        finally:
            self.loading = False
            self.startup_seconds = time.time() - t0
            self._ready.set()
            self._notify({"type": "startup_complete", "seconds": self.startup_seconds})

    def wait_ready(self, timeout: Optional[float] = None) -> bool:
        return self._ready.wait(timeout)

    def _resolve_profile(self, name: Optional[str]) -> None:
        """Profile file (through `extends`) + the user's capability overlay; `--capabilities` replaces both."""
        from .caps import effective_profile, load_user
        from .profiles import load_profile
        load_user(self.agent_dir)  # your own capability modules must be known before the profile names them
        self.base_profile = load_profile(name)
        explicit = self.opts.capabilities
        self.profile = effective_profile(self.base_profile, self.agent_dir, use_overlay=explicit is None)
        if explicit is not None:
            self.profile["capabilities"] = list(explicit)

    def _load_profile_capabilities(self) -> None:
        self.caps.load()
        reg = self.profile.get("omni_registry") or {}
        self.omni_tools = {}
        if reg.get("enabled") and not self.opts.no_tools:
            from .omni_bridge import load_registry_tools
            self.omni_tools = load_registry_tools(self.cwd, list(reg.get("sources") or []), self.diagnostics)
        self.gate = None
        if self.profile.get("permission_gate"):
            from .omni_bridge import PermissionGateMiddleware
            self.gate = PermissionGateMiddleware(self.cwd, self._ask_permission if getattr(self.ui, "has_ui", False) else None)

    def _ask_permission(self, title: str, reason: str) -> Optional[str]:
        options = ["Allow once", "Always allow (this session)", "Deny"]
        try:
            pick = self.ui.ext_select(title=f"{title}  -  {reason}", options=options)
        except Exception:
            return None
        return {"Allow once": "once", "Always allow (this session)": "always"}.get(pick or "", None)

    def load_resources(self) -> None:
        diag: List[str] = []
        from . import packages as pk
        temp = [e for e in self.opts.extensions if pk.is_package_spec(e)]
        try:
            self.package_resources = pk.collect(self.agent_dir, self.cwd, self.trusted, diag, temporary=temp)
        except Exception as e:  # never let a broken package stop the session
            diag.append(f"packages: {e}")
            self.package_resources = {k: [] for k in pk.RESOURCE_TYPES}
        pkg_skills = [str(p) for p in self.package_resources["skills"]]
        pkg_prompts = [str(p) for p in self.package_resources["prompts"]]
        try:
            from .tui.theme import load_custom_themes
            dirs = [self.agent_dir / "themes"] + ([Path(self.cwd) / ".pi" / "themes"] if self.trusted else [])
            load_custom_themes(dirs + list(self.package_resources["themes"]))
        except Exception as e:
            diag.append(f"themes: {e}")
        self.shadowed_skills: List[res.Skill] = []
        self.shadowed_templates: List[res.PromptTemplate] = []
        cap_roots = [str(p) for p in self.caps.skill_roots()]  # other harnesses' skill folders (skills-universal)
        # the Claude apps' synced skills use tools only those apps have: listed only when asked for
        res.CLAUDE_APP_SKILLS = bool(self.settings.get("claudeAppSkills"))
        from .skill_library import enabled as library_skills
        try:
            library_roots = [str(d) for _n, _d, d in library_skills(self.settings.get("skillLibrary"), self.profile)]
        except Exception as e:
            library_roots = []
            diag.append(f"skill library: {e}")
        cap_roots += library_roots
        if self.profile.get("bundled_skills"):
            from .profiles import PROJECT_ROOT
            bundled = PROJECT_ROOT / "skills"
            if bundled.is_dir() and str(bundled) not in cap_roots:
                cap_roots.append(str(bundled))
        self.skills = [] if self.opts.no_skills else res.discover_skills(self.cwd, self.agent_dir, self.trusted,
                                                                         list(self.settings.get("skills") or []) + pkg_skills + self.opts.skills + cap_roots, diag,
                                                                         self.shadowed_skills)
        self.skills = self.caps.filter_skills(self.skills, diag)
        if self.opts.no_skills and self.opts.skills:
            self.skills = res.discover_skills(self.cwd, Path("/nonexistent"), False, self.opts.skills, diag)
        if self.opts.no_skills and library_roots and not self._no_skills_flag:
            # a profile without skills still gets the library skills you switched on by name (--no-skills does not)
            have = {sk.name for sk in self.skills}
            self.skills += [sk for sk in res.discover_skills(self.cwd, Path("/nonexistent"), False, library_roots, diag)
                            if sk.name not in have]
        self.templates = [] if self.opts.no_prompt_templates else res.discover_templates(
            self.cwd, self.agent_dir, self.trusted, list(self.settings.get("prompts") or []) + pkg_prompts + self.opts.prompt_templates,
            self.shadowed_templates)
        if not self.opts.no_prompt_templates:  # slash commands from capabilities never override the user's own
            own = {t.name for t in self.templates}
            roots = [str(p) for p in self.caps.collect("template_roots")]
            if roots:
                self.templates += [t for t in res.discover_templates(self.cwd, Path("/nonexistent"), False, roots)
                                   if t.name not in own]
        self.context_files = [] if self.opts.no_context_files else res.load_context_files(
            self.cwd, self.agent_dir, include_identity=bool(self.profile.get("include_identity")))
        self.diagnostics.extend(diag)

    def _apply_discovered_resources(self, r: Any) -> None:
        if not isinstance(r, dict):
            return
        changed = False
        diag: List[str] = []
        skill_paths = [str(p) for p in (r.get("skillPaths") or []) if p]
        if skill_paths and not self.opts.no_skills:
            found = res.discover_skills(self.cwd, self.agent_dir, self.trusted, skill_paths, diag, self.shadowed_skills)
            found = self.caps.filter_skills(found, diag)
            existing = {k.name for k in self.skills}
            added = [k for k in found if k.name not in existing]
            if added:
                self.skills.extend(added)
                changed = True
        prompt_paths = [str(p) for p in (r.get("promptPaths") or []) if p]
        if prompt_paths and not self.opts.no_prompt_templates:
            found_t = res.discover_templates(self.cwd, self.agent_dir, self.trusted, prompt_paths, self.shadowed_templates)
            existing_t = {t.name for t in self.templates}
            added_t = [t for t in found_t if t.name not in existing_t]
            if added_t:
                self.templates.extend(added_t)
                changed = True
        theme_paths = [Path(str(p)) for p in (r.get("themePaths") or []) if p]
        if theme_paths:
            try:
                from .tui.theme import load_custom_themes
                load_custom_themes(theme_paths)
            except Exception as e:
                diag.append(f"themes: {e}")
        self.diagnostics.extend(diag)
        if changed:
            self.last_system_prompt = self.system_prompt()

    def _start_extensions(self) -> None:
        plugin_dir = Path(self.opts.omni_plugin_dir) if self.opts.omni_plugin_dir else None
        from .packages import is_package_spec
        extra = [e for e in self.opts.extensions if not is_package_spec(e)]
        extra += [str(p) for p in getattr(self, "package_resources", {}).get("extensions", [])]
        extra += [str(p) for p in self.caps.collect("extension_paths")]  # e.g. OpenClaw plugin entries
        paths = res.discover_extensions(self.cwd, self.agent_dir, self.trusted, self.settings, extra, plugin_dir)
        only = self._only_extensions()
        if only:                                   # the profile names the few extensions it wants
            paths = res.one_copy_per_package([p for p in paths if res.extension_name_matches(p, only)])
            missing = [n for n in only if not any(res.extension_name_matches(p, [n]) for p in paths)]
            if missing:
                self.diagnostics.append(f"only_extensions: not found: {', '.join(missing)} (names are extension folder "
                                        "or package names, e.g. pi-antigravity)")
        if not paths:
            return
        try:
            from .extensions.bridge import ExtensionHost
            host = ExtensionHost(self)
            host.load([str(p) for p in paths])
            self.ext = host
        except Exception as e:  # Node missing etc. - Pi profile still works without extensions
            self.diagnostics.append(f"extensions disabled: {e}")

    def _open_initial_session(self) -> None:
        o = self.opts
        if o.session:
            path = o.session
            if not os.path.exists(path):
                match = [s for s in SessionManager.list_all_sessions(self.agent_dir) if (s["id"] or "").startswith(path)]
                if not match:
                    raise SystemExit(f"Session not found: {o.session}")
                path = match[0]["path"]
            self.sessions.open(path)
        elif o.continue_recent:
            recent = SessionManager.list_sessions(self.sessions.session_dir)
            if recent:
                self.sessions.open(recent[0]["path"])
            else:
                self.sessions.new_session()
        else:
            self.sessions.new_session()
        if o.session_name:
            self.sessions.append_session_info(o.session_name)

    def _select_initial_model(self) -> None:
        ctx = self.sessions.build_context()
        m = None
        if self.opts.model:
            if self.opts.model.startswith("@"):
                from .model_roles import resolve_role
                m = resolve_role(self, self.opts.model)
            if not m:
                m = self.registry.resolve(self.opts.model, self.opts.provider)
            if not m:
                from .model_roles import resolve_role
                m = resolve_role(self, self.opts.model)
            if not m:
                self.diagnostics.append(f"Unknown model '{self.opts.model}'")
        if not m and ctx.get("model") and ctx["model"].get("provider"):
            m = self.registry.find(ctx["model"]["provider"], ctx["model"]["modelId"]) or self.registry.resolve(
                f"{ctx['model']['provider']}/{ctx['model']['modelId']}")
        if not m and self.settings.get("defaultModel"):
            m = self.registry.resolve(self.settings.get("defaultModel"), self.settings.get("defaultProvider"))
        if not m:
            m = self._first_authenticated_model()
        self.model = m
        level = (m or {}).get("_thinking") or self.opts.thinking or ctx.get("thinkingLevel") or self.settings.get("defaultThinkingLevel", "off")
        self.thinking_level = clamp_thinking(m, level)
        patterns = self.settings.get("enabledModels") or []
        self.scoped_models = [x for x in (self.registry.resolve(p) for p in patterns) if x] if patterns else []

    def _first_authenticated_model(self) -> Optional[Dict[str, Any]]:
        try:
            from ..paths import PROJECT_ROOT  # omni default model, if configured
            cfg = json.loads((PROJECT_ROOT / "harness.config.json").read_text(encoding="utf-8"))
            if cfg.get("default_model"):
                m = self.registry.resolve(cfg["default_model"])
                if m and self.auth.has_auth(m["provider"]):
                    return m
        except Exception:
            pass
        for prov in ("anthropic", "openai", "google", "google-antigravity", "openrouter", "deepseek", "groq", "xai", "mistral"):
            if self.auth.has_auth(prov):
                cands = [m for m in self.registry.all() if m["provider"] == prov]
                if cands:
                    return cands[0]
        return None

    def _start_mcp(self) -> None:
        if self.opts.no_mcp or self.opts.no_tools or self.profile.get("mcp") is False:
            return
        from .mcp import McpManager
        self.mcp = McpManager(self.agent_dir, self.cwd, self.trusted, on_change=self._on_mcp_change,
                              extra_files=self.caps.collect("mcp_files"))
        for name, cfg in getattr(self.ext, "mcp_servers", {}).items():
            self.mcp.registered[name] = {**cfg, "_source": "extension", "_scope": "extension"}
        self.mcp.load()
        self.diagnostics.extend(self.mcp.errors)
        if not self.mcp.servers:
            return
        self.mcp.start()
        self.mcp.wait_direct(10.0)

    def _on_mcp_change(self) -> None:
        """Activate codemode / tool_search / direct tools as servers connect (Pi docs/mcp.md "Control tool exposure")."""
        if self.mcp is None:
            return
        auto_cm = self.mcp.options.get("autoEnableCodemode", True) is not False
        names = list(self.active_tool_names)
        for name, (td, exp, _ns) in self.mcp.tool_defs().items():
            if exp == "direct" and name not in names and name not in self._mcp_auto:
                names.append(name)
                self._mcp_auto.add(name)
            elif exp == "codemode" and auto_cm and "codemode" not in names and "codemode" not in self._mcp_auto:
                names.append("codemode")
                self._mcp_auto.add("codemode")
            elif exp == "deferred" and "tool_search" not in names and "tool_search" not in self._mcp_auto:
                names.append("tool_search")
                self._mcp_auto.add("tool_search")
        self.active_tool_names = names
        self._notify({"type": "mcp_status"})
        self.emit("mcp_servers_change", {"servers": sorted(self.mcp.servers)}, to_ui=False)

    def _init_tools(self) -> None:
        o = self.opts
        if o.no_tools:
            names: List[str] = []
        elif o.no_builtin_tools:
            names = []
        else:
            profile_tools = self.profile.get("tools") if self.profile.get("name") != "core" else None
            names = resolve_tool_list(o.tools or profile_tools or self.settings.get("defaultTools"), DEFAULT_TOOLS)
            names = [n for n in names if n not in o.exclude_tools]
        if not o.no_tools and "powershell" in names and "powershell" not in self.builtin_tools:
            from .tools.powershell import powershell_tool
            self.builtin_tools["powershell"] = powershell_tool(self.cwd, lambda: self.settings, self._bash_env)
        if not o.no_tools:
            for name in self.caps.tools:
                if name not in names and name not in o.exclude_tools:
                    names.append(name)
            for name in self.omni_tools:
                if name not in names and name not in o.exclude_tools:
                    names.append(name)
            for name, t in self.ext.tools.items():  # extension tools are active by default unless defaultActive false
                if t.__dict__.get("default_active", True) and name not in names and name not in o.exclude_tools:
                    names.append(name)
        for e in reversed(self.sessions.get_branch()):  # tools loaded by tool_search stay declared on this branch
            if e.get("type") == "custom" and e.get("customType") == "active-tools":
                for n in (e.get("data") or {}).get("tools") or []:
                    if n not in names:
                        names.append(n)
                break
        self.active_tool_names = names

    # ================================================================================== events
    def subscribe(self, fn: Callable[[Dict[str, Any]], None]) -> Callable[[], None]:
        self.listeners.append(fn)
        return lambda: self.listeners.remove(fn) if fn in self.listeners else None

    def _notify(self, ev: Dict[str, Any]) -> None:
        for fn in list(self.listeners):
            try:
                fn(ev)
            except Exception:
                traceback.print_exc()

    def emit(self, name: str, payload: Optional[Dict[str, Any]] = None, to_ui: bool = True) -> Any:
        ev = {"type": name, **(payload or {})}
        if to_ui:
            self._notify(ev)
        try:
            return self.ext.emit(name, ev)
        except Exception as e:
            self._notify({"type": "extension_error", "event": name, "error": str(e)})
            return None

    # ================================================================================== tools
    def all_tools(self) -> Dict[str, ToolDef]:
        tools = dict(self.builtin_tools)
        tools.update(self.caps.tools)
        tools.update(self.omni_tools)
        if self.mcp is not None:
            tools.update({n: v[0] for n, v in self.mcp.tool_defs().items()})
        tools.update(self.ext.tools)  # extensions may override built-ins (Pi: "Overriding Built-in Tools")
        return tools

    def exposure_of(self, tool: ToolDef) -> str:
        return tool.__dict__.get("exposure") or "direct"

    def indirect_tools(self) -> Dict[str, Any]:
        """Tools reachable only through codemode / tool_search: name -> (ToolDef, exposure, namespace)."""
        out: Dict[str, Any] = {}
        if self.mcp is not None:
            out.update(self.mcp.tool_defs())
        for n, t in self.ext.tools.items():
            exp = self.exposure_of(t)
            if exp in ("codemode", "deferred"):
                out[n] = (t, exp, t.__dict__.get("namespace"))
        return out

    def codemode_callable(self) -> Dict[str, Any]:
        """What scripts may call: active direct tools plus every codemode/deferred tool (never codemode/tool_search)."""
        out: Dict[str, Any] = {}
        for t in self.active_tools():
            if t.name in ("codemode", "tool_search") or self.exposure_of(t) == "model-only":
                continue
            out[t.name] = (t, "direct", t.__dict__.get("namespace"))
        for n, v in self.indirect_tools().items():
            if n in out and n in self.active_tool_names and v[1] == "deferred":
                continue  # loaded by tool_search: callable either way
            out.setdefault(n, v)
        return out

    def codemode_store(self) -> Dict[str, Any]:
        store: Dict[str, Any] = {}
        for e in self.sessions.get_branch():
            if e.get("type") == "custom" and e.get("customType") == "codemode-store":
                d = e.get("data") or {}
                store.update(d.get("set") or {})
                for k in d.get("delete") or []:
                    store.pop(k, None)
        return store

    def active_tools(self) -> List[ToolDef]:
        allt = self.all_tools()
        return [allt[n] for n in self.active_tool_names if n in allt]

    def set_active_tools(self, names: List[str], record: bool = False) -> None:
        allt = self.all_tools()
        self.active_tool_names = [n for n in dict.fromkeys(names) if n in allt]
        if record:
            self.sessions.append_custom("active-tools", {"tools": list(self.active_tool_names)})

    def _bash_env(self) -> Dict[str, str]:
        m = self.model or {}
        return {"PI_SESSION_ID": self.sessions.session_id, "PI_SESSION_FILE": str(self.sessions.file or ""),
                "PI_PROVIDER": m.get("provider", ""), "PI_MODEL": m.get("id", ""), "PI_THINKING_LEVEL": self.thinking_level,
                "PI_CWD": self.cwd, "PI_CODING_AGENT": "true"}

    # ================================================================================== prompt
    def prompt_options(self) -> PromptOptions:
        custom = self.opts.system_prompt
        if custom and os.path.isfile(custom):
            custom = Path(custom).read_text(encoding="utf-8")
        if not custom:
            custom = res.load_system_md(self.cwd, self.agent_dir, self.trusted, "SYSTEM.md")
        append = self.opts.append_system_prompt
        if append and os.path.isfile(append):
            append = Path(append).read_text(encoding="utf-8")
        if not append:
            append = res.load_system_md(self.cwd, self.agent_dir, self.trusted, "APPEND_SYSTEM.md") or ""
        if self.profile.get("prompt_append"):
            append = (append + "\n\n" if append else "") + self.profile["prompt_append"]
        if self.mcp is not None:
            sec = self.mcp.prompt_section()
            if sec:
                append = (append + "\n\n" if append else "") + sec
        sec = self.caps.prompt_section()
        if sec:
            append = (append + "\n\n" if append else "") + sec
        skills = self.skills
        if self.profile.get("skills_budget_chars"):  # keep a large shared skill library inside a context budget
            from .caps.skills import fit_skills
            skills = fit_skills(skills, int(self.profile["skills_budget_chars"]))
        tools = self.active_tools()
        return PromptOptions(
            cwd=self.cwd, custom_prompt=custom, selected_tools=[t.name for t in tools],
            tool_snippets={t.name: t.prompt_snippet for t in tools if t.prompt_snippet},
            tool_guidelines={t.name: list(t.prompt_guidelines) for t in tools if t.prompt_guidelines},
            prompt_guidelines=list(self.extra_prompt_guidelines), append_system_prompt=append,
            context_files=self.context_files, skills=skills)

    def system_prompt(self) -> str:
        if self.forced_system_prompt is not None:
            return self.forced_system_prompt
        return render(build_sections(self.prompt_options()))

    # ================================================================================== input
    def expand_input(self, text: str) -> str:
        if text.startswith("/skill:"):
            return res.expand_skill_command(text, self.skills)
        if text.startswith("/"):
            name, _, args = text[1:].partition(" ")
            t = next((t for t in self.templates if t.name == name), None)
            if t:
                expanded = res.expand_template(t, args)
                if self.caps.is_enabled("claude-compat"):
                    from .caps.claude_compat import expand_claude_command
                    expanded = expand_claude_command(expanded, self, getattr(t, "frontmatter", None))
                return expanded
        return text

    def prompt(self, text: str, images: Optional[List[Dict[str, Any]]] = None, source: str = "interactive") -> None:
        """Blocking: run one prompt to completion. Call from a worker thread in interactive mode."""
        self._ready.wait()  # a message typed while extensions are still loading runs as soon as they are in
        if text.startswith("/"):
            # `/name` or `/<source-prefix>:name`; a duplicate name uses the remembered source, else Pi's order
            from .command_sources import CommandSources
            cs = CommandSources(self, include_builtins=False)
            hit = cs.resolve(text, kinds={"extension", "prompt", "skill"})
            if hit.entry is not None:
                if hit.entry.kind == "extension":
                    self.ext.run_command(hit.entry.name, hit.args, (hit.entry.ref or {}).get("id"))
                    return
                if hit.entry.kind == "skill":
                    from .caps.skills import dispatch_command_skill, parse_command_dispatch
                    if parse_command_dispatch(hit.entry.ref) is not None:
                        res_d = dispatch_command_skill(hit.entry.ref, hit.args, self)
                        self._notify({"type": "notice", "level": "error" if res_d.get("isError") else "info",
                                      "message": res_d.get("text", "")})
                        return
                text = cs.prompt_text(hit.entry, hit.args, unique=len(hit.candidates) == 1 and not hit.explicit)
        r = self.emit("input", {"text": text, "images": images or [], "source": source}, to_ui=False)
        if isinstance(r, dict):
            if r.get("action") == "handled":
                return
            if r.get("action") == "transform":
                text = r.get("text", text)
                images = r.get("images", images)
        text = self.expand_input(text)
        extra, blocked = self.caps.on_prompt(text)  # prompt hooks: Hermes pre_llm_call, shell UserPromptSubmit
        if blocked:
            self._notify({"type": "notice", "level": "warning", "message": f"Message blocked by a hook: {blocked}"})
            return
        if extra:
            text = f"{text}\n\n{extra}"
        content: Any = text if not images else [{"type": "text", "text": text}] + list(images)
        user_msg = {"role": "user", "content": content, "timestamp": now_ms()}
        self.emit("ui_prompt_start", {"source": source, "text": text}, to_ui=False)
        try:
            self.run([user_msg])
        finally:
            self.emit("ui_prompt_end", {"source": source}, to_ui=False)

    def steer(self, text: str) -> bool:
        """Steer the running work. With a claude-cli model the message goes straight into the running Claude Code
        turn, which reads it after its current step and carries on; True then. Otherwise (False) it waits in the
        steering queue for the end of the current step - with other models, the next tool result."""
        api = (self.model or {}).get("api")
        if self.is_streaming and api in ("claude-cli", "acp"):
            content = self.expand_input(text)
            if api == "claude-cli":
                from .ai.claude_cli import steer_live
                taken = steer_live(str(self.sessions.session_id), content)
            else:                                       # OpenCode (ACP): into the running turn as well
                from .ai.acp_client import steer_live as acp_steer
                taken = acp_steer(str(self.model.get("provider")), str(self.sessions.session_id), content)
            if taken:
                # in the transcript and the session now; the next request sends only what comes after the answer
                self._append_message({"role": "user", "content": content, "timestamp": now_ms(), "steered": True})
                return True
        self._enqueue(self.steer_queue, text)
        return False

    def follow_up(self, text: str) -> None:
        self._enqueue(self.follow_queue, text)

    def _enqueue(self, queue: List[Dict[str, Any]], text: str) -> None:
        with self._lock:
            queue.append({"role": "user", "content": self.expand_input(text), "timestamp": now_ms()})
        self._notify_queue()

    def _notify_queue(self) -> None:
        self._notify({"type": "queue_update", "steering": len(self.steer_queue), "followUp": len(self.follow_queue)})

    def _take_steering(self) -> List[Dict[str, Any]]:
        items = self._take(self.steer_queue, self.settings.get("steeringMode", "one-at-a-time"))
        if items:
            self._notify_queue()        # the window's "queued" count goes down as the message is sent
        return items

    def _take_queued(self) -> List[Dict[str, Any]]:
        """The next queued message(s): steering first, then follow-ups."""
        items = (self._take(self.steer_queue, self.settings.get("steeringMode", "one-at-a-time"))
                 or self._take(self.follow_queue, self.settings.get("followUpMode", "one-at-a-time")))
        if items:
            self._notify_queue()
        return items

    def send_queued(self) -> None:
        """Start a run with what is still queued, once nothing is running (the window calls this when a run has
        settled, for a message it queued after the run's last check)."""
        with self._lock:
            if self.is_streaming:
                return
            items = self._take_queued()
        if items:
            threading.Thread(target=self.run, args=(items,), daemon=True, name="pi-agent").start()

    def dequeue_all(self) -> List[str]:
        with self._lock:
            items = [text_of(m["content"]) for m in self.steer_queue + self.follow_queue]
            self.steer_queue, self.follow_queue = [], []
        self._notify({"type": "queue_update", "steering": 0, "followUp": 0})
        return items

    def send_custom_message(self, message: Dict[str, Any], options: Dict[str, Any]) -> None:
        """pi.sendMessage: custom message that participates in context; optionally triggers a turn."""
        m = {"role": "custom", "customType": message.get("customType", "extension"), "content": message.get("content", ""),
             "display": message.get("display", True), "details": message.get("details"), "timestamp": now_ms()}
        deliver = options.get("deliverAs") or "steer"
        if self.is_streaming:
            with self._lock:
                (self.follow_queue if deliver == "followUp" else self.next_turn_messages if deliver == "nextTurn" else self.steer_queue).append(m)
            return
        if options.get("triggerTurn"):
            threading.Thread(target=self.run, args=([m],), daemon=True).start()
        else:
            self._append_message(m)

    def send_user_message(self, content: Any, options: Dict[str, Any]) -> None:
        text = content if isinstance(content, str) else text_of(content)
        if self.is_streaming:
            (self.follow_up if options.get("deliverAs") == "followUp" else self.steer)(text)
            return
        threading.Thread(target=self.prompt, args=(text, None, "extension"), daemon=True).start()

    def abort(self) -> None:
        if self.signal is not None:
            self.signal.abort()

    def wait_for_idle(self, timeout: Optional[float] = None) -> bool:
        return self._idle.wait(timeout)

    def _take(self, queue: List[Dict[str, Any]], mode: str) -> List[Dict[str, Any]]:
        with self._lock:
            if not queue:
                return []
            if mode == "all":
                items = list(queue)
                queue.clear()
                return items
            return [queue.pop(0)]

    # ================================================================================== the loop
    def run(self, new_messages: List[Dict[str, Any]]) -> None:
        with self._lock:
            if self.is_streaming:
                for m in new_messages:
                    self.steer_queue.append(m)
                return
            self.is_streaming = True
            self._idle.clear()
            self.signal = AbortSignal()
        outcome = "completed"
        try:
            r = self.emit("before_agent_start", {"prompt": text_of(new_messages[0]["content"]) if new_messages else "",
                                                 "systemPrompt": self.system_prompt(),
                                                 "systemPromptOptions": self.prompt_options().to_json()}, to_ui=False)
            extra: List[Dict[str, Any]] = []
            if isinstance(r, dict):
                if r.get("systemPrompt"):
                    self.forced_system_prompt = r["systemPrompt"]
                for cm in r.get("messages") or ([r["message"]] if r.get("message") else []):
                    if cm.get("customType") == "auto-compact-gate" and (self.model or {}).get("api") == "claude-cli":
                        continue        # Claude Code compacts its own context and cannot call Omni's cycle_memory
                    extra.append({"role": "custom", "customType": cm.get("customType", "extension"), "content": cm.get("content", ""),
                                  "display": cm.get("display", True), "details": cm.get("details"), "timestamp": now_ms()})
            for m in new_messages + extra + self.next_turn_messages:
                self._append_message(m)
            self.next_turn_messages = []
            self._request_reason = "user" if any(m.get("role") == "user" for m in new_messages) else "continuation"
            while True:
                self.emit("agent_start", {})
                outcome = self._run_turns()
                self.emit("agent_end", {"messages": [], "outcome": outcome})
                if outcome != "completed":
                    break
                if self._should_compact():
                    self.compact(reason="threshold")
                follow = self._take_queued()     # steering that arrived after the last turn, then follow-ups
                if not follow:
                    break
                for m in follow:
                    self._append_message(m)
        except Exception as e:  # never leave the UI stuck in "working"
            self._notify({"type": "error", "message": f"{type(e).__name__}: {e}"})
            outcome = "error"
        finally:
            self.forced_system_prompt = None
            with self._lock:
                self.is_streaming = False
                self.signal = None
            self._idle.set()
            self.emit("agent_settled", {"outcome": outcome})
            if outcome == "completed":    # queued while this run was finishing: send it now, not with your next message
                self.send_queued()

    def _append_message(self, m: Dict[str, Any]) -> Dict[str, Any]:
        self.emit("message_start", {"message": m})
        r = self.emit("message_end", {"message": m})
        if isinstance(r, dict) and isinstance(r.get("message"), dict):
            m = r["message"]
        return self.sessions.append_message(m)

    def _run_turns(self) -> str:
        assert self.signal is not None
        turn = 0
        while True:
            if self.signal.aborted:
                return "aborted"
            turn += 1
            self.emit("turn_start", {"turnIndex": turn, "timestamp": now_ms()})
            msg = self._request_assistant()
            if msg is None:
                return "aborted" if self.signal.aborted else "error"
            calls = [b for b in msg["content"] if b.get("type") == "toolCall"]
            results: List[Dict[str, Any]] = []
            if msg["stopReason"] in ("error", "aborted"):
                self.emit("turn_end", {"turnIndex": turn, "message": msg, "toolResults": []})
                return "aborted" if msg["stopReason"] == "aborted" else "error"
            done_ids: set = set()
            for batch in self._parallel_batches(calls):
                if self.signal.aborted:
                    for call in batch:
                        tr = self._tool_result_msg(call, "Operation aborted", True)
                        self._append_message(tr)
                        results.append(tr)
                        done_ids.add(call["id"])
                    continue
                if len(batch) == 1:
                    msgs = [self._run_tool(batch[0])]
                else:
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(max_workers=min(8, len(batch)), thread_name_prefix="pi-tool") as pool:
                        msgs = list(pool.map(self._run_tool, batch))
                for tr in msgs:  # results keep the order of the calls
                    self._append_message(tr)
                    results.append(tr)
                done_ids.update(c["id"] for c in batch)
                steer = self._take_steering()
                if steer:
                    for rest in calls:
                        if rest["id"] not in done_ids:
                            skipped = self._tool_result_msg(rest, "Skipped due to queued user message.", True)
                            self._append_message(skipped)
                    for m in steer:
                        self._append_message(m)
                    self._request_reason = "user"
                    break
            r = self.emit("turn_end", {"turnIndex": turn, "message": msg, "toolResults": results})
            if isinstance(r, dict):
                for d in r.get("entries") or []:
                    self._apply_boundary_entry(d)
            if self.signal.aborted:
                return "aborted"
            if calls:
                if self._should_compact():
                    self.compact(reason="threshold")
                continue
            steer = self._take_steering()
            if steer:
                for m in steer:
                    self._append_message(m)
                self._request_reason = "user"
                continue
            if isinstance(r, dict) and r.get("continue"):
                continue
            r_settle = self.emit("agent_before_settle", {"turnIndex": turn, "message": msg, "toolResults": results}, to_ui=False)
            if isinstance(r_settle, dict) and r_settle.get("continue"):
                continue
            return "completed"

    def _apply_boundary_entry(self, d: Dict[str, Any]) -> None:
        t = d.get("type")
        if t == "custom":
            self.sessions.append_custom(d.get("customType", "extension"), d.get("data"))
        elif t == "custom_message":
            self.sessions.append_custom_message(d.get("customType", "extension"), d.get("content", ""), d.get("display", True), d.get("details"))

    def llm_context(self) -> Dict[str, Any]:
        ctx = self.sessions.build_context()
        messages = ctx["messages"]
        r = self.emit("context", {"messages": messages}, to_ui=False)
        if isinstance(r, dict) and isinstance(r.get("messages"), list):
            messages = r["messages"]
        llm = convert_to_llm(messages)
        if self.settings.get("images.blockImages", False):
            llm = block_images(llm)
        llm = self.caps.context(llm)
        sys_prompt = self.system_prompt()
        r_sys = self.emit("context_with_system", {"systemPrompt": sys_prompt, "messages": llm}, to_ui=False)
        if isinstance(r_sys, dict):
            if isinstance(r_sys.get("systemPrompt"), str):
                sys_prompt = r_sys["systemPrompt"]
            if isinstance(r_sys.get("messages"), list):
                llm = r_sys["messages"]
        return {"systemPrompt": sys_prompt, "messages": llm, "tools": self.tool_declarations()}

    def tool_declarations(self) -> List[Dict[str, Any]]:
        """Declarations sent to the model. With codemode active its description lists the callable tools, and
        `codemode.mode` decides whether declared tools also say how scripts call them (on) or are hidden (only)."""
        tools = self.active_tools()
        names = {t.name for t in tools}
        if "codemode" not in names or self.all_tools().get("codemode") is not self.codemode.tool:
            return [t.declaration() for t in tools]
        from .codemode import describe_script_call
        self.codemode.refresh_description()
        mode = self.codemode.mode()
        callable_ = self.codemode.callable()
        out = []
        for t in tools:
            d = t.declaration()
            if t.name in callable_ and t.name != "codemode":
                if mode == "only" and callable_[t.name][1] == "direct" and t.name not in self._loaded_by_search():
                    continue
                if mode == "on":
                    d = dict(d, description=describe_script_call(t))
            out.append(d)
        return out

    def _loaded_by_search(self) -> set:
        ind = self.indirect_tools()
        return {n for n in self.active_tool_names if n in ind}

    def _claude_approve(self, tool: str, tool_input: Dict[str, Any]) -> Dict[str, Any]:
        """Claude Code (claude-cli models) asks to use a tool: ask the user in Omni's window."""
        from .ai.claude_cli import describe_request
        allowed = self.__dict__.setdefault("_claude_allowed_tools", set())
        what = describe_request(tool, tool_input)
        if tool in allowed:
            return {"behavior": "allow"}
        choices = ["Allow once", f"Allow {tool} for the rest of this session", "Deny"]
        pick = self.ui.ext_select(title=f"Claude Code wants to use {what}", options=choices)

        def shown(text: str, level: str = "info") -> None:
            self._notify({"type": "notice", "level": level, "message": f"Claude Code permission - {text}: {what[:160]}"})
        if pick == choices[0]:
            shown("allowed once")
            return {"behavior": "allow"}
        if pick == choices[1]:
            allowed.add(tool)
            shown(f"{tool} allowed for this session")
            return {"behavior": "allow"}
        if pick == choices[2]:
            shown("denied by you", "warning")
            return {"behavior": "deny", "message": "The user denied this in Omni."}
        shown("question closed without an answer, so it was not allowed", "warning")
        return {"behavior": "deny", "message": "The user closed the permission question in Omni without answering (perhaps "
                                               "by accident). Do not treat this as a denial: ask again, or explain what you "
                                               "need and wait for the user."}

    def _acp_approve(self, title: str, tool_input: Dict[str, Any], kind: str = "") -> Dict[str, Any]:
        """OpenCode (ACP) asks before running something: ask the user in Omni's window."""
        allowed = self.__dict__.setdefault("_acp_allowed_kinds", set())
        what = kind or title
        if what in allowed:
            return {"behavior": "allow"}
        detail = next((str(tool_input[k]) for k in ("command", "path", "filePath", "url", "pattern") if tool_input.get(k)), "")
        choices = ["Allow once", f"Allow {what} for the rest of this session", "Deny"]
        pick = self.ui.ext_select(title=f"OpenCode wants to run {title}" + (f": {detail[:200]}" if detail and detail not in title else ""),
                                  options=choices)
        if pick == choices[0]:
            return {"behavior": "allow"}
        if pick == choices[1]:
            allowed.add(what)
            return {"behavior": "allow", "always": True}
        return {"behavior": "deny"}

    def _say(self, text: str, level: str = "info") -> None:
        for name, call in (("ext_notify", lambda f: f(message=text, type=level)), ("notify", lambda f: f(text, level))):
            fn = getattr(self.ui, name, None)
            if callable(fn):
                try:
                    call(fn)
                    return
                except Exception:
                    continue

    def _compact_claude_cli(self, instructions: Optional[str]) -> Optional[Dict[str, Any]]:
        """/compact with a claude-cli model compacts the Claude Code session itself (Omni's copy only mirrors it)."""
        from .ai.claude_cli import compact_session
        before = int(self.context_usage().get("tokens") or 0)
        options = {"cwd": self.cwd, "claudeCli": self.claude_cli_settings(),
                   "sessionKey": self.sessions.session_id, "agentDir": str(self.agent_dir)}
        try:
            if not compact_session(self.model, options, instructions):
                self._say("Nothing to compact yet: Claude Code has no session for this conversation.", "info")
                return None
        except Exception as e:
            self._say(f"Compaction failed: {e}", "error")
            return None
        self.sessions.append_custom("claude-compact", {"tokensBefore": before, "instructions": instructions or ""})
        return {"tokensBefore": before}

    def claude_prompt_append(self) -> str:
        """What a claude-cli model gets after Claude Code's own system prompt: APPEND_SYSTEM.md / --append-system-prompt,
        the profile's prompt_append and its capabilities' notes, and the skills Claude Code would not find itself (all
        of Omni's in minimal mode, otherwise the ones outside .claude/skills, such as the skill library) - not Omni's
        base prompt or context files (Claude Code has its own)."""
        o = self.prompt_options()
        text = (o.append_system_prompt or "").strip()
        if text and self.claude_bridged_tools():
            text += "\n\nOmni's tools named here are available to you as mcp__omni__<name> (for example mcp__omni__todo)."
        if any(t.name == "todo" for t in self.claude_bridged_tools()):
            text = (text + "\n\n" if text else "") + (
                "For any task with more than two steps, first write your plan with mcp__omni__todo and keep it current: "
                "mark the step you start as in_progress and each finished step as completed. The user follows your "
                "work through that plan.")
        skills = self.skills_for_claude()
        if skills:
            text = (text + "\n\n" if text else "") + res.format_skills_for_prompt(skills, "read").strip().replace(
                "Use the read tool", "Use the Read tool")
        return text

    def skills_for_claude(self) -> List[res.Skill]:
        """Omni's skills that Claude Code does not load on its own."""
        if self.claude_cli_settings().get("minimal"):
            return list(self.skills)                    # minimal mode: Claude Code loads no skills of its own
        own = [Path.home() / ".claude" / "skills", Path(self.cwd) / ".claude" / "skills"]

        def native(sk: Any) -> bool:
            try:
                p = Path(str(sk.file_path)).resolve()
                return any(p.is_relative_to(r.resolve()) for r in own)
            except (OSError, ValueError):
                return False
        return [sk for sk in self.skills if not native(sk)]

    def claude_cli_settings(self) -> Dict[str, Any]:
        """claudeCli settings for this session: the profile's own "claudeCli" defaults (its subagents, which Omni tools
        to offer ...) under settings.json's, which win key by key; "agents" from both are combined."""
        user = self.settings.get("claudeCli") or {}
        prof = (self.profile or {}).get("claudeCli") or {}
        if not isinstance(prof, dict) or not prof:
            return dict(user) if isinstance(user, dict) else {}
        out = {**prof, **(user if isinstance(user, dict) else {})}
        if isinstance(prof.get("agents"), dict) and isinstance(user.get("agents"), dict):
            out["agents"] = {**prof["agents"], **user["agents"]}
        return out

    def claude_bridged_tools(self) -> List[ToolDef]:
        """The active profile's Omni tools that Claude Code (claude-cli models) gets as mcp__omni__<name>.
        claudeCli.omniTools: true (default) = all of them, false = none, or a list of names."""
        from .ai.claude_cli import NOT_BRIDGED
        cfg = self.claude_cli_settings().get("omniTools", True)
        if cfg is False:
            return []
        wanted = {str(n) for n in cfg} if isinstance(cfg, list) else None
        out = []
        for t in self.active_tools():
            if t.name in NOT_BRIDGED or self.exposure_of(t) in ("codemode", "deferred"):
                continue
            if wanted is not None and t.name not in wanted:
                continue
            out.append(t)
        # Claude Code in print mode has no planning tool of its own (no TodoWrite): give it Omni's todo, which Omni
        # shows as a live plan, unless the profile already has it or claudeCli.planTool is false
        if self.claude_cli_settings().get("planTool", True) is not False and not any(t.name == "todo" for t in out) \
                and (wanted is None or "todo" in wanted):
            plan = self.__dict__.get("_claude_plan_tool")
            if plan is None:
                from .caps import todo as _todo
                plan = self.__dict__["_claude_plan_tool"] = _todo._tools(self)["todo"]
            out.append(plan)
        return out

    def _builtin_antigravity(self, model: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """OMP has one Antigravity provider. A model of the pi-antigravity extension's `antigravity` provider runs on
        the built-in `google-antigravity` (OMP's sign-in and request) when you are signed in to it, unless the
        setting `antigravityExtension` is true. The selection is switched for good, with a notice, the first time."""
        if model.get("provider") != "antigravity" or self.settings.get("antigravityExtension", False):
            return None
        if not self.auth.has_auth("google-antigravity"):
            return None
        mid = str(model.get("id") or "")
        same = self.registry.find("google-antigravity", mid)
        if same is None:
            base = re.sub(r"-(?:tiered|low|medium|high|xhigh|minimal|thinking)$", "", mid)
            same = self.registry.find("google-antigravity", base) or next(
                (m for m in self.registry.all() if m["provider"] == "google-antigravity" and m["id"].startswith(base)), None)
        if same is None:
            return None
        if self.model and model_key(self.model) == model_key(model):
            self.set_model(same)
            self._notify({"type": "notice", "level": "info",
                          "message": f"Using {model_key(same)}: Omni's built-in Antigravity (Oh My Pi's sign-in and requests) "
                                     f"instead of the pi-antigravity extension's {model_key(model)}. Set "
                                     "\"antigravityExtension\": true in settings to keep the extension."})
        return same

    def _next_fallback(self, failed: Dict[str, Any], tried: List[str]) -> Optional[Dict[str, Any]]:
        """Model failover (OpenClaw / Hermes): `"fallbackModels": ["provider/id", ...]` in the profile or settings.
        Used when a request fails for good (after retries); the session's chosen model is not changed."""
        names = self.profile.get("fallbackModels") or self.settings.get("fallbackModels") or []
        if not isinstance(names, list):
            return None
        skip = set(tried) | {model_key(failed)}
        for name in names:
            m = self.registry.resolve(str(name))
            if m is not None and model_key(m) not in skip and self.auth.get_api_key(m["provider"]):
                return m
        if self.settings.get("groupFallback", True) is not False:   # then the other models of its /group_models groups
            from .model_groups import load_groups, members
            for g in load_groups(self):
                ms = members(self, g)
                if model_key(failed) not in {model_key(m) for m in ms}:
                    continue
                ms.sort(key=lambda m: m["provider"] == failed["provider"])   # other providers first: fresh quota
                for m in ms:
                    if model_key(m) not in skip and self.auth.get_api_key(m["provider"]):
                        return m
        return None

    def _request_assistant(self) -> Optional[Dict[str, Any]]:
        assert self.signal is not None
        if not self.model:
            err = self._error_message("No model selected. Use /model or /login to configure a provider.")
            self._append_message(err)
            return err
        context = self.llm_context()
        self.last_system_prompt = context["systemPrompt"]
        reason = getattr(self, "_request_reason", "continuation")
        self._request_reason = "continuation"
        routed = self._route(context, reason)
        if isinstance(routed, str):
            err = self._error_message(routed)
            self._append_message(err)
            return err
        model, level = routed
        builtin = self._builtin_antigravity(model)
        if builtin is not None:
            model, level = builtin, clamp_thinking(builtin, level)
        r = self.emit("before_provider_request", {"payload": context, "model": model}, to_ui=False)
        if isinstance(r, dict) and isinstance(r.get("payload"), dict) and "messages" in r["payload"]:
            context = r["payload"]
        self.emit("cache_warming_decision", {"model": model, "reason": reason}, to_ui=False)
        extra_headers: Dict[str, str] = {}
        rh = self.emit("before_provider_headers", {"model": model, "headers": dict(model.get("headers") or {})}, to_ui=False)
        if isinstance(rh, dict) and isinstance(rh.get("headers"), dict):
            extra_headers = {str(k): str(v) for k, v in rh["headers"].items()}
        retry = self.settings.get("retry") or {}
        max_retries = int(retry.get("maxRetries", 3)) if retry.get("enabled", True) else 0
        attempt = 0
        tried_fallbacks: List[str] = []
        roster_reloaded = False
        while True:
            api_key = self.auth.get_api_key(model["provider"])
            if not api_key and tried_fallbacks is not None and not self.signal.aborted:   # every key cooling down
                nxt = self._next_fallback(model, tried_fallbacks)
                if nxt is not None:
                    tried_fallbacks.append(model_key(model))
                    self._notify({"type": "notice", "level": "warning",
                                  "message": f"{model_key(model)} has no usable key left; continuing with {model_key(nxt)}"})
                    model, attempt = nxt, 0
                    level = clamp_thinking(model, level)
                    continue
            wait = self.auth.keyring_wait_seconds(model["provider"]) if not api_key else None
            key_waits = locals().get("key_waits", 0)
            if wait is not None and key_waits < 3 and wait <= float(self.settings.get("keyWaitMaxSeconds", 90)) and not self.signal.aborted:
                key_waits += 1
                self._notify({"type": "notice", "level": "warning",   # all keys (and fallbacks) cooling down: wait for the first
                              "message": f"All {model['provider']} keys are rate-limited; waiting {wait:.0f}s for the first one"})
                end = time.time() + wait + 1
                while time.time() < end and not self.signal.aborted:
                    time.sleep(0.2)
                continue
            if not api_key:
                err = self._error_message(f"No API key found for {model['provider']}. Use /login or set the provider's API key.")
                self._append_message(err)
                return err
            partial = {"role": "assistant", "content": [], "provider": model["provider"], "model": model["id"],
                       "api": model.get("api"), "usage": empty_usage(), "stopReason": "stop", "timestamp": now_ms()}
            started = False
            try:
                merged_headers = {**(model.get("headers") or {}), **extra_headers} or None
                options = {"apiKey": api_key, "reasoning": level if model.get("reasoning") else None,
                           "signal": self.signal, "onResponse": self._on_provider_response, "headers": merged_headers}
                if model.get("api") == "google-antigravity":  # the Cloud Code project found at sign-in
                    options["projectId"] = self.auth.credential_extra(model["provider"]).get("projectId")
                elif model.get("api") == "claude-cli":  # Claude Code runs in this session's folder, with its settings
                    options.update({"cwd": self.cwd, "claudeCli": self.claude_cli_settings(),
                                    "sessionKey": self.sessions.session_id, "agentDir": str(self.agent_dir),
                                    "claudeTools": _ClaudeToolBridge(self), "claudeAppendPrompt": self.claude_prompt_append(),
                                    "claudeControl": _ClaudeControl(self), "addDirs": list(getattr(self, "_extra_dirs", []) or [])})
                    self._record_claude_settings()
                    if getattr(self.ui, "has_ui", False):  # its permission questions come to you here
                        options["claudeApprover"] = self._claude_approve
                elif model.get("api") == "acp":          # OpenCode: runs in this session's folder, with its own tools
                    options.update({"cwd": self.cwd, "sessionKey": self.sessions.session_id, "agentDir": str(self.agent_dir),
                                    "acpSettings": self.settings.get("opencodeCli") or {},
                                    "addDirs": list(getattr(self, "_extra_dirs", []) or [])})
                    if getattr(self.ui, "has_ui", False):  # its permission questions come to you here
                        options["acpApprover"] = self._acp_approve
                elif model.get("api") in ("openai-codex-responses", "github-copilot"):  # ChatGPT workspace / GHE host
                    extra = self.auth.credential_extra(model["provider"])
                    options.update({k: extra[k] for k in ("accountId", "enterpriseUrl") if extra.get(k)})
                for ev in ai_stream(model, context, options):
                    if ev["type"] == "start":
                        self.emit("provider_stream_event", {"event": ev}, to_ui=False)
                        self.emit("message_start", {"message": partial})
                        started = True
                    elif ev["type"] == "done":
                        self.emit("provider_stream_event", {"event": ev}, to_ui=False)
                        msg = ev["message"]
                        msg["thinkingLevel"] = level
                        r2 = self.emit("message_end", {"message": msg})
                        if isinstance(r2, dict) and isinstance(r2.get("message"), dict):
                            msg = r2["message"]
                        self.sessions.append_message(msg)
                        return msg
                    else:
                        if ev["type"] == "text_delta":
                            if not partial["content"] or partial["content"][-1]["type"] != "text":
                                partial["content"].append({"type": "text", "text": ""})
                            partial["content"][-1]["text"] += ev["delta"]
                        elif ev["type"] == "thinking_delta":
                            if not partial["content"] or partial["content"][-1]["type"] != "thinking":
                                partial["content"].append({"type": "thinking", "thinking": ""})
                            partial["content"][-1]["thinking"] += ev["delta"]
                        elif ev["type"] == "toolcall_end":
                            partial["content"].append(ev["toolCall"])
                        self.emit("message_update", {"message": partial, "assistantMessageEvent": ev})
                return None
            except AbortedError:
                partial["stopReason"] = "aborted"
                partial["errorMessage"] = "Request aborted"
                if not started:
                    self.emit("message_start", {"message": partial})
                self.emit("message_end", {"message": partial})
                self.sessions.append_message(partial)
                return partial
            except ProviderError as e:
                upstream = "upstream" in str(e).lower()   # the model's host is overloaded, not this key: don't bench keys
                if e.status in (429, 401, 402, 403) and not upstream and self.auth.key_source(model["provider"]) == "keyring":
                    # key fallback: cool this key down (long when its quota is spent) and go straight to the next key
                    msg = str(e).lower()
                    spent = e.status in (401, 402, 403) or any(w in msg for w in ("quota", "resource_exhausted", "exceeded", "billing", "credits"))
                    left = self.auth.block_keyring_key(model["provider"], 3600 if spent else 60, f"http_{e.status}")
                    if left > 0 and not partial["content"] and not self.signal.aborted:
                        self._notify({"type": "notice", "level": "warning",
                                      "message": f"{model['provider']} key hit its limit ({e.status}); switching to the next key ({left} left)"})
                        continue
                if attempt < max_retries and (e.transient or e.status == 429) and not getattr(e, "retried", False)                         and not self.signal.aborted and not partial["content"]:
                    attempt += 1
                    delay = min(float(retry.get("baseDelayMs", 2000)) * (2 ** (attempt - 1)) / 1000,
                                float(retry.get("maxAgentDelayMs", 60000)) / 1000)
                    if e.retry_after:
                        delay = min(max(delay, e.retry_after), float(retry.get("maxAgentDelayMs", 60000)) / 1000)
                    self._notify({"type": "auto_retry_start", "attempt": attempt, "maxAttempts": max_retries,
                                  "delayMs": int(delay * 1000), "errorMessage": str(e)})
                    self.emit("auto_retry_start", {"attempt": attempt, "maxAttempts": max_retries,
                                                   "delayMs": int(delay * 1000), "errorMessage": str(e)}, to_ui=False)
                    end = time.time() + delay
                    while time.time() < end and not self.signal.aborted:
                        time.sleep(0.1)
                    self._notify({"type": "auto_retry_end", "attempt": attempt})
                    self.emit("auto_retry_end", {"attempt": attempt}, to_ui=False)
                    if self.signal.aborted:
                        return None
                    if self.model and self.model.get("virtual"):
                        failed = {"model": model, "thinkingLevel": level, "message": dict(partial, stopReason="error", errorMessage=str(e))}
                        rr = self._route(context, "retry", failed)
                        if isinstance(rr, str):
                            err = self._error_message(rr)
                            self._append_message(err)
                            return err
                        model, level = rr
                    continue
                if (e.status == 404 and not roster_reloaded and not partial["content"] and not self.signal.aborted
                        and model["provider"] in AUTHORITATIVE_DISCOVERY):
                    # like OMP's periodic re-discovery: the account's roster changed (a tier was renamed or withdrawn),
                    # so reload it once and retry with the current name for this model
                    roster_reloaded = True
                    try:
                        self.refresh_models(providers=[model["provider"]], force=True)
                    except Exception:
                        pass
                    fresh = self.registry.find(model["provider"], model["id"])
                    if fresh is not None and (fresh.get("wireVariants") != model.get("wireVariants")):
                        self._notify({"type": "notice", "level": "info",
                                      "message": f"{model_key(model)}: Antigravity's model list changed; retrying with the current one."})
                        if self.model and model_key(self.model) == model_key(fresh):
                            self.model = fresh
                        model, attempt = fresh, 0
                        continue
                nxt = self._next_fallback(model, tried_fallbacks) if not partial["content"] and not self.signal.aborted else None
                if nxt is not None:   # failover: the model is unavailable, carry on with the next one in the list
                    tried_fallbacks.append(model_key(model))
                    self._notify({"type": "notice", "level": "warning",
                                  "message": f"{model_key(model)} failed ({str(e)[:120]}); continuing with {model_key(nxt)}"})
                    model, attempt = nxt, 0
                    level = clamp_thinking(model, level)
                    continue
                err = dict(partial, stopReason="error", errorMessage=str(e))
                if not started:
                    self.emit("message_start", {"message": err})
                self.emit("message_end", {"message": err})
                self.sessions.append_message(err)
                return err

    def _route(self, context: Dict[str, Any], reason: str, failed: Optional[Dict[str, Any]] = None):
        """Selected model -> (physical model, thinking level). Virtual models ask their extension router
        (Pi docs/virtual-models.md); router state is kept on the branch as `virtual-model-state` entries."""
        sel = self.model
        assert sel is not None
        if not sel.get("virtual"):
            return sel, self.thinking_level
        key = f"{sel['provider']}/{sel['id']}"
        previous, state = None, None
        for e in reversed(self.sessions.get_branch()):
            if previous is None and e.get("type") == "message" and e["message"].get("role") == "assistant" \
                    and e["message"].get("stopReason") not in ("error", "aborted"):
                m = e["message"]
                pm = self.registry.find(m.get("provider"), m.get("model")) or {"provider": m.get("provider"), "id": m.get("model")}
                previous = {"model": pm, "thinkingLevel": m.get("thinkingLevel")}
            if state is None and e.get("type") == "custom" and e.get("customType") == "virtual-model-state" \
                    and (e.get("data") or {}).get("model") == key:
                state = (e.get("data") or {}).get("state")
            if previous is not None and state is not None:
                break
        request: Dict[str, Any] = {"model": {k: v for k, v in sel.items() if not k.startswith("_")}, "thinkingLevel": self.thinking_level,
                                   "reason": reason, "previous": previous, "state": state if reason != "direct" else None,
                                   "messages": [{"role": "system", "content": context.get("systemPrompt", "")}] + list(context.get("messages") or [])}
        if failed:
            request["failed"] = failed
        if not hasattr(self.ext, "route_virtual"):
            return f"Virtual model {key} has no router (its extension is not loaded)."
        try:
            r = self.ext.route_virtual(sel["provider"], sel["id"], request)
        except Exception as e:
            return f"Virtual model {key} failed to route: {e}"
        rm = (r or {}).get("model") or {}
        phys = self.registry.find(rm.get("provider"), rm.get("id")) or self.registry.resolve(f"{rm.get('provider')}/{rm.get('id')}")
        if not phys or phys.get("virtual"):
            return f"Virtual model {key} routed to {rm.get('provider')}/{rm.get('id')}, which is not a physical model in the catalog."
        if not self.auth.has_auth(phys["provider"]):
            return f"Virtual model {key} routed to {phys['provider']}/{phys['id']}, but {phys['provider']} has no credentials."
        if r.get("hasState") and reason != "direct":
            self.sessions.append_custom("virtual-model-state", {"model": key, "state": r.get("state")})
        level = clamp_thinking(phys, r.get("thinkingLevel") or "medium")
        self._notify({"type": "model_routed", "model": phys, "thinkingLevel": level})
        self.routed = (phys, level)
        return phys, level

    def direct_model(self) -> Dict[str, Any]:
        """Physical model for requests outside the agent loop (compaction, summaries): a virtual selection is routed
        with reason `direct`, falling back to the physical model that answered last."""
        m = self.model or {}
        if not m.get("virtual"):
            return m
        r = self._route({"systemPrompt": "", "messages": []}, "direct")
        if not isinstance(r, str):
            return r[0]
        return getattr(self, "routed", (None,))[0] or m

    def _on_provider_response(self, status: int, headers: Dict[str, str]) -> None:
        self.emit("after_provider_response", {"status": status, "headers": headers}, to_ui=False)

    def _error_message(self, text: str) -> Dict[str, Any]:
        m = self.model or {}
        return {"role": "assistant", "content": [], "provider": m.get("provider"), "model": m.get("id"), "api": m.get("api"),
                "usage": empty_usage(), "stopReason": "error", "errorMessage": text, "timestamp": now_ms()}

    def _tool_result_msg(self, call: Dict[str, Any], text: str, is_error: bool, details: Any = None) -> Dict[str, Any]:
        return {"role": "toolResult", "toolCallId": call["id"], "toolName": call["name"],
                "content": [{"type": "text", "text": text}], "details": details, "isError": is_error, "timestamp": now_ms()}

    def _execute_tool(self, call: Dict[str, Any]) -> Dict[str, Any]:
        msg = self._run_tool(call)
        self._append_message(msg)
        return msg

    def _run_tool(self, call: Dict[str, Any], tools: Optional[Dict[str, ToolDef]] = None, nested: bool = False) -> Dict[str, Any]:
        """The tool pipeline: lookup, argument validation, permission gate, tool_call hooks, execute, tool_result hooks.
        Returns the toolResult message (not yet appended)."""
        assert self.signal is not None or nested
        tools = tools if tools is not None else {t.name: t for t in self.active_tools()}
        tool = tools.get(call["name"])
        args = call.get("arguments") or {}
        signal = self.signal
        self.emit("tool_execution_start", {"toolCallId": call["id"], "toolName": call["name"], "args": args})
        result: Dict[str, Any]
        if tool is None:
            result = {"content": [{"type": "text", "text": f"Tool {call['name']} not found"}], "isError": True, "details": None}
        else:
            if tool.prepare_arguments:
                args = tool.prepare_arguments(args)
            missing = [k for k in (tool.parameters.get("required") or []) if k not in (args or {})]
            if missing:
                result = {"content": [{"type": "text", "text": "Validation failed for tool \"%s\":\n%s" % (
                    call["name"], "\n".join(f"- {k}: missing" for k in missing))}], "isError": True, "details": None}
            else:
                r = None
                why = self.caps.gate(call["name"], args)  # capability gates (e.g. plan mode is read-only)
                if why:
                    r = {"block": True, "reason": why}
                if r is None and self.gate is not None:
                    ok, why = self.gate.check(call["name"], args)
                    if not ok:
                        r = {"block": True, "reason": why}
                if r is None:
                    r = self.emit("tool_call", {"toolCallId": call["id"], "toolName": call["name"], "input": args}, to_ui=False)
                if isinstance(r, dict) and isinstance(r.get("input"), dict):
                    args = r["input"]
                if isinstance(r, dict) and r.get("block"):
                    result = {"content": [{"type": "text", "text": r.get("reason") or "Tool call blocked by extension"}],
                              "isError": True, "details": None, "blocked": True}
                else:
                    def on_update(partial: Dict[str, Any]) -> None:
                        self.emit("tool_execution_update", {"toolCallId": call["id"], "toolName": call["name"], "args": args,
                                                            "partialResult": partial})
                    ctx = ToolContext(cwd=self.cwd, signal=signal, model=self.model, session=self)
                    try:
                        if nested and call.get("_raw") and tool.__dict__.get("raw_execute"):
                            raw = tool.__dict__["raw_execute"](args, signal)
                            result = self.mcp.result_for_model(raw, tool.name) if self.mcp else {"content": []}
                            result["raw"] = raw
                        else:
                            result = tool.execute(call["id"], args, signal, on_update, ctx)
                        result.setdefault("details", None)
                        if tool.name != "read" and any(b.get("type") == "image" for b in result.get("content") or []):
                            from .images import normalize_tool_result_images
                            result["content"] = normalize_tool_result_images(
                                result["content"], self.settings.get("images.autoResize", True) is not False)
                    except ToolError as e:
                        result = {"content": [{"type": "text", "text": str(e)}], "isError": True, "details": None}
                    except Exception as e:
                        result = {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True, "details": None}
                    result = self.caps.after_tool(call["name"], args, result)
                    r2 = self.emit("tool_result", {"toolCallId": call["id"], "toolName": call["name"], "input": args,
                                                   "content": result.get("content"), "details": result.get("details"),
                                                   "isError": bool(result.get("isError"))}, to_ui=False)
                    if isinstance(r2, dict):
                        for k in ("content", "details", "isError"):
                            if k in r2 and r2[k] is not None:
                                result[k] = r2[k]
        msg = {"role": "toolResult", "toolCallId": call["id"], "toolName": call["name"], "content": result.get("content") or [],
               "details": result.get("details"), "isError": bool(result.get("isError")), "timestamp": now_ms()}
        self.emit("tool_execution_end", {"toolCallId": call["id"], "toolName": call["name"], "args": args, "result": result,
                                         "isError": msg["isError"]})
        if nested:
            msg["_raw"] = result.get("raw")
            msg["_blocked"] = bool(result.get("blocked"))
        return msg

    def execute_nested(self, call_id: str, name: str, args: Dict[str, Any], signal=None, script_value: bool = True):
        """A codemode script's tool call. Returns (ok, value for the script, error text)."""
        callable_ = self.codemode_callable()
        tools = {n: v[0] for n, v in callable_.items()}
        if name not in tools:
            return False, None, f"Tool {name} not found"
        tool = tools[name]
        msg = self._run_tool({"id": call_id, "name": name, "arguments": args, "_raw": True}, tools, nested=True)
        text = "\n".join(b.get("text", "") for b in msg["content"] if b.get("type") == "text")
        if tool.__dict__.get("mcp"):
            raw = msg.get("_raw")
            if raw is not None and not msg.get("_blocked"):
                return True, raw, None
            return False, None, text or "MCP tool call failed"
        if name == "bash":
            d = msg.get("details") or {}
            if msg["isError"] and not d.get("exitCode"):
                return False, None, text
            full = d.get("fullOutputPath")
            output = text
            if full and os.path.exists(full):
                try:
                    data = Path(full).read_text(encoding="utf-8", errors="replace")
                    lim = 1024 * 1024
                    output = data if len(data) <= lim else data[:lim // 2] + "\n...[output omitted]...\n" + data[-lim // 2:]
                except OSError:
                    pass
            v = {"output": output, "truncated": bool(d.get("truncation")) or bool(full), "exit_code": d.get("exitCode"),
                 "wall_time_seconds": d.get("wallTimeSeconds", 0)}
            if full:
                v["full_output_path"] = full
            return True, v, None
        if msg["isError"]:
            return False, None, text or "Tool call failed"
        if name == "read":
            imgs = [b for b in msg["content"] if b.get("type") == "image"]
            if imgs:
                return True, {"type": "image", "data": imgs[0]["data"], "mimeType": imgs[0]["mimeType"], "note": text}, None
        if tool.__dict__.get("output_schema") and isinstance(msg.get("details"), dict) and "structuredContent" in msg["details"]:
            return True, msg["details"]["structuredContent"], None
        return True, text, None

    def _parallel_batches(self, calls: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
        """Consecutive read-only calls form one batch that runs concurrently; any other call runs alone."""
        if not self.settings.get("parallelReadOnlyTools", True):
            return [[c] for c in calls]
        tools = {t.name: t for t in self.active_tools()}
        out: List[List[Dict[str, Any]]] = []
        for c in calls:
            t = tools.get(c["name"])
            ro = bool(t and t.read_only)
            if ro and out and out[-1][0].get("_ro"):
                out[-1].append(c)
            else:
                out.append([c])
            c["_ro"] = ro
        for b in out:
            for c in b:
                c.pop("_ro", None)
        return out

    # ================================================================================== context usage
    def context_usage(self) -> Dict[str, Any]:
        window = int((self.model or {}).get("contextWindow") or 0)
        ctx = self.sessions.build_context()
        tokens = None
        msgs = ctx["messages"]
        last_idx = None
        for i in range(len(msgs) - 1, -1, -1):
            m = msgs[i]
            if m.get("role") == "assistant" and m.get("usage") and m.get("stopReason") not in ("error", "aborted"):
                u = m["usage"]
                if m.get("contextWindow") and m.get("model") == (self.model or {}).get("id") \
                        and m.get("provider") == (self.model or {}).get("provider"):
                    window = int(m["contextWindow"])              # as reported by Claude Code (claude-cli)
                tokens = u.get("input", 0) + u.get("cacheRead", 0) + u.get("cacheWrite", 0) + u.get("output", 0)
                last_idx = i
                break
        trailing = msgs[last_idx + 1:] if last_idx is not None else msgs
        est = (tokens or estimate_tokens(self.system_prompt())) + sum(estimate_tokens(m) for m in trailing)
        return {"tokens": est, "contextWindow": window, "percent": (est / window * 100) if window else None}

    def totals(self) -> Dict[str, Any]:
        t = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "cost": 0.0, "messages": 0, "toolCalls": 0}
        for e in self.sessions.entries:
            if e.get("type") == "message":
                m = e["message"]
                t["messages"] += 1
                if m.get("role") == "assistant":
                    u = m.get("turnUsage") or m.get("usage") or {}       # claude-cli: all API calls of the turn
                    for k in ("input", "output", "cacheRead", "cacheWrite"):
                        t[k] += u.get(k, 0) or 0
                    t["cost"] += (u.get("cost") or {}).get("total", 0) or 0
                    t["toolCalls"] += sum(1 for b in m.get("content") or [] if b.get("type") == "toolCall")
            elif e.get("type") in ("compaction", "branch_summary", "usage") and e.get("usage"):
                u = e["usage"]
                t["cost"] += (u.get("cost") or {}).get("total", 0) or 0
            elif e.get("type") == "custom" and e.get("customType") == "subagent-usage":
                data = e.get("data") or {}
                u = data.get("usage") or {}
                t["input"] += u.get("input", 0) or 0
                t["output"] += u.get("output", 0) or 0
                t["cost"] += u.get("cost", 0) or 0
                t["toolCalls"] += data.get("toolCalls", 0) or 0
        return t

    # ================================================================================== compaction
    def _should_compact(self) -> bool:
        c = self.settings.get("compaction") or {}
        if not c.get("enabled", True) or not self.model:
            return False
        if self.model.get("api") in ("claude-cli", "acp"):   # Claude Code / OpenCode compact their own context
            return False
        u = self.context_usage()
        return bool(u["contextWindow"]) and u["tokens"] > u["contextWindow"] - int(c.get("reserveTokens", 16384))

    def compact(self, custom_instructions: Optional[str] = None, reason: str = "manual") -> Optional[Dict[str, Any]]:
        if (self.model or {}).get("api") == "claude-cli":
            return self._compact_claude_cli(custom_instructions) if reason == "manual" else None
        ctx = self.sessions.build_context()
        entries = [e for e in ctx["entries"] if e["type"] != "compaction"]
        prev = next((e for e in ctx["entries"] if e["type"] == "compaction"), None)
        keep = int((self.settings.get("compaction") or {}).get("keepRecentTokens", 20000))
        acc, cut_idx = 0, None
        for i in range(len(entries) - 1, -1, -1):
            e = entries[i]
            acc += estimate_tokens(e)
            is_turn_start = e["type"] == "message" and e["message"].get("role") == "user"
            if acc >= keep and is_turn_start:
                cut_idx = i
                break
        if cut_idx is None:
            # keep the last user turn at minimum
            users = [i for i, e in enumerate(entries) if e["type"] == "message" and e["message"].get("role") == "user"]
            cut_idx = users[-1] if users else None
        if cut_idx is None or cut_idx == 0:
            self._notify({"type": "notice", "level": "info", "message": "Nothing to compact yet."})
            return None
        to_summarize = entries[:cut_idx]
        first_kept = entries[cut_idx]["id"]
        tokens_before = self.context_usage()["tokens"]
        prep = {"firstKeptEntryId": first_kept, "tokensBefore": tokens_before, "reason": reason}
        r = self.emit("session_before_compact", {"preparation": prep, "customInstructions": custom_instructions}, to_ui=False)
        if not (isinstance(r, dict) and (r.get("cancel") or isinstance(r.get("compaction"), dict))):
            r = self.caps.on_compact({**prep, "entries": to_summarize, "previousCompaction": prev}, custom_instructions) or r
        if isinstance(r, dict) and r.get("cancel"):
            return None
        self._notify({"type": "auto_compaction_start" if reason != "manual" else "compaction_start", "reason": reason})
        if reason != "manual":
            self.emit("auto_compaction_start", {"reason": reason}, to_ui=False)
        summary, usage, details, from_hook = None, None, None, False
        if isinstance(r, dict) and isinstance(r.get("compaction"), dict):
            summary = r["compaction"].get("summary")
            first_kept = r["compaction"].get("firstKeptEntryId", first_kept)
            details = r["compaction"].get("details")
            from_hook = True
        if summary is None:
            msgs = convert_to_llm([m for e in to_summarize for m in SessionManager.entry_to_messages(e)])
            prompt = f"<conversation>\n{serialize_conversation(msgs)}\n</conversation>\n\n"
            if prev:
                prompt += f"<previous-summary>\n{prev.get('summary', '')}\n</previous-summary>\n\n"
            prompt += UPDATE_SUMMARIZATION_PROMPT if prev else SUMMARIZATION_PROMPT
            if custom_instructions:
                prompt += f"\n\nAdditional focus: {custom_instructions}"
            try:
                dm = self.direct_model()
                reply = ai_complete(dm, {"systemPrompt": SUMMARIZATION_SYSTEM_PROMPT,
                                         "messages": [{"role": "user", "content": prompt, "timestamp": now_ms()}], "tools": []},
                                    {"apiKey": self.auth.get_api_key(dm["provider"]), "maxTokens": 8192,
                                     "signal": self.signal})
            except Exception as e:
                self.emit("session_compact_failed", {"error": str(e)})
                self._notify({"type": "notice", "level": "error", "message": f"Compaction failed: {e}"})
                return None
            if reply.get("stopReason") in ("error", "length"):
                self.emit("session_compact_failed", {"error": reply.get("errorMessage") or "summary incomplete"})
                self._notify({"type": "notice", "level": "error", "message": f"Compaction failed: {reply.get('errorMessage') or 'token cap'}"})
                return None
            summary = text_of(reply["content"]).strip()
            usage = reply.get("usage")
        if details is None:
            files_read, files_mod = set(), set()
            for e in to_summarize:
                m = e.get("message") or {}
                for b in m.get("content") or [] if isinstance(m.get("content"), list) else []:
                    if b.get("type") == "toolCall":
                        p = (b.get("arguments") or {}).get("path")
                        if p:
                            (files_read if b["name"] == "read" else files_mod if b["name"] in ("write", "edit") else set()).add(p)
            details = {"readFiles": sorted(files_read), "modifiedFiles": sorted(files_mod)}
        entry = self.sessions.append_compaction(summary, first_kept, tokens_before, details, from_hook, usage)
        self.emit("session_compact", {"compactionEntry": entry, "fromExtension": from_hook})
        if reason != "manual":
            self.emit("auto_compaction_end", {"compactionEntry": entry, "fromExtension": from_hook}, to_ui=False)
        self._notify({"type": "compaction_end", "entry": entry})
        return entry

    def refresh_models(
        self,
        providers: Optional[List[str]] = None,
        *,
        force: bool = False,
        allow_network: bool = True,
    ) -> Dict[str, Any]:
        """Refresh model catalogs for `providers` (or all signed-in + refreshable providers)."""
        from .ai import discovery
        if providers is not None:
            targets = [str(p).strip() for p in providers if str(p).strip()]
        else:
            known = sorted({m["provider"] for m in self.registry.all() if m.get("provider") != "faux"})
            ref_ext = set(getattr(self.ext, "refreshable_providers", ()))
            targets = [p for p in known if p in ref_ext or self.auth.has_auth(p)
                       or self.registry.provider_info(p).get("api") == "acp"]   # OpenCode: `opencode models`
        updated: List[Dict[str, Any]] = []
        errors: Dict[str, str] = {}
        for prov in targets:
            res_p = discovery.refresh_provider(self, prov, force=force, allow_network=allow_network)
            if res_p.get("ok"):
                if res_p.get("count"):
                    updated.append({"provider": prov, "count": res_p["count"], "cached": bool(res_p.get("cached"))})
            else:
                errors[prov] = str(res_p.get("error") or "refresh failed")
        if updated:
            self._notify({"type": "state"})
        return {"updated": updated, "errors": errors}

    # ================================================================================== model / thinking
    def set_model(self, model: Dict[str, Any]) -> None:
        prev = self.model
        self.model = model
        new_level = clamp_thinking(model, self.thinking_level if self.thinking_level != "off" else self.settings.get("defaultThinkingLevel", "off"))
        if new_level != self.thinking_level:
            self.set_thinking_level(new_level)
        self.sessions.append_model_change(model["provider"], model["id"])
        self.emit("model_select", {"model": model, "previousModel": prev, "source": "set"})

    def set_thinking_level(self, level: str) -> None:
        level = clamp_thinking(self.model, level)
        prev = self.thinking_level
        self.thinking_level = level
        self.sessions.append_thinking_level_change(level)
        self.emit("thinking_level_select", {"level": level, "previousLevel": prev})

    def cycle_thinking(self) -> str:
        if not self.model or not self.model.get("reasoning"):
            return self.thinking_level
        levels = THINKING_LEVELS
        self.set_thinking_level(levels[(levels.index(self.thinking_level) + 1) % len(levels)])
        return self.thinking_level

    def cycle_model(self, direction: int = 1) -> Optional[Dict[str, Any]]:
        pool = self.scoped_models or [m for m in self.registry.all() if self.auth.has_auth(m["provider"]) and m["provider"] != "faux"]
        if not pool:
            return None
        keys = [model_key(m) for m in pool]
        cur = model_key(self.model)
        idx = (keys.index(cur) + direction) % len(pool) if cur in keys else 0
        self.set_model(pool[idx])
        return pool[idx]

    # ================================================================================== session ops
    def _replace_session(self, reason: str, fn: Callable[[], None]) -> bool:
        before = {"new": "session_before_switch", "resume": "session_before_switch", "fork": "session_before_fork"}.get(reason)
        if before:
            r = self.emit(before, {"reason": reason}, to_ui=False)
            if isinstance(r, dict) and r.get("cancel"):
                return False
        self.emit("session_shutdown", {"reason": reason})
        fn()
        ctx = self.sessions.build_context()
        if ctx.get("model") and ctx["model"].get("provider"):
            m = self.registry.resolve(f"{ctx['model']['provider']}/{ctx['model']['modelId']}")
            if m:
                self.model = m
        if ctx.get("thinkingLevel"):
            self.thinking_level = clamp_thinking(self.model, ctx["thinkingLevel"])
        if reason == "resume":
            self._restore_claude_settings()
        self.emit("session_start", {"reason": reason})
        if reason in ("new", "resume"):
            self.emit("session_switch", {"reason": reason}, to_ui=False)
        self._notify({"type": "session_replaced", "reason": reason})
        return True

    def new_session(self) -> bool:
        return self._replace_session("new", lambda: self.sessions.new_session())

    def resume(self, path: str) -> bool:
        return self._replace_session("resume", lambda: self.sessions.open(path))

    def fork(self, entry_id: str, position: str = "before") -> bool:
        return self._replace_session("fork", lambda: self.sessions.fork_to_new_file(entry_id, position))

    def clone(self) -> bool:
        return self._replace_session("fork", lambda: self.sessions.clone())

    def navigate_tree(self, target_id: Optional[str], summarize: bool = False, label: Optional[str] = None) -> bool:
        r = self.emit("session_before_tree", {"targetId": target_id}, to_ui=False)
        if isinstance(r, dict) and r.get("cancel"):
            return False
        old_leaf = self.sessions.leaf_id
        target = self.sessions.get_entry(target_id) if target_id else None
        # selecting a user message puts its text back in the editor and continues from its parent (Pi behaviour)
        new_leaf = target.get("parentId") if target and target["type"] == "message" and target["message"].get("role") == "user" else target_id
        if summarize and old_leaf and self.model:
            abandoned = [e for e in self.sessions.get_branch(old_leaf) if e["id"] not in {x["id"] for x in self.sessions.get_branch(new_leaf)}]
            if abandoned:
                msgs = convert_to_llm([m for e in abandoned for m in SessionManager.entry_to_messages(e)])
                try:
                    dm = self.direct_model()
                    reply = ai_complete(dm, {"systemPrompt": SUMMARIZATION_SYSTEM_PROMPT, "messages": [{
                        "role": "user", "content": f"<conversation>\n{serialize_conversation(msgs)}\n</conversation>\n\nSummarize this "
                        f"abandoned branch briefly: goal, what was tried, results, and anything the next branch should know.",
                        "timestamp": now_ms()}], "tools": []}, {"apiKey": self.auth.get_api_key(dm["provider"]), "maxTokens": 4096})
                    summary = text_of(reply["content"]).strip()
                    if summary:
                        self.sessions.set_leaf(new_leaf)
                        self.sessions.append_branch_summary(new_leaf, old_leaf, summary)
                        new_leaf = self.sessions.leaf_id
                except Exception as e:
                    self._notify({"type": "notice", "level": "warning", "message": f"Branch summary failed: {e}"})
        self.sessions.set_leaf(new_leaf)
        if label and target_id:
            self.sessions.append_label(target_id, label)
        self.emit("session_tree", {"newLeafId": new_leaf, "oldLeafId": old_leaf})
        self._notify({"type": "session_replaced", "reason": "tree"})
        return True

    def set_session_name(self, name: str) -> None:
        self.sessions.append_session_info(name)
        self.emit("session_info_changed", {"name": name})

    # ================================================================================== user bash
    def user_bash(self, command: str, exclude_from_context: bool = False) -> Dict[str, Any]:
        r = self.emit("user_bash", {"command": command, "excludeFromContext": exclude_from_context, "cwd": self.cwd}, to_ui=False)
        if isinstance(r, dict) and isinstance(r.get("result"), dict):
            out = r["result"]
            result = {"output": out.get("output", ""), "exitCode": out.get("exitCode"), "cancelled": bool(out.get("cancelled")),
                      "truncated": bool(out.get("truncated")), "fullOutputPath": out.get("fullOutputPath")}
        else:
            sig = AbortSignal()
            self.signal = self.signal or sig
            self._notify({"type": "bash_start", "command": command})
            bash_ops = getattr(self, "bash_operations", None)
            if bash_ops is not None:
                from .tools.operations import run_user_bash
                raw = run_user_bash(command, self.cwd, operations=bash_ops, signal=sig,
                                    on_output=lambda t: self._notify({"type": "bash_output", "chunk": t}),
                                    env=self._bash_env())
            else:
                raw = run_shell(command, self.cwd, signal=sig, on_output=lambda t: self._notify({"type": "bash_output", "chunk": t}),
                                shell_path=self.settings.get("shellPath"), prefix=self.settings.get("shellCommandPrefix"), env=self._bash_env())
            tr = truncate_tail(raw.get("output", ""))
            result = {"output": tr["content"], "exitCode": raw.get("exitCode"), "cancelled": bool(raw.get("cancelled")),
                      "truncated": bool(tr.get("truncated") or raw.get("truncated")),
                      "fullOutputPath": raw.get("fullOutputPath") or tr.get("fullOutputPath")}
            if self.signal is sig:
                self.signal = None
        msg = {"role": "bashExecution", "command": command, **result, "timestamp": now_ms()}
        if exclude_from_context:
            msg["excludeFromContext"] = True
        if self.is_streaming:
            self.next_turn_messages.append(msg)
        else:
            self._append_message(msg)
        return msg

    # ================================================================================== shutdown
    def shutdown(self, reason: str = "quit") -> None:
        self.abort()
        self.emit("session_shutdown", {"reason": reason})
        self.caps.unload()
        try:
            self.ext.shutdown()
        except Exception:
            pass
        if self.mcp is not None:
            self.mcp.close()

    def _only_extensions(self) -> List[str]:
        """The profile's `only_extensions` allowlist (lower-cased), or [] when it loads extensions as usual."""
        names = self.profile.get("only_extensions")
        if isinstance(names, str):
            names = [n for n in names.replace(",", " ").split() if n]
        return [str(n).strip().lower() for n in names or [] if str(n).strip()] if isinstance(names, (list, tuple)) else []

    def _apply_profile_flags(self) -> None:
        only = self._only_extensions()
        self.opts.no_extensions = self._no_extensions_flag or (self.profile.get("pi_extensions", True) is False and not only)
        self.opts.no_skills = self._no_skills_flag or (self.profile.get("skills", True) is False)
        self.opts.no_prompt_templates = self._no_prompt_templates_flag or (self.profile.get("prompt_templates", True) is False)
        self.opts.no_context_files = self._no_context_files_flag or (self.profile.get("context_files", True) is False)
        if self.profile.get("omni_plugins_pi", True) is False and not only:
            self.opts.omni_plugin_dir = None
        elif self._omni_plugin_dir_initial is not None:
            self.opts.omni_plugin_dir = self._omni_plugin_dir_initial

    def _ensure_valid_model_after_reload(self) -> None:
        if not self.model:
            return
        from .ai.models import PROVIDERS
        prov = str(self.model.get("provider") or "")
        if (
            prov in PROVIDERS
            or prov in self.registry.extension_providers
            or prov in self.registry.provider_overrides
        ):
            return
        fallback = None
        if prov == "antigravity" and self.auth.has_auth("google-antigravity"):
            fallback = self.registry.find("google-antigravity", str(self.model.get("id") or ""))
        if not fallback:
            fallback = self._first_authenticated_model()
        if fallback:
            self.model = fallback
            level = (
                fallback.get("_thinking")
                or self.opts.thinking
                or self.thinking_level
                or self.settings.get("defaultThinkingLevel", "off")
            )
            self.thinking_level = clamp_thinking(fallback, level)

    def _claude_settings_snapshot(self) -> Dict[str, Any]:
        cc = self.settings.get("claudeCli") or {}
        return {"profile": (self.profile or {}).get("name"), "permissionMode": cc.get("permissionMode"),
                "minimal": cc.get("minimal"), "addDirs": list(getattr(self, "_extra_dirs", []) or [])}

    def _record_claude_settings(self) -> None:
        """Remember this conversation's profile / Claude Code settings, so resuming it brings them back."""
        snap = self._claude_settings_snapshot()
        last = None
        for e in reversed(self.sessions.get_branch()):
            if e.get("type") == "custom" and e.get("customType") == "omni-settings":
                last = e.get("data")
                break
        if last != snap:
            self.sessions.append_custom("omni-settings", snap)

    def _restore_claude_settings(self) -> None:
        if self.settings.get("restoreSettingsOnResume", True) is False:
            return
        snap = next((e.get("data") for e in reversed(self.sessions.get_branch())
                     if e.get("type") == "custom" and e.get("customType") == "omni-settings"), None)
        if not isinstance(snap, dict):
            return
        cc = self.settings.get("claudeCli") or {}
        for k in ("permissionMode", "minimal"):
            if snap.get(k) is not None and cc.get(k) != snap.get(k):
                self.settings.set_global(f"claudeCli.{k}", snap[k])
        self._extra_dirs = [d for d in snap.get("addDirs") or [] if os.path.isdir(d)]
        if snap.get("profile") and snap["profile"] != (self.profile or {}).get("name"):
            try:
                self.switch_profile(snap["profile"])
            except Exception:
                pass

    def claude_status_text(self) -> str:
        m, snap = self.model or {}, self._claude_settings_snapshot()
        names = [t.name for t in self.claude_bridged_tools()] if m.get("api") == "claude-cli" else []
        return (f"model: {m.get('provider')}/{m.get('id')}\nthinking: {self.thinking_level}\n"
                f"permission mode: {snap['permissionMode'] or 'default'}\nminimal: {bool(snap['minimal'])}\n"
                f"profile: {snap['profile']}\ncwd: {self.cwd}\nextra dirs: {', '.join(snap['addDirs']) or '-'}\n"
                f"bridged Omni tools: {', '.join(names) or '-'}\n"
                "Live now: model, permission mode. From the next message: thinking, tools, minimal, folders. "
                "After this reply: profile, reload, compact.")

    def switch_profile(self, name: str) -> None:
        """Apply another profile in place (tools, hosts, gate, prompt) and reload resources."""
        self._resolve_profile(name)
        self.opts.profile = self.profile["name"]
        self.opts.tools = None
        self._apply_profile_flags()
        self.reload()

    def reload(self) -> None:
        self._ready.wait()
        self.emit("session_shutdown", {"reason": "reload"})
        try:
            self.ext.shutdown()
        except Exception:
            pass
        self.ext = NullHost()
        # the old profile's extension warnings no longer apply; the new host reports its own
        self.diagnostics = [d for d in self.diagnostics if not str(d).startswith(("extension ", "extensions disabled"))]
        self.settings.reload()
        self.registry.extension_providers.clear()
        self.registry.reload()
        self._resolve_profile(self.opts.profile)  # picks up capability toggles
        self._apply_profile_flags()
        self.load_resources()
        if not self.opts.no_extensions:
            self._start_extensions()
        self._load_profile_capabilities()
        self._init_tools()
        if self.mcp is not None:
            self.mcp.close()
            self.mcp = None
        self._mcp_auto = set()
        self._start_mcp()
        self._ensure_valid_model_after_reload()
        self.last_system_prompt = self.system_prompt()
        self.emit("session_start", {"reason": "reload"})
        self._apply_discovered_resources(self.emit("resources_discover", {"reason": "reload"}))
