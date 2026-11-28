"""Offline tests for universal multi-harness plugin/skill installer, bundled generator skills,
Claude Code 11-hook/command parity, repo-map, auto-verify, and git worktree isolation.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402
from src.pi import packages, resources, universal_installer as univ  # noqa: E402
from src.pi.caps import hooks as hooks_cap  # noqa: E402
from src.pi.caps.claude_compat import expand_claude_command  # noqa: E402
from src.pi.caps.repo_map import build_repo_map  # noqa: E402
from src.pi.caps.worktree import create_worktree, list_worktrees, remove_worktree  # noqa: E402


class TestUniversalInstaller(CapCase):
    def test_detect_and_install_claude_plugin_and_marketplace(self):
        # 1. Standalone Claude plugin with commands, agents, skills, hooks, .mcp.json (${CLAUDE_PLUGIN_ROOT})
        plug = self.dir / "src-claude-plug"
        (plug / ".claude-plugin").mkdir(parents=True)
        (plug / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "cc-helper", "version": "1.2.0", "description": "Test CC plugin"}),
            encoding="utf-8",
        )
        (plug / "commands").mkdir()
        (plug / "commands" / "hello.md").write_text("---\ndescription: Say hi\n---\nGreet $1!\n", encoding="utf-8")
        (plug / "agents").mkdir()
        (plug / "agents" / "auditor.md").write_text("---\nname: auditor\ndescription: Audit files\n---\nAudit only.", encoding="utf-8")
        (plug / "skills" / "cc-skill").mkdir(parents=True)
        (plug / "skills" / "cc-skill" / "SKILL.md").write_text("---\nname: cc-skill\ndescription: CC skill.\n---\nBody.", encoding="utf-8")
        (plug / "hooks").mkdir()
        (plug / "hooks" / "hooks.json").write_text(
            json.dumps({"hooks": {"PreToolUse": [{"matcher": "bash", "hooks": [{"type": "command", "command": "echo ${CLAUDE_PLUGIN_ROOT}"}]}]}}),
            encoding="utf-8",
        )
        (plug / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"cc-srv": {"command": "python", "args": ["${CLAUDE_PLUGIN_ROOT}/srv.py"]}}}),
            encoding="utf-8",
        )

        self.assertEqual(univ.detect_package_kind(plug), "claude-plugin")
        res = univ.install_universal(str(plug), self.agent, str(self.dir))
        self.assertEqual(res["kind"], "claude-plugin")
        self.assertEqual(res["name"], "cc-helper")
        self.assertEqual(res["counts"]["skills"], 1)
        self.assertEqual(res["counts"]["mcp"], 1)

        s = self.session(capabilities=["claude-compat", "hooks", "task"], no_mcp=True)
        try:
            self.assertIn("cc-skill", [k.name for k in s.skills])
            self.assertIn("hello", [t.name for t in s.templates])
            mcp_files = s.caps.collect("mcp_files")
            parsed_mcps = [json.loads(Path(f).read_text(encoding="utf-8")) for f in mcp_files]
            expected_root = str((self.agent / "plugins" / "cc-helper").resolve())
            self.assertTrue(
                any(expected_root in json.dumps(d) or expected_root.replace("\\", "/") in json.dumps(d).replace("\\\\", "/")
                    for d in parsed_mcps)
            )
        finally:
            s.shutdown()

        # 2. Claude marketplace + plugin@marketplace install
        mkt = self.dir / "src-mkt"
        (mkt / ".claude-plugin").mkdir(parents=True)
        (mkt / "plugins" / "mplug" / ".claude-plugin").mkdir(parents=True)
        (mkt / "plugins" / "mplug" / ".claude-plugin" / "plugin.json").write_text('{"name":"mplug"}', encoding="utf-8")
        (mkt / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"name": "demo-mkt", "plugins": [{"name": "mplug", "source": "plugins/mplug", "description": "M"}]}),
            encoding="utf-8",
        )
        self.assertEqual(univ.detect_package_kind(mkt), "claude-marketplace")
        mr = univ.install_universal(str(mkt), self.agent, str(self.dir))
        self.assertEqual(mr["available_plugins"], ["mplug"])
        pr = univ.install_universal("mplug@demo-mkt", self.agent, str(self.dir))
        self.assertEqual(pr["kind"], "claude-marketplace")
        self.assertEqual(pr["installed_plugins"][0]["name"], "mplug")

    def test_detect_and_install_opencode_openclaw_hermes_and_skills(self):
        # OpenCode JS plugin
        oc_dir = self.dir / "src-oc"
        oc_dir.mkdir()
        (oc_dir / "index.ts").write_text(
            'import type { Plugin } from "@opencode-ai/plugin";\nexport default async function () { return { "tool.execute.before": async () => {} }; }\n',
            encoding="utf-8",
        )
        (oc_dir / "skills" / "oc-sub-skill").mkdir(parents=True)
        (oc_dir / "skills" / "oc-sub-skill" / "SKILL.md").write_text("---\nname: oc-sub-skill\ndescription: OC sub skill\n---\nHi.", encoding="utf-8")
        self.assertEqual(univ.detect_package_kind(oc_dir), "opencode-plugin")
        r_oc = univ.install_universal(str(oc_dir), self.agent, str(self.dir))
        self.assertEqual(r_oc["kind"], "opencode-plugin")
        self.assertTrue((self.agent / "opencode-plugins.json").is_file())
        self.assertIn("oc-sub-skill", r_oc["skills"])

        # OpenClaw plugin
        claw = self.dir / "src-claw"
        claw.mkdir()
        (claw / "openclaw.plugin.json").write_text(json.dumps({"id": "claw-test", "name": "Claw Test"}), encoding="utf-8")
        (claw / "index.js").write_text("export default function() {}", encoding="utf-8")
        self.assertEqual(univ.detect_package_kind(claw), "openclaw-plugin")
        r_claw = univ.install_universal(str(claw), self.agent, str(self.dir))
        self.assertEqual(r_claw["kind"], "openclaw-plugin")
        self.assertTrue(Path(r_claw["path"]).is_dir())

        # Hermes plugin
        hdir = self.dir / "src-hermes"
        hdir.mkdir()
        (hdir / "plugin.yaml").write_text("name: hermes-demo\nversion: 0.1.0\n", encoding="utf-8")
        (hdir / "__init__.py").write_text("def register(ctx): pass\n", encoding="utf-8")
        self.assertEqual(univ.detect_package_kind(hdir), "hermes-plugin")
        r_h = univ.install_universal(str(hdir), self.agent, str(self.dir))
        self.assertEqual(r_h["kind"], "hermes-plugin")
        self.assertTrue(Path(r_h["path"]).is_dir())

        # Multi-skill folder via packages.cli auto-routing
        srepo = self.dir / "skills-pack"
        (srepo / "skills" / "alpha-pack").mkdir(parents=True)
        (srepo / "skills" / "alpha-pack" / "SKILL.md").write_text("---\nname: alpha-pack\ndescription: Alpha helper\n---\nRun.", encoding="utf-8")
        self.assertEqual(univ.detect_package_kind(srepo), "skill")
        rc = packages.cli(["install", str(srepo)], self.agent, str(self.dir))
        self.assertEqual(rc, 0)
        self.assertTrue((self.agent / "skills" / "alpha-pack" / "SKILL.md").is_file())

        inv = univ.list_installed_universal(self.agent, str(self.dir))
        self.assertEqual(len(inv["openclaw_plugins"]), 1)
        self.assertEqual(len(inv["hermes_plugins"]), 1)
        self.assertEqual(len(inv["opencode_plugins"]), 1)
        self.assertTrue(univ.remove_universal("alpha-pack", self.agent, str(self.dir), kind="skill")["ok"])


class TestBundledGeneratorSkills(CapCase):
    def test_bundled_skills_validate_and_scaffold(self):
        sg_dir = ROOT / "skills" / "skill-generator"
        mg_dir = ROOT / "skills" / "mcp-generator"
        val_script = sg_dir / "scripts" / "validate_skill.py"
        init_script = sg_dir / "scripts" / "init_skill.py"
        mcp_script = mg_dir / "scripts" / "scaffold_mcp.py"

        for target in (sg_dir, mg_dir):
            proc = subprocess.run([sys.executable, str(val_script), str(target), "--json"], capture_output=True, text=True, check=True)
            rep = json.loads(proc.stdout)
            self.assertTrue(rep["ok"], rep)

        # Scaffold a new skill into temp dir and validate it
        tmp_skills = self.dir / "gen-skills"
        subprocess.run(
            [sys.executable, str(init_script), "--name", "demo-gen", "--description", "Demo generated skill.",
             "--dir", str(tmp_skills), "--with-scripts", "--with-references"],
            check=True, capture_output=True, text=True,
        )
        proc2 = subprocess.run([sys.executable, str(val_script), str(tmp_skills / "demo-gen"), "--json"], capture_output=True, text=True, check=True)
        self.assertTrue(json.loads(proc2.stdout)["ok"])

        # Scaffold Python stdlib MCP server & execute its generated JSON-RPC test
        tmp_mcp = self.dir / "demo-mcp"
        subprocess.run(
            [sys.executable, str(mcp_script), "--name", "demo-srv", "--dir", str(tmp_mcp),
             "--lang", "python-stdlib", "--tools", "echo_query,list_items"],
            check=True, capture_output=True, text=True,
        )
        subprocess.run([sys.executable, str(tmp_mcp / "test_server.py")], check=True, capture_output=True, text=True)

        # Bundled skills reach `coder` profile via bundled_skills=True, while `core` stays untouched
        coder = self.session(profile="coder")
        core = self.session(profile="core")
        try:
            coder_names = {k.name for k in coder.skills}
            core_names = {k.name for k in core.skills}
            self.assertTrue({"skill-generator", "mcp-generator"} <= coder_names)
            self.assertNotIn("skill-generator", core_names)
            self.assertNotIn("mcp-generator", core_names)
        finally:
            coder.shutdown()
            core.shutdown()


class TestNewHarnessCapabilities(CapCase):
    def test_claude_11_hooks_and_inline_command(self):
        self.assertEqual(len(hooks_cap.EVENTS), 11)
        log_file = self.dir / "hooks.log"
        py_rec = f'"{sys.executable}" -c "import sys,json;p=json.load(sys.stdin);open(r\'{log_file}\',\'a\').write(p[\'hook_event_name\']+\'\\n\')"'
        py_block = f'"{sys.executable}" -c "import sys;sys.exit(2)"'
        (self.agent / "hooks.json").write_text(
            json.dumps({
                "hooks": {
                    "PostToolUseFailure": [{"hooks": [{"type": "command", "command": py_rec}]}],
                    "PreCompact": [{"hooks": [{"type": "command", "command": py_block}]}],
                    "SessionEnd": [{"hooks": [{"type": "command", "command": py_rec}]}],
                }
            }),
            encoding="utf-8",
        )
        s = self.session(capabilities=["hooks"], approve=True)
        try:
            s.caps.after_tool("bash", {"command": "x"}, {"content": [{"type": "text", "text": "err"}], "isError": True})
            self.assertEqual(hooks_cap._on_compact(s, {}), {"cancel": True})
            expanded = expand_claude_command("Ver: !`echo hi-inline`", s, {"allowed-tools": "Read, Grep"})
            self.assertIn("hi-inline", expanded)
            self.assertIn("allowed-tools: Read, Grep", expanded)
        finally:
            s.shutdown()
        recorded = log_file.read_text(encoding="utf-8").splitlines()
        self.assertIn("PostToolUseFailure", recorded)
        self.assertIn("SessionEnd", recorded)

    def test_repo_map_auto_verify_and_worktree(self):
        (self.dir / "mod.py").write_text("class AlphaWidget:\n    def render(self):\n        return 1\n", encoding="utf-8")
        rmap = build_repo_map(str(self.dir), max_tokens=500)
        self.assertIn("AlphaWidget", rmap)

        s = self.session(capabilities=["repo-map", "auto-verify"])
        try:
            r = self.call(s, "repo_map", {"query": "Alpha"})
            self.assertIn("AlphaWidget", self.text(r))
            # auto-verify post-edit hook
            fail_cmd = f'"{sys.executable}" -c "import sys;sys.exit(1)"'
            s._auto_verify_state = {"enabled": True, "commands": [fail_cmd], "timeout": 10.0}
            res = s.caps.after_tool("edit", {"path": "mod.py"}, {"content": [{"type": "text", "text": "ok"}], "isError": False})
            self.assertIn("auto-verify FAILED", res["content"][-1]["text"])
        finally:
            s.shutdown()

        # Git worktree create/list/remove
        subprocess.run(["git", "init"], cwd=str(self.dir), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(self.dir), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.dir), check=True, capture_output=True)
        (self.dir / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(self.dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(self.dir), check=True, capture_output=True)

        wt = create_worktree(self.agent, str(self.dir), name="iso-1")
        self.assertTrue(Path(wt["path"]).is_dir())
        self.assertTrue(any(Path(r["worktree"]).resolve() == Path(wt["path"]).resolve() for r in list_worktrees(str(self.dir))))
        remove_worktree(self.agent, str(self.dir), "iso-1")
        self.assertFalse(Path(wt["path"]).exists())


if __name__ == "__main__":
    unittest.main()
