"""Offline tests for ConsoleBridgeServer (HTTP/SSE/RFC 6455 WebSocket + PanelRegistry + CompositeBridgeUI),
Antigravity Web Studio API endpoints/UI, `/web` + `/bridge`, and Node extension `plugins/pi/omni-bridge`.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import unittest
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402
from test_pi_runtime import _node_ok  # noqa: E402
from src.pi import console_bridge as cb  # noqa: E402
from src.pi import web, web_studio  # noqa: E402
from src.pi.ai import Faux  # noqa: E402
from src.pi.commands import Commands  # noqa: E402


def _ws_send_masked(sock: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    mask = os.urandom(4)
    header = bytearray([0x81])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", n))
    header.extend(mask)
    masked = bytes(payload[i] ^ mask[i % 4] for i in range(n))
    sock.sendall(bytes(header) + masked)


class _DummyPort:
    def __init__(self):
        self.notes = []
        self.panels = []

    def notify(self, msg, level="info"):
        self.notes.append((level, msg))

    def show(self, title, lines):
        self.panels.append((title, lines))


class TestWebStudioAndConsoleBridge(CapCase):
    def _req(self, base: str, path: str, body=None, token: str = "", method: str = ""):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            base + path,
            data=data,
            method=method or ("POST" if data is not None else "GET"),
            headers={"X-Omni-Key": token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if "application/json" in resp.headers.get("Content-Type", "") else raw
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def test_console_bridge_websocket_panels_and_composite_ui(self):
        s = self.session(profile="tcoder")
        bridge = cb.attach_session(s)
        self.addCleanup(bridge.stop)
        base = bridge.url.split("/?")[0]
        tok = bridge.token

        # Discovery manifest written
        bridges = cb.list_active_bridges(self.agent)
        self.assertTrue(any(int(b["pid"]) == os.getpid() for b in bridges))

        # HTTP info & unauth drain test (WinError 10053 safety)
        st, info = self._req(base, "/api/bridge/info", token=tok)
        self.assertEqual((st, info["status"]), (200, "running"))
        st403, _ = self._req(base, "/api/bridge/prompt", {"text": "blocked"}, token="wrong")
        self.assertEqual(st403, 403)

        # Real RFC 6455 WebSocket handshake + bidirectional JSON-RPC + custom panel
        parsed = urlparse(base)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        sock = socket.create_connection((parsed.hostname, parsed.port), timeout=5)
        self.addCleanup(sock.close)
        req_raw = (
            f"GET /ws?k={tok} HTTP/1.1\r\n"
            f"Host: {parsed.netloc}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req_raw)
        resp_hdr = b""
        while b"\r\n\r\n" not in resp_hdr:
            resp_hdr += sock.recv(1024)
        self.assertIn(b"101 Switching Protocols", resp_hdr)

        # Receive initial hello frame
        op, frame = cb.ws_read_frame(sock)
        self.assertEqual(op, 1)
        hello = json.loads(frame.decode("utf-8"))
        self.assertEqual(hello["type"], "hello")

        # Register custom panel via WS & ping
        _ws_send_masked(sock, json.dumps({
            "id": 1,
            "method": "register_panel",
            "params": {"id": "live-dash", "title": "Live Dash", "kind": "markdown", "content": "# Hello"},
        }))
        got_panel = False
        for _ in range(5):
            _, f = cb.ws_read_frame(sock)
            msg = json.loads(f.decode("utf-8"))
            if msg.get("id") == 1:
                self.assertEqual(msg["result"]["id"], "live-dash")
                got_panel = True
                break
        self.assertTrue(got_panel)

        # CompositeBridgeUI mirrors dialog ask to connected WS/SSE bridge client
        ans_box = {}
        t = threading.Thread(target=lambda: ans_box.update(pick=s.ui.ext_select("Choose color", ["blue", "gold"])))
        t.start()
        ask_id = None
        for _ in range(10):
            _, f = cb.ws_read_frame(sock)
            msg = json.loads(f.decode("utf-8"))
            if msg.get("type") == "ask":
                ask_id = msg["id"]
                break
        self.assertIsNotNone(ask_id)
        _ws_send_masked(sock, json.dumps({"id": 2, "method": "answer", "params": {"id": ask_id, "value": 1}}))
        t.join(5)
        self.assertEqual(ans_box["pick"], "gold")

        # Slash commands /web and /bridge status
        port = _DummyPort()
        cmds = Commands(s, port)
        cmds.cmd_web("--no-open")
        self.assertTrue(any("Web Studio live" in m for _, m in port.notes))
        cmds.cmd_bridge("status")
        self.assertEqual(port.panels[-1][0], "bridge")

        # Cleanup closes cleanly and unlinks manifest
        bridge.stop()
        self.assertFalse(any(int(b["pid"]) == os.getpid() for b in cb.list_active_bridges(self.agent)))

    def test_studio_api_endpoints_and_ui_constraints(self):
        # Verify STUDIO_PAGE static safety constraints
        self.assertIn("<title>Omni</title>", web_studio.STUDIO_PAGE)
        self.assertNotIn("http://", web_studio.STUDIO_PAGE.replace("http://www.w3.org", ""))
        self.assertNotIn("https://", web_studio.STUDIO_PAGE)
        for marker in ('id="pickSession"', 'id="pickModel"', 'id="pics"', "addEventListener('paste'", "addEventListener('drop'"):
            self.assertIn(marker, web_studio.STUDIO_PAGE)

        (Path(self.dir) / "sample.py").write_text("print('studio')\n", encoding="utf-8")
        s = self.session(profile="tcoder")
        s.ui = web.WebUI(web.Hub())
        srv = web.serve(s, port=0, token="STOK")
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        base = srv.url.split("/?")[0]

        st, ov = self._req(base, "/api/studio/overview", token="STOK")
        self.assertEqual(st, 200)
        self.assertEqual(ov["profile"], "tcoder")
        self.assertIn("Pi", ov["capabilities_by_harness"])
        self.assertIn("Langfuse", ov["capabilities_by_harness"])

        # Live capability toggle
        st_tog, tog = self._req(base, "/api/studio/capability", {"id": "memory", "enabled": True}, token="STOK")
        self.assertEqual((st_tog, tog["ok"], tog["on"]), (200, True, True))
        self.assertIn("memory", s.active_tool_names)

        # Live profile compose & switch
        st_cmp, cmp_res = self._req(
            base,
            "/api/studio/compose",
            {"name": "studio-mix", "base": "lean", "presets": ["langfuse"], "add": ["repo-map"], "activate": True},
            token="STOK",
        )
        self.assertEqual((st_cmp, cmp_res["ok"]), (200, True))
        self.assertEqual(s.profile["name"], "studio-mix")

        # Workspace file browsing + path escape guard
        st_f, fl = self._req(base, "/api/studio/files", token="STOK")
        self.assertEqual(st_f, 200)
        self.assertTrue(any(e["name"] == "sample.py" for e in fl["entries"]))
        st_r, fr = self._req(base, "/api/studio/file?path=sample.py", token="STOK")
        self.assertEqual(st_r, 200)
        self.assertIn("print('studio')", fr["content"])
        st_esc, _ = self._req(base, "/api/studio/file?path=../../etc/passwd", token="STOK")
        self.assertEqual(st_esc, 400)

        # Prompt + session tree + fork + telemetry
        Faux.queue = [{"text": "Studio response **ok**."}]
        self._req(base, "/api/prompt", {"text": "hello studio"}, token="STOK")
        deadline = time.time() + 5
        while s.is_streaming and time.time() < deadline:
            time.sleep(0.05)
        st_t, tree = self._req(base, "/api/studio/tree", token="STOK")
        self.assertEqual(st_t, 200)
        self.assertTrue(len(tree["rows"]) >= 2)
        node_id = tree["rows"][0]["id"]
        st_fk, fk = self._req(base, "/api/studio/fork", {"entry_id": node_id, "mode": "fork"}, token="STOK")
        self.assertEqual((st_fk, fk["ok"]), (200, True))

        st_tel, tel = self._req(base, "/api/studio/telemetry", token="STOK")
        self.assertEqual(st_tel, 200)
        self.assertIn("totals", tel)

        # Custom panels register / list / delete
        st_p, p_res = self._req(base, "/api/bridge/panels", {"id": "p1", "title": "W", "content": "hi"}, token="STOK")
        self.assertEqual((st_p, p_res["ok"]), (200, True))
        st_d, d_res = self._req(base, "/api/bridge/panels/p1", token="STOK", method="DELETE")
        self.assertEqual((st_d, d_res["ok"]), (200, True))

    @unittest.skipUnless(_node_ok(), "requires Node >= 22.13")
    def test_omni_bridge_pi_extension_loads(self):
        ext_path = ROOT / "plugins" / "pi" / "omni-bridge" / "index.ts"
        s = self.session(no_extensions=False, extensions=[str(ext_path)], approve=True)
        try:
            reps = {Path(e["path"]).name: e for e in s.ext.report()}
            self.assertTrue(reps["index.ts"]["ok"], reps["index.ts"].get("error"))
            self.assertIn("bridge_push_panel", s.active_tool_names)
        finally:
            s.shutdown()


if __name__ == "__main__":
    unittest.main()
