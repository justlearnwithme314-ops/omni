"""Decides whether an `omni ...` invocation runs on the core (the Pi-based runtime and window) or on the legacy CLI.
Imports nothing heavy.

    omni                          core, active profile (omni.config.json `command_profile`, default pi)
    omni -c / -p "..." / --model  core, active profile (any invocation starting with a flag)
    omni "fix the tests"          core, active profile, with that first message
    omni run "..." [-m model]     core, print mode
    omni pi [...]                 core, pi profile
    omni --profile <name> [...]   core, that profile
    omni profile [name]           list / set the active profile
    omni install|remove|update|list   Pi packages (npm:, git:, local paths); also `omni pi install ...`
    omni mcp add|remove|list|login|logout
    omni legacy [...]             the previous Omni CLI and REPL (subcommands such as `models`, `toggle` go there too)
"""
from __future__ import annotations

import json
import sys
from typing import List, Optional


def _run_args(rest: List[str]) -> List[str]:
    out: List[str] = []
    has_prompt, j = False, 0
    while j < len(rest):  # `omni run "prompt" -m x` meant one-shot; keep that meaning (-p)
        a = rest[j]
        if a in ("--model", "-m") and j + 1 < len(rest):
            out += ["--model", rest[j + 1]]
            j += 2
            continue
        if a == "--mode" and j + 1 < len(rest):
            out += ["--profile", rest[j + 1]]
            j += 2
            continue
        has_prompt = has_prompt or not a.startswith("-")
        out.append(a)
        j += 1
    return (["-p"] if has_prompt else []) + out


def core_argv(argv: List[str]) -> Optional[List[str]]:
    """argv for the core CLI, or None when the legacy CLI should handle the invocation."""
    if argv and argv[0] in ("legacy", "--legacy"):
        return None
    if argv and argv[0] == "pi":
        return ["--profile", "pi"] + argv[1:]
    if "--profile" in argv:
        return argv
    from .profiles import active_profile_name
    prof = ["--profile", active_profile_name()]
    if not argv:
        return prof
    if argv[0] == "run":
        return prof + _run_args(argv[1:])
    if argv[0].startswith("-") or argv[0].startswith("@") or " " in argv[0]:
        return prof + argv
    return None


# backwards compatible name used by tests
pi_argv = core_argv


def profile_command(argv: List[str]) -> bool:
    """`omni profile` / `omni profiles` / `omni profile <name>` for core profiles. Returns True when handled."""
    if not argv or argv[0] not in ("profile", "profiles"):
        return False
    from .profiles import active_profile_name, list_profiles, set_active_profile
    profiles = {p["name"]: p for p in list_profiles()}
    if len(argv) == 1 or argv[0] == "profiles":
        cur = active_profile_name()
        print("\n  Omni profiles (lightest first)\n")
        for name, p in profiles.items():
            mark = "●" if name == cur else " "
            print(f"  {mark} {name:<11} {p.get('description', '')}")
        print("\n  omni profile <name>   switch      ·   omni --profile <name>   one run only\n")
        return True
    from .profiles import canonical
    if argv[1] == "compose" and len(argv) > 2:
        from .caps import load_user
        from .profiles import compose_profile
        from . import resources as res
        load_user(res.agent_dir())
        opts = {"--from": "lean", "--presets": "", "--add": "", "--remove": "", "--format": "json"}
        rest = argv[3:]
        try:
            for i in range(0, len(rest) - 1, 2):
                if rest[i] not in opts:
                    raise ValueError(f"unknown option {rest[i]} (use --from, --presets, --add, --remove, --format)")
                opts[rest[i]] = rest[i + 1]
            if len(rest) % 2 == 1:
                raise ValueError(f"option {rest[-1]} needs a value")
            split_csv = lambda v: [x.strip() for x in v.split(",") if x.strip()]
            prof = compose_profile(
                argv[2],
                base=opts["--from"],
                presets=split_csv(opts["--presets"]),
                add=split_csv(opts["--add"]),
                remove=split_csv(opts["--remove"]),
                save=True,
                fmt=opts["--format"],
            )
            print(f"  ✓ composed {prof['name']} ({len(prof['capabilities'])} modules, based on {prof['extends']})")
        except ValueError as e:
            print(f"  ✗ {e}")
        return True
    if argv[1] in ("new", "show", "delete") and len(argv) > 2:
        from .caps import load_builtin, load_user, merge_capability_lists
        from .profiles import delete_profile, describe_profile, load_profile, save_profile
        from . import resources as res
        load_user(res.agent_dir())
        try:
            if argv[1] == "show":
                print("\n".join(describe_profile(canonical(argv[2]))))
            elif argv[1] == "delete":
                delete_profile(argv[2])
                print(f"  ✓ deleted {argv[2].lower()}")
            else:  # omni profile new <name> [--from base] [--add a,b] [--remove c,d]
                opts = {"--from": "core", "--add": "", "--remove": ""}
                rest = argv[3:]
                for i in range(0, len(rest) - 1, 2):
                    if rest[i] not in opts:
                        raise ValueError(f"unknown option {rest[i]} (use --from, --add, --remove)")
                    opts[rest[i]] = rest[i + 1]
                base = canonical(opts["--from"])
                if base not in profiles:
                    raise ValueError(f"unknown base profile '{opts['--from']}'")
                known = load_builtin()
                edits = ["+" + c for c in opts["--add"].split(",") if c.strip()] + ["-" + c for c in opts["--remove"].split(",") if c.strip()]
                unknown = [e[1:] for e in edits if e[1:].strip() not in known]
                if unknown:
                    raise ValueError(f"unknown capability: {', '.join(unknown)}. Available: {', '.join(sorted(known))}")
                switches = {e[1:].strip(): e[0] == "+" for e in edits if known[e[1:].strip()].is_on is not None}
                features = [e[0] + e[1:].strip() for e in edits if known[e[1:].strip()].is_on is None]
                base_prof = load_profile(base)
                caps_list = merge_capability_lists(list(base_prof.get("capabilities") or []), features) if features else list(base_prof.get("capabilities") or [])
                scratch = json.loads(json.dumps(base_prof))
                for cid, on in switches.items():
                    known[cid].apply(scratch, on)
                extra = {k: v for k, v in scratch.items() if k not in ("capabilities", "name", "description")
                         and json.dumps(v, sort_keys=True) != json.dumps(base_prof.get(k), sort_keys=True)}
                path = save_profile(argv[2], base, caps_list, f"Custom: {base} with {len(caps_list)} module(s).", extra)
                print(f"  ✓ saved {argv[2].lower()} ({len(caps_list)} modules, based on {base}) -> {path}\n    use it: omni profile {argv[2].lower()}")
        except ValueError as e:
            print(f"  ✗ {e}")
        return True
    name = canonical(argv[1])
    if name not in profiles:
        return False  # maybe a legacy command profile; let the old CLI handle it
    set_active_profile(name)
    print(f"  ✓ active profile: {name} — {profiles[name].get('description', '')}")
    return True


def capability_command(argv: List[str]) -> bool:
    """`omni capabilities [--by-harness]` and `omni toggle [--profile <name>] <id> [on|off]`, without starting a session."""
    if not argv or argv[0] not in ("capabilities", "caps", "toggle"):
        return False
    import os
    from . import resources as res
    from .caps import effective_profile, load_builtin, load_user, read_overlay, write_overlay
    from .profiles import (active_profile_name, capabilities_by_harness, canonical, load_profile,
                           read_profile_overlay, write_profile_overlay)
    agent = res.agent_dir()
    load_user(agent, os.getcwd(), trusted=False)
    caps = load_builtin()
    args = list(argv[1:])
    target_profile: Optional[str] = None
    if "--profile" in args:
        idx = args.index("--profile")
        if idx + 1 >= len(args):
            print("usage: omni toggle --profile <name> <capability> [on|off]")
            return True
        target_profile = canonical(args[idx + 1])
        del args[idx:idx + 2]
    base = load_profile(target_profile or active_profile_name())
    if argv[0] == "toggle":
        if not args or args[0] not in caps or (len(args) > 1 and args[1] not in ("on", "off")):
            print("usage: omni toggle [--profile <name>] <capability> [on|off]\n  capabilities: " + ", ".join(sorted(caps)))
            return True
        cap, eff = caps[args[0]], effective_profile(base, agent)
        plain = effective_profile(base, agent, use_overlay=False)
        state = (lambda prof: cap.is_on(prof) if cap.is_on else cap.id in prof["capabilities"])
        new = (args[1] == "on") if len(args) > 1 else not state(eff)
        if target_profile:
            overlay = read_profile_overlay(agent, target_profile)
            if new == state(plain):
                overlay.pop(cap.id, None)
            else:
                overlay[cap.id] = new
            write_profile_overlay(agent, target_profile, overlay)
            print(f"  ✓ {cap.id}: {'on' if new else 'off'}  (profile '{target_profile}' only)")
        else:
            overlay = read_overlay(agent)
            if new == state(plain):
                overlay.pop(cap.id, None)
            else:
                overlay[cap.id] = new
            write_overlay(agent, overlay)
            print(f"  ✓ {cap.id}: {'on' if new else 'off'}  (applies to every profile; `omni toggle {cap.id}` flips it back)")
        return True
    eff = effective_profile(base, agent)
    if "--by-harness" in args:
        print(f"\n  Capabilities by harness · profile {eff['name']}\n")
        for harness, items in capabilities_by_harness().items():
            print(f"  [{harness}]")
            for item in items:
                cid = item["id"]
                cap = caps[cid]
                on = cap.is_on(eff) if cap.is_on else cid in eff["capabilities"]
                mine = "  (your override)" if cid in eff["_overlay"] else ""
                print(f"    {'●' if on else '○'} {cid:<19} {cap.description}{mine}")
        print("\n  omni toggle [--profile <name>] <id> [on|off]   ·   in a session: /capabilities\n")
        return True
    print(f"\n  Capabilities · profile {eff['name']}\n")
    for cid, cap in sorted(caps.items(), key=lambda kv: (kv[1].group != "feature", kv[0])):
        on = cap.is_on(eff) if cap.is_on else cid in eff["capabilities"]
        mine = "  (your override)" if cid in eff["_overlay"] else ""
        print(f"  {'●' if on else '○'} {cid:<19} {cap.description}{mine}")
    print("\n  omni toggle <id> [on|off]   ·   in a session: /capabilities\n")
    return True


def maybe_launch_pi(argv: Optional[List[str]] = None) -> None:
    import os
    from . import safe_stdio
    safe_stdio()
    if os.environ.get("OMNI_LEGACY") == "1":
        return
    raw = sys.argv[1:] if argv is None else argv
    if profile_command(raw) or capability_command(raw):
        sys.exit(0)
    if raw[:1] == ["gateway"] and (len(raw) == 1 or raw[1] in ("run", "status", "approve")):
        from . import resources as res
        from .gateway import cli as gateway_cli
        hard_exit(gateway_cli(raw[1:], res.agent_dir()))
    if raw[:1] == ["node"] and (len(raw) == 1 or raw[1] in ("serve", "connect", "discover", "list", "add", "remove", "pair", "-h", "--help")):
        from . import resources as res
        from .node_server import cli as node_cli
        hard_exit(node_cli(raw[1:], res.agent_dir()))
    if raw[:1] == ["agent"] and len(raw) > 1 and raw[1] in ("export", "import", "inspect"):
        from . import resources as res
        from .agentfile import cli as agent_cli
        hard_exit(agent_cli(raw[1:], res.agent_dir()))
    if raw[:1] == ["trajectory"] and (len(raw) == 1 or raw[1] in ("export", "list", "prune", "inspect", "-h", "--help")):
        from . import resources as res
        from .trajectory import cli as trajectory_cli
        hard_exit(trajectory_cli(raw[1:], res.agent_dir()))
    if raw == ["update"]:
        from pathlib import Path
        from .batch import update
        hard_exit(update(Path(__file__).resolve().parents[2]))
    if raw[:1] in (["web"], ["ui"], ["batch"]):   # the agent in a browser tab; many prompts without a window
        from pathlib import Path
        from . import resources as res
        from .agent import AgentSession, SessionOptions
        from .modes import HeadlessUI
        from .profiles import active_profile_name, canonical

        def started(profile, model, cwd, ui, mode, no_session):
            plug = Path(__file__).resolve().parents[2] / "plugins" / "pi"
            session = AgentSession(SessionOptions(cwd=cwd or os.getcwd(), model=model, mode=mode, no_session=no_session,
                                                  profile=canonical(profile) if profile else active_profile_name(),
                                                  agent_dir=str(res.agent_dir()),
                                                  omni_plugin_dir=str(plug) if plug.is_dir() else None), ui=ui)
            session.start()
            return session
        if raw[0] in ("web", "ui"):
            from .web import cli as web_cli
            hard_exit(web_cli(raw[1:], lambda profile, model, ui: started(profile, model, None, ui, "interactive", False)))
        from .batch import cli as batch_cli
        hard_exit(batch_cli(raw[1:], lambda profile, model, cwd: started(profile, model, cwd, HeadlessUI(), "print", True)))
    if raw[:2] == ["mcp", "serve"] or raw[:1] == ["acp"]:   # Omni as a server for other agents (MCP) and editors (ACP)
        from pathlib import Path
        from . import resources as res
        from .agent import AgentSession, SessionOptions
        from .profiles import active_profile_name, canonical

        def make_opts(profile=None, model=None, cwd=None, session_path=None):
            plug = Path(__file__).resolve().parents[2] / "plugins" / "pi"
            return SessionOptions(cwd=cwd or os.getcwd(), model=model, mode="rpc", session=session_path,
                                  profile=canonical(profile) if profile else active_profile_name(),
                                  agent_dir=str(res.agent_dir()), omni_plugin_dir=str(plug) if plug.is_dir() else None)

        if raw[0] == "mcp":
            from .mcp_server import cli as mcp_serve_cli
            hard_exit(mcp_serve_cli(raw[1:], lambda profile, model, cwd: make_opts(profile, model, cwd)))

        def make_session(cwd, session_path=None, profile=None, model=None, ui=None):
            session = AgentSession(make_opts(profile, model, cwd, session_path), ui=ui)
            session.start()
            return session
        from .acp_server import cli as acp_cli
        hard_exit(acp_cli(raw[1:], make_session))
    if raw[:1] == ["cron"] or raw[:1] == ["signal"]:
        from . import resources as res
        from .caps.scheduler import cli as cron_cli
        hard_exit(cron_cli(raw[1:] if raw[0] == "cron" else ["signal"] + raw[1:], res.agent_dir()))
    if raw == ["doctor"]:  # the /doctor report without opening the window
        import os
        from . import resources as res
        from .agent import AgentSession, SessionOptions
        from .commands import Commands
        from .modes import HeadlessUI
        from .profiles import active_profile_name
        s = AgentSession(SessionOptions(cwd=os.getcwd(), mode="print", no_session=True, profile=active_profile_name(),
                                        agent_dir=str(res.agent_dir())), ui=HeadlessUI())
        s.start()

        class _Port:
            def notify(self, *_a: object) -> None:
                pass
        print("\n".join(Commands(s, _Port()).doctor_lines()))
        s.shutdown()
        hard_exit(0)
    if raw[:1] in (["serve"], ["attach"]):
        from . import resources as res
        from .opencode_server import cli as opencode_cli
        hard_exit(opencode_cli(raw, res.agent_dir()))
    if raw[:2] in (["opencode", "serve"], ["opencode", "attach"]):
        from . import resources as res
        from .opencode_server import cli as opencode_cli
        hard_exit(opencode_cli(raw[1:], res.agent_dir()))
    if raw[:1] == ["parity"]:
        from .parity import cli as parity_cli
        hard_exit(parity_cli(raw[1:]))
    if raw[:1] in (["plugin"], ["plugins"]):
        from . import resources as res
        from .universal_installer import plugin_cli
        hard_exit(plugin_cli(raw[1:], res.agent_dir()))
    if raw[:1] in (["skill"], ["skills"]):
        from . import resources as res
        from .universal_installer import skill_cli
        hard_exit(skill_cli(raw[1:], res.agent_dir()))
    if raw[:1] == ["bridge"]:
        from . import resources as res
        from .console_bridge import list_active_bridges
        rows = list_active_bridges(res.agent_dir())
        if "--json" in raw:
            print(json.dumps(rows, indent=2))
        elif not rows:
            print("No active console bridges. Run `/web` or `/bridge start` inside a session.")
        else:
            for r in rows:
                print(f"  pid={r.get('pid')} profile={r.get('profile')} url={r.get('url')}")
        hard_exit(0)
    if raw[:1] == ["import"]:
        from . import resources as res
        from .importers import cli as import_cli
        hard_exit(import_cli(raw[1:], res.agent_dir()))
    if raw[:1] == ["usage"]:
        from . import resources as res
        from .usage import cli as usage_cli
        hard_exit(usage_cli(raw[1:], res.agent_dir()))
    if raw[:1] in (["eval"], ["evolve"]) and len(raw) > 1:
        from . import resources as res
        if raw[0] == "eval":
            from .evals import cli as eval_cli
            hard_exit(eval_cli(raw[1:], res.agent_dir()))
        from .evolve import cli as evolve_cli
        hard_exit(evolve_cli(raw[1:], res.agent_dir()))
    from .subcommands import run as run_sub
    sub = raw[1:] if raw[:1] == ["pi"] else raw
    rc = run_sub(sub)
    if rc is not None:
        sys.exit(rc)
    if raw and raw[0] in ("legacy", "--legacy"):
        sys.argv = [sys.argv[0]] + raw[1:]  # hand the rest to the legacy CLI
        os.environ["OMNI_LEGACY"] = "1"
        return
    args = core_argv(raw)
    if args is None:
        return
    from .cli import main
    hard_exit(main(args))


def hard_exit(code: int) -> None:
    """Leave now. A normal interpreter exit joins every worker thread first (the extension host's dispatch pool,
    plugin event loops), which added ~5 s after the answer was already printed. Session files are written
    synchronously, so nothing is lost by skipping that."""
    import os
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(int(code or 0))
