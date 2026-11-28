"""Tests for the `snapcompact` capability (src/pi/caps/snapcompact.py).

Offline, stdlib unittest, using the `faux` provider.
"""
import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_pi_runtime import PiTestCase  # noqa: E402
from src.pi import caps as capmod  # noqa: E402
from src.pi.ai import Faux  # noqa: E402
from src.pi.caps import snapcompact as sc  # noqa: E402
from src.pi.commands import Commands  # noqa: E402
from src.pi.profiles import list_profiles  # noqa: E402


class _NullPort:
    def __init__(self):
        self.notes = []

    def notify(self, text, level="info"):
        self.notes.append((level, text))

    def reset_transcript(self):
        pass


class SnapcompactTestCase(PiTestCase):
    def setUp(self):
        super().setUp()
        self.agent = Path(tempfile.mkdtemp(prefix="omni-snap-agent-"))

    def session(self, **kw):
        kw.setdefault("agent_dir", str(self.agent))
        return super().session(**kw)

    def _run_tool_and_edit_turns(self, s):
        """Drive a session with read, edit, write, bash tool calls across multiple turns."""
        Faux.queue = [
            {"thinking": "check a.txt and src/m.py first", "tools": [
                {"tool": "read", "args": {"path": "a.txt"}},
                {"tool": "read", "args": {"path": "src/m.py"}},
            ]},
            {"text": "Read both files; updating src/m.py and adding src/new.py now.", "tools": [
                {"tool": "edit", "args": {"path": "src/m.py", "edits": [{"oldText": "return 1", "newText": "return 42"}]}},
                {"tool": "write", "args": {"path": "src/new.py", "content": "VALUE = 42\n"}},
            ]},
            {"text": "Running a verification command.", "tool": "bash", "args": {"command": "echo verify-ok"}},
            {"text": "All edits verified."},
        ]
        s.prompt("Update src/m.py to return 42 and add src/new.py")
        Faux.queue = [{"text": "Ready for the next step."}]
        s.prompt("Keep this recent turn after compaction")


class TestSnapcompactCapability(SnapcompactTestCase):
    def test_registered_off_by_default_and_zero_cost(self):
        builtins = capmod.load_builtin()
        self.assertIn("snapcompact", builtins)
        for p in list_profiles():
            self.assertNotIn("snapcompact", p["capabilities"], p["name"])

        s = self.session(profile="core", capabilities=["snapcompact"])
        rows = {r["id"]: r for r in s.caps.rows()}
        self.assertTrue(rows["snapcompact"]["on"])
        self.assertEqual(rows["snapcompact"]["tokens"], 0)
        self.assertEqual(rows["snapcompact"]["tools"], [])

    def test_capability_off_uses_plain_llm_compaction(self):
        s = self.session(profile="core", capabilities=[])
        self._run_tool_and_edit_turns(s)
        req_before = len(Faux.requests)

        Faux.queue = [{"text": "## Goal\nPlain LLM summary for test"}]
        s.settings.data["compaction"]["keepRecentTokens"] = 1
        entry = s.compact()

        self.assertIsNotNone(entry)
        self.assertEqual(len(Faux.requests), req_before + 1)
        self.assertEqual(entry["summary"], "## Goal\nPlain LLM summary for test")
        self.assertFalse(entry.get("fromHook", False))
        self.assertNotIn("preserveData", entry.get("details") or {})
        self.assertEqual(entry["details"]["readFiles"], ["a.txt", "src/m.py"])
        self.assertEqual(entry["details"]["modifiedFiles"], ["src/m.py", "src/new.py"])

    def test_capability_on_compacts_locally_and_preserves_history_and_files(self):
        s = self.session(profile="core", capabilities=["snapcompact"])
        self._run_tool_and_edit_turns(s)
        req_before = len(Faux.requests)

        s.settings.data["compaction"]["keepRecentTokens"] = 1
        entry = s.compact()

        self.assertIsNotNone(entry)
        # Snapcompact is local & deterministic: zero LLM calls.
        self.assertEqual(len(Faux.requests), req_before)
        self.assertTrue(entry.get("fromHook"))

        summary = entry["summary"]
        self.assertIn("Resume prior conversation.", summary)
        self.assertIn("FILES\n===================", summary)
        self.assertIn("HISTORY\n===================", summary)
        # Grouped file list marks Read vs RW vs Write accurately.
        self.assertIn("a.txt (Read)", summary)
        self.assertIn("# src/", summary)
        self.assertIn("m.py (RW)", summary)
        self.assertIn("new.py (Write)", summary)

        details = entry["details"]
        self.assertEqual(details["readFiles"], ["a.txt"])
        self.assertEqual(details["modifiedFiles"], ["src/m.py", "src/new.py"])
        archive = sc.get_preserved_archive(details.get("preserveData"))
        self.assertIsNotNone(archive)

        # Follow-up prompt sends reconstructed snapcompact transcript to the LLM.
        Faux.queue = [{"text": "continued"}]
        s.prompt("what did we change?")
        sent = Faux.requests[-1]["messages"]
        compacted_msg = sent[0]
        self.assertEqual(compacted_msg["role"], "user")
        compacted_text = "".join(b["text"] for b in compacted_msg["content"] if b["type"] == "text")

        self.assertIn("¶user:Update src/m.py to return 42", compacted_text)
        self.assertIn("¶think:check a.txt and src/m.py first", compacted_text)
        self.assertIn("¶ai:All edits verified.", compacted_text)
        self.assertIn("¶call:edit(", compacted_text)
        # Consecutive `¶call:` blocks omit the repeated prefix.
        self.assertIn('\nwrite(path="src/new.py"', compacted_text)
        self.assertIn("verify-ok", compacted_text)
        self.assertIn("<out>", compacted_text)
        # Kept recent turn stays live after the compacted summary message.
        later_texts = " ".join(
            b.get("text", "") if isinstance(b, dict) else str(b)
            for m in sent[1:]
            for b in (m["content"] if isinstance(m["content"], list) else [m["content"]])
        )
        self.assertIn("Keep this recent turn after compaction", later_texts)

    def test_slash_compact_and_auto_compaction_use_snapcompact(self):
        # 1) Manual /compact command
        s = self.session(profile="core", capabilities=["snapcompact"])
        self._run_tool_and_edit_turns(s)
        s.settings.data["compaction"]["keepRecentTokens"] = 1
        req_before = len(Faux.requests)
        port = _NullPort()
        Commands(s, port).cmd_compact("")
        self.assertEqual(len(Faux.requests), req_before)
        compactions = [e for e in s.sessions.entries if e["type"] == "compaction"]
        self.assertEqual(len(compactions), 1)
        self.assertIsNotNone(sc.get_preserved_archive(compactions[0]["details"].get("preserveData")))

        # 2) Automatic threshold compaction during prompt()
        s2 = self.session(profile="core", capabilities=["snapcompact"])
        s2.settings.data["compaction"] = {"enabled": True, "keepRecentTokens": 1, "reserveTokens": 127_990}
        Faux.queue = [{"tool": "read", "args": {"path": "a.txt"}}, {"text": "read it"}]
        s2.prompt("first turn to archive")
        req_after_turn1 = len(Faux.requests)
        Faux.queue = [{"text": "second turn answer"}]
        s2.prompt("second turn triggers threshold")
        # Only the 1 turn request ran; auto-compaction made no LLM call.
        self.assertEqual(len(Faux.requests), req_after_turn1 + 1)
        auto_compactions = [e for e in s2.sessions.entries if e["type"] == "compaction"]
        self.assertGreaterEqual(len(auto_compactions), 1)
        self.assertIsNotNone(sc.get_preserved_archive(auto_compactions[-1]["details"].get("preserveData")))

    def test_recompaction_preserves_prior_archive_and_cumulative_files(self):
        s = self.session(profile="core", capabilities=["snapcompact"])
        self._run_tool_and_edit_turns(s)
        s.settings.data["compaction"]["keepRecentTokens"] = 1
        e1 = s.compact()
        self.assertIsNotNone(e1)

        # Do another turn touching a new file, then compact a second time.
        Faux.queue = [
            {"tool": "write", "args": {"path": "docs/notes.md", "content": "note\n"}},
            {"text": "wrote notes"},
        ]
        s.prompt("Write docs/notes.md")
        Faux.queue = [{"text": "latest kept turn"}]
        s.prompt("stay in tail")

        e2 = s.compact()
        self.assertIsNotNone(e2)
        # Cumulative file ops from compaction 1 + compaction 2.
        self.assertEqual(e2["details"]["readFiles"], ["a.txt"])
        self.assertEqual(e2["details"]["modifiedFiles"], ["docs/notes.md", "src/m.py", "src/new.py"])
        self.assertIn("notes.md (Write)", e2["summary"])
        self.assertIn("m.py (RW)", e2["summary"])

        # Reconstructed context still contains the earliest turn from compaction 1 AND the new turn.
        llm = s.llm_context()["messages"]
        compacted_text = "".join(b["text"] for b in llm[0]["content"] if b["type"] == "text")
        self.assertIn("Update src/m.py to return 42", compacted_text)
        self.assertIn("Write docs/notes.md", compacted_text)

    def test_png_frames_foveation_and_non_vision_fallback(self):
        s = self.session(profile="core", capabilities=["snapcompact"])
        # Small frame_size so a few KB of transcript produces verbatim edges + imaged PNG middle + foveation.
        s.profile["snapcompact"] = {"frame_size": 160, "max_frames": 4}
        big_payload = " ".join(f"token{i:04d}" for i in range(450))
        Faux.queue = [
            {"text": f"HEAD_MARKER {big_payload} TAIL_MARKER"},
        ]
        s.prompt("START_MARKER archive this long response")
        Faux.queue = [{"text": "final reply"}]
        s.prompt("keep last turn")

        s.settings.data["compaction"]["keepRecentTokens"] = 1
        entry = s.compact()
        self.assertIsNotNone(entry)
        archive = sc.get_preserved_archive(entry["details"].get("preserveData"))
        self.assertIsNotNone(archive)
        self.assertGreater(len(archive["frames"]), 0)
        self.assertLessEqual(len(archive["frames"]), 4)
        self.assertGreater(archive["truncatedChars"], 0)
        self.assertIn("START_MARKER", archive.get("textHead", ""))
        self.assertIn("TAIL_MARKER", archive.get("textTail", ""))

        # Every rendered frame is a real PNG.
        for frame in archive["frames"]:
            self.assertEqual(frame["mimeType"], "image/png")
            raw = base64.b64decode(frame["data"])
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))

        # Vision-capable model (faux-1) receives image blocks flanked by delimiters.
        vision_blocks = s.llm_context()["messages"][0]["content"]
        image_blocks = [b for b in vision_blocks if b.get("type") == "image"]
        self.assertEqual(len(image_blocks), len(archive["frames"]))
        text_joined = "\n".join(b["text"] for b in vision_blocks if b.get("type") == "text")
        self.assertIn("imaged middle below", text_joined)
        self.assertIn("imaged middle above", text_joined)
        self.assertIn("START_MARKER", text_joined)
        self.assertIn("TAIL_MARKER", text_joined)

        # When images are blocked (or on a text-only model), view_without_frames unfolds plain text with no images.
        s.settings.data["images"] = {"blockImages": True}
        s.settings.data["images.blockImages"] = True
        no_img_blocks = s.llm_context()["messages"][0]["content"]
        self.assertEqual([b for b in no_img_blocks if b.get("type") == "image"], [])
        no_img_text = "".join(b["text"] for b in no_img_blocks if b.get("type") == "text")
        self.assertIn("START_MARKER", no_img_text)
        self.assertIn("TAIL_MARKER", no_img_text)
        self.assertNotIn("Some middle sections: images", no_img_text)

    def test_claude_reader_scrubs_thinking_sections(self):
        s = self.session(profile="core", capabilities=["snapcompact"])
        Faux.queue = [
            {"thinking": "SECRET_COT_REASONING", "tool": "bash", "args": {"command": "echo 'literal ¶think: in output'"}},
            {"text": "DONE_VISIBLE_ANSWER"},
        ]
        s.prompt("run it")
        Faux.queue = [{"text": "ok"}]
        s.prompt("tail")
        s.settings.data["compaction"]["keepRecentTokens"] = 1
        entry = s.compact()
        self.assertIsNotNone(entry)

        # Switching active reader model to Claude triggers view_without_thinking on context rebuild.
        s.model = {"id": "claude-sonnet-5-5", "provider": "anthropic", "api": "anthropic-messages", "input": ["text", "image"]}
        claude_blocks = s.llm_context()["messages"][0]["content"]
        claude_text = "".join(b["text"] for b in claude_blocks if b.get("type") == "text")
        self.assertNotIn("SECRET_COT_REASONING", claude_text)
        self.assertNotIn("assistant reasoning", claude_text)
        self.assertIn("DONE_VISIBLE_ANSWER", claude_text)
        # Literal `¶think:` inside tool output survives because it is inside a dimmed `<out>` block.
        self.assertIn("literal ¶think: in output", claude_text)


class TestSnapcompactUnits(unittest.TestCase):
    def test_truncation_keeps_head_and_tail(self):
        long_output = "HEADER_" + ("x" * 3000) + "_ERROR_AT_END"
        msgs = [
            {"role": "assistant", "content": [{"type": "toolCall", "id": "c1", "name": "bash", "arguments": {"command": "test"}}]},
            {"role": "toolResult", "toolCallId": "c1", "content": [{"type": "text", "text": long_output}]},
        ]
        out = sc.to_plain_text(sc.serialize_conversation(msgs))
        self.assertIn("HEADER_", out)
        self.assertIn("_ERROR_AT_END", out)
        self.assertIn("ch elided", out)

    def test_data_url_elision_and_useless_calls(self):
        b64 = "A" * 64
        md = f"Here is a screenshot: ![shot](data:image/png;base64,{b64}) done."
        elided = sc.elide_data_urls(md)
        self.assertEqual(elided, "Here is a screenshot: [data URL omitted: image/png, 64 base64 chars] done.")

        msgs = [
            {"role": "assistant", "content": [
                {"type": "toolCall", "id": "u1", "name": "read", "arguments": {"path": "skip.txt"}},
                {"type": "toolCall", "id": "e1", "name": "bash", "arguments": {"command": "false"}},
            ]},
            {"role": "toolResult", "toolCallId": "u1", "useless": True, "isError": False, "content": [{"type": "text", "text": "ignored"}]},
            {"role": "toolResult", "toolCallId": "e1", "useless": True, "isError": True, "content": [{"type": "text", "text": "boom"}]},
        ]
        ser = sc.to_plain_text(sc.serialize_conversation(msgs))
        self.assertNotIn("skip.txt", ser)
        self.assertNotIn("ignored", ser)
        self.assertIn("boom", ser)

    def test_normalization_and_previous_plain_summary_migration(self):
        norm = sc.normalize("\x1b[32m✅ passed\x1b[0m — line 1\n\n❌ failed 🎉")
        plain = sc.to_plain_text(norm)
        self.assertIn("[OK] passed - line 1", plain)
        self.assertIn("[FAIL] failed", plain)
        self.assertNotIn("\x1b", plain)
        self.assertNotIn("🎉", plain)

        res = sc.compact(
            [{"role": "user", "content": "next task"}],
            first_kept_entry_id="e2",
            tokens_before=500,
            file_ops=sc.create_file_ops(),
            previous_summary="## Goal\nShip v1",
        )
        self.assertIn("condensed digest", res["summary"])
        archive = sc.get_preserved_archive(res["preserveData"])
        self.assertIn(sc.PREVIOUS_SUMMARY_HEAD, archive["textHead"])
        self.assertIn("Ship v1", archive["textHead"])
        self.assertIn("next task", archive["textHead"])


if __name__ == "__main__":
    unittest.main()
