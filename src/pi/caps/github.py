"""`github`: pull requests, issues, CI runs, code search, file read, PR workflows and optional GitLab MRs via `gh`/`glab`.

Supports read actions (`pr_list`, `pr_view`, `pr_diff`, `pr_checks`, `issue_list`, `issue_view`, `run_list`,
`run_view`, `run_watch`, `repo_view`, `file_read`, `search_issues`, `search_prs`, `search_code`,
`search_commits`, `search_repos`), PR write actions (`pr_create`, `pr_checkout`, `pr_push`), and optional
GitLab MR actions (`mr_list`, `mr_view`, `mr_diff`, `mr_create`) with TTL response caching and write invalidation.
`OMNI_GH` / `OMNI_GLAB` / `OMNI_GIT` override the CLI binaries.
"""
from __future__ import annotations

import base64
import json
import os
import shlex
import shutil
import subprocess
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from ..tools.base import ToolDef, ToolError, check_abort, text_result
from . import Capability

MAX_OUTPUT = 24_000
DEFAULT_CACHE_TTL = 60.0
INSTALL = "the GitHub CLI is not installed (https://cli.github.com), or set OMNI_GH"
GLAB_INSTALL = "the GitLab CLI (`glab`) is not installed, or set OMNI_GLAB"

READ_ACTIONS = {
    "pr_list", "pr_view", "pr_diff", "pr_checks", "issue_list", "issue_view",
    "run_list", "run_view", "run_watch", "repo_view", "file_read",
    "search_issues", "search_prs", "search_code", "search_commits", "search_repos",
    "mr_list", "mr_view", "mr_diff",
}
WRITE_ACTIONS = {"pr_create", "pr_checkout", "pr_push", "mr_create"}
GITLAB_ACTIONS = {"mr_list", "mr_view", "mr_diff", "mr_create"}
ALL_ACTIONS = [
    "pr_list", "pr_view", "pr_diff", "pr_checks", "pr_create", "pr_checkout", "pr_push",
    "issue_list", "issue_view", "run_list", "run_view", "run_watch", "repo_view", "file_read",
    "search_issues", "search_prs", "search_code", "search_commits", "search_repos",
    "mr_list", "mr_view", "mr_diff", "mr_create",
]

_CACHE_LOCK = threading.Lock()
_CACHE: Dict[Tuple[Any, ...], Tuple[float, str, Dict[str, Any]]] = {}


def clear_cache(cwd: Optional[str] = None) -> int:
    """Clear cached GitHub/GitLab responses (all entries, or entries for `cwd`)."""
    with _CACHE_LOCK:
        if cwd is None:
            n = len(_CACHE)
            _CACHE.clear()
            return n
        keys = [k for k in _CACHE if k[0] == cwd]
        for k in keys:
            del _CACHE[k]
        return len(keys)


def _cache_ttl(p: Dict[str, Any]) -> float:
    if p.get("no_cache"):
        return 0.0
    raw = p.get("cache_ttl") if p.get("cache_ttl") is not None else os.environ.get("OMNI_GITHUB_CACHE_TTL", DEFAULT_CACHE_TTL)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return DEFAULT_CACHE_TTL


def _cache_key(cwd: str, provider: str, action: str, args: List[str], cmd: List[str]) -> Tuple[Any, ...]:
    return (cwd, provider, action, tuple(args), tuple(cmd))


def _which_override(env_var: str, bin_name: str) -> Optional[List[str]]:
    custom = os.environ.get(env_var)
    if custom:
        return [t.strip('"') for t in shlex.split(custom, posix=os.name != "nt")]
    found = shutil.which(bin_name)
    return [found] if found else None


def gh() -> Optional[List[str]]:
    return _which_override("OMNI_GH", "gh")


def glab() -> Optional[List[str]]:
    return _which_override("OMNI_GLAB", "glab")


def _git() -> Optional[List[str]]:
    return _which_override("OMNI_GIT", "git")


def build(action: str, p: Dict[str, Any]) -> List[str]:
    n = str(p.get("number") or "").strip()
    limit = str(max(1, min(int(p.get("limit") or 20), 100)))
    need = lambda: n if n else (_ for _ in ()).throw(ToolError(f"number is required for {action}"))  # noqa: E731
    need_str = lambda k: str(p.get(k) or "").strip() or (_ for _ in ()).throw(ToolError(f"{k} is required for {action}"))  # noqa: E731
    state = str(p.get("state") or "open")

    def _file_read_args() -> List[str]:
        fpath = need_str("path").lstrip("/")
        repo = str(p.get("repo") or "").strip()
        prefix = f"repos/{repo}" if repo else "repos/:owner/:repo"
        endpoint = f"{prefix}/contents/{urllib.parse.quote(fpath, safe='/')}"
        if p.get("ref"):
            endpoint += "?" + urllib.parse.urlencode({"ref": str(p["ref"])})
        return ["api", endpoint]

    def _pr_create_args() -> List[str]:
        args = ["pr", "create", "--title", need_str("title")]
        if p.get("body") is not None:
            args += ["--body", str(p["body"])]
        if p.get("base"):
            args += ["--base", str(p["base"])]
        if p.get("head"):
            args += ["--head", str(p["head"])]
        if p.get("draft"):
            args.append("--draft")
        return args

    def _pr_checkout_args() -> List[str]:
        args = ["pr", "checkout", need()]
        if p.get("branch"):
            args += ["--branch", str(p["branch"])]
        return args

    def _search_args(sub: str) -> List[str]:
        args = ["search", sub, need_str("query"), "--limit", limit]
        if p.get("repo"):
            args += ["--repo", str(p["repo"])]
        if sub == "prs" and p.get("state"):
            args += ["--state", str(p["state"])]
        if sub == "code" and p.get("language"):
            args += ["--language", str(p["language"])]
        if sub == "commits" and p.get("author"):
            args += ["--author", str(p["author"])]
        return args

    def _mr_create_args() -> List[str]:
        args = ["mr", "create", "--title", need_str("title")]
        body = p.get("body") if p.get("body") is not None else p.get("description")
        if body is not None:
            args += ["--description", str(body)]
        if p.get("base"):
            args += ["--target-branch", str(p["base"])]
        if p.get("head"):
            args += ["--source-branch", str(p["head"])]
        if p.get("draft"):
            args.append("--draft")
        args.append("--yes")
        return args

    table = {
        "pr_list": lambda: ["pr", "list", "--limit", limit, "--state", state],
        "pr_view": lambda: ["pr", "view", need(), "--comments"],
        "pr_diff": lambda: ["pr", "diff", need()],
        "pr_checks": lambda: ["pr", "checks", need()],
        "pr_create": _pr_create_args,
        "pr_checkout": _pr_checkout_args,
        "issue_list": lambda: ["issue", "list", "--limit", limit, "--state", state],
        "issue_view": lambda: ["issue", "view", need(), "--comments"],
        "run_list": lambda: ["run", "list", "--limit", limit],
        "run_view": lambda: ["run", "view", need(), "--log-failed"] if p.get("failed_log") else ["run", "view", need()],
        "run_watch": lambda: ["run", "watch", need()] + (["--exit-status"] if p.get("exit_status") else []),
        "repo_view": lambda: ["repo", "view"],
        "file_read": _file_read_args,
        "search_issues": lambda: ["search", "issues", str(p.get("query") or "") or (_ for _ in ()).throw(ToolError("query is required")),
                                  "--limit", limit],
        "search_prs": lambda: _search_args("prs"),
        "search_code": lambda: _search_args("code"),
        "search_commits": lambda: _search_args("commits"),
        "search_repos": lambda: _search_args("repos"),
        "mr_list": lambda: ["mr", "list", "--per-page", limit, "--state", state],
        "mr_view": lambda: ["mr", "view", need(), "--comments"],
        "mr_diff": lambda: ["mr", "diff", need()],
        "mr_create": _mr_create_args,
    }
    if action not in table:
        raise ToolError("action must be one of: " + ", ".join(ALL_ACTIONS))
    args = table[action]()
    no_repo_flag = ("search_issues", "search_prs", "search_code", "search_commits", "search_repos", "file_read")
    if p.get("repo") and action not in no_repo_flag:
        args += ["--repo", str(p["repo"])]
    return args


def _decode_file_read(out: str) -> str:
    try:
        data = json.loads(out)
    except ValueError:
        return out
    if isinstance(data, dict) and isinstance(data.get("content"), str) and data.get("encoding") == "base64":
        try:
            return base64.b64decode(data["content"]).decode("utf-8", "replace")
        except Exception:
            return out
    return out


def _tools(session: Any) -> Dict[str, ToolDef]:
    def execute(_id, p, signal=None, on_update=None, ctx=None):
        check_abort(signal)
        action = str(p.get("action") or "").strip()
        if action not in ALL_ACTIONS:
            raise ToolError("action must be one of: " + ", ".join(ALL_ACTIONS))

        cwd = getattr(ctx, "cwd", None) or session.cwd

        if action == "pr_push":
            git_cmd = _git()
            if git_cmd is None:
                raise ToolError("git executable not found on PATH")
            remote = str(p.get("remote") or "origin").strip()
            branch = str(p.get("branch") or "HEAD").strip()
            push_args = ["push"]
            if p.get("set_upstream", True):
                push_args.append("-u")
            if p.get("force"):
                push_args.append("--force-with-lease")
            push_args += [remote, branch]
            try:
                r = subprocess.run(git_cmd + push_args, cwd=cwd, capture_output=True, text=True, timeout=60,
                                   encoding="utf-8", errors="replace")
            except subprocess.TimeoutExpired:
                raise ToolError("git push timed out after 60 seconds") from None
            out = ((r.stdout or "") + ("\n" + r.stderr if r.stderr else "")).strip()
            if r.returncode != 0:
                raise ToolError((out or f"git exited with {r.returncode}")[:1500])
            clear_cache(cwd)
            return text_result(out or f"Pushed {branch} to {remote}.", {"command": "git " + " ".join(push_args), "cached": False})

        provider = str(p.get("provider") or ("gitlab" if action in GITLAB_ACTIONS else "github")).lower()
        if provider == "gitlab" or action in GITLAB_ACTIONS:
            cmd = glab()
            if cmd is None:
                raise ToolError(GLAB_INSTALL)
            cli_name = "glab"
        else:
            cmd = gh()
            if cmd is None:
                raise ToolError(INSTALL)
            cli_name = "gh"

        args = build(action, p)
        ttl = _cache_ttl(p) if action in READ_ACTIONS else 0.0
        ckey = _cache_key(cwd, provider, action, args, cmd)
        if ttl > 0:
            with _CACHE_LOCK:
                hit = _CACHE.get(ckey)
                if hit is not None and (time.time() - hit[0]) < ttl:
                    return text_result(hit[1], {**hit[2], "cached": True})

        env = dict(os.environ, GH_PAGER="", GLAB_PAGER="", NO_COLOR="1", GH_PROMPT_DISABLED="1")
        try:
            r = subprocess.run(cmd + args, cwd=cwd, capture_output=True, text=True, timeout=60,
                               encoding="utf-8", errors="replace", env=env)
        except subprocess.TimeoutExpired:
            raise ToolError(f"{cli_name} timed out after 60 seconds") from None
        out = (r.stdout or "").strip()
        if r.returncode != 0 and not (args[:2] == ["pr", "checks"] and out):  # `pr checks` exits non-zero when a check failed
            raise ToolError((r.stderr or out or f"{cli_name} exited with {r.returncode}").strip()[:1500])
        if action == "file_read" and out:
            out = _decode_file_read(out)
        if len(out) > MAX_OUTPUT:
            out = out[:MAX_OUTPUT] + f"\n[{len(out) - MAX_OUTPUT} more characters; narrow the request]"
        result_text = out or "(nothing to show)"
        details = {"command": f"{cli_name} " + " ".join(args), "provider": provider, "cached": False}
        if action in WRITE_ACTIONS:
            clear_cache(cwd)
        elif ttl > 0:
            with _CACHE_LOCK:
                _CACHE[ckey] = (time.time(), result_text, {"command": details["command"], "provider": provider})
        return text_result(result_text, details)

    return {"github": ToolDef(
        name="github", label="GitHub",
        description="Interact with GitHub (`gh`) and optionally GitLab (`glab`): pr_list, pr_view(number), pr_diff(number), "
                    "pr_checks(number), pr_create(title, body?, base?, head?, draft?), pr_checkout(number, branch?), "
                    "pr_push(remote?, branch?), issue_list, issue_view(number), run_list, run_view(number, failed_log?), "
                    "run_watch(number), repo_view, file_read(path, ref?, repo?), search_issues(query), search_prs(query), "
                    "search_code(query), search_commits(query), search_repos(query), and GitLab mr_list / mr_view / mr_diff / mr_create.",
        parameters={"type": "object", "properties": {
            "action": {"type": "string", "enum": ALL_ACTIONS},
            "provider": {"type": "string", "enum": ["github", "gitlab"]},
            "number": {"type": "string"},
            "state": {"type": "string", "enum": ["open", "closed", "merged", "all"]},
            "limit": {"type": "integer"},
            "query": {"type": "string"},
            "repo": {"type": "string", "description": "owner/name (optional)"},
            "path": {"type": "string"},
            "ref": {"type": "string"},
            "title": {"type": "string"},
            "body": {"type": "string"},
            "description": {"type": "string"},
            "base": {"type": "string"},
            "head": {"type": "string"},
            "branch": {"type": "string"},
            "remote": {"type": "string"},
            "draft": {"type": "boolean"},
            "force": {"type": "boolean"},
            "language": {"type": "string"},
            "author": {"type": "string"},
            "failed_log": {"type": "boolean"},
            "exit_status": {"type": "boolean"},
            "no_cache": {"type": "boolean"},
        }, "required": ["action"]},
        execute=execute, prompt_snippet="Read and manage GitHub PRs, issues, CI runs, code search, and GitLab MRs", read_only=True)}


CAPABILITIES = [Capability("github", "GitHub", "Pull requests, issues, CI runs, file reads, searches and GitLab MRs through gh/glab.",
                           "Oh My Pi github tool", tools=_tools, available=lambda s: None if gh() else INSTALL)]
