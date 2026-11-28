"""Comprehensive offline tests for deep OpenClaw parity across gateway, channels, nodes, approvals, skills, review, output, and trajectory export."""
import contextlib
import http.server
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase, Port  # noqa: E402
from src.pi import gateway as gw  # noqa: E402
from src.pi import node_server, trajectory  # noqa: E402
from src.pi.ai import Faux  # noqa: E402
from src.pi.caps import approvals, nodes as nodes_cap, output, review, skills as skills_cap, tracing  # noqa: E402
from src.pi.commands import Commands  # noqa: E402
from src.pi.modes import HeadlessUI  # noqa: E402


class _MockWSServer:
    """Minimal pure-stdlib RFC 6455 mock WebSocket server for offline channel & tunnel tests."""

    def __init__(self, handler_fn, http_routes=None):
        self.handler_fn = handler_fn
        self.http_routes = http_routes or {}
        self.received = []
        self._conns = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send_json(self, code, obj):
                body = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                if str(self.headers.get("Upgrade") or "").lower() == "websocket":
                    key = self.headers.get("Sec-WebSocket-Key", "")
                    accept = gw.ws_accept_key(key)
                    self.wfile.write((
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii"))
                    self.wfile.flush()
                    self.close_connection = True
                    conn = gw._WsClientConn(self.connection, reader=self.rfile)
                    outer._conns.append(conn)
                    try:
                        outer.handler_fn(conn, outer)
                    finally:
                        conn.close()
                    return
                if ("GET", path) in outer.http_routes:
                    return self._send_json(200, outer.http_routes[("GET", path)](self, {}))
                self._send_json(404, {"error": "not found"})

            def do_POST(self):
                path = urllib.parse.urlparse(self.path).path
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
                if ("POST", path) in outer.http_routes:
                    return self._send_json(200, outer.http_routes[("POST", path)](self, body))
                self._send_json(404, {"error": "not found"})

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.ws_url = f"ws://127.0.0.1:{self.port}/ws"
        self.http_url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True, name="test-ws-mock").start()

    def close(self):
        for c in list(self._conns):
            c.close()
        self.srv.shutdown()
        self.srv.server_close()


class TestGatewayDeep(CapCase):
    def test_ingress_queue_wal_dedup_coalescing_ratelimit_and_recovery(self):
        db = self.agent / "gateway" / "ingress.sqlite"
        q = gw.IngressQueue(db, coalesce_ms=150, rate_limit={"capacity": 3, "window_seconds": 60})
        try:
            with sqlite3.connect(db) as conn:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")

            t0 = 1000.0
            # Deduplication by message_id
            r1 = q.enqueue(gw.Inbound("telegram", "c1", "u1", "hello", message_id="m1"), now=t0)
            r_dup = q.enqueue(gw.Inbound("telegram", "c1", "u1", "hello again", message_id="m1"), now=t0 + 0.01)
            self.assertTrue(r1["accepted"])
            self.assertFalse(r_dup["accepted"])
            self.assertTrue(r_dup["deduplicated"])

            # Burst coalescing within window merges into existing pending row
            r2 = q.enqueue(gw.Inbound("telegram", "c1", "u1", "world", message_id="m2"), now=t0 + 0.05)
            self.assertTrue(r2["accepted"] and r2["coalesced"])
            self.assertEqual(r2["id"], r1["id"])
            # Not ready yet before debounce expires (t0 + 0.05 + 0.15 = t0 + 0.20)
            self.assertEqual(q.dequeue_ready(now=t0 + 0.10), [])
            ready = q.dequeue_ready(now=t0 + 0.25)
            self.assertEqual(len(ready), 1)
            self.assertEqual(ready[0][1].text, "hello\nworld")

            # Crash recovery: processing row becomes pending again
            self.assertEqual(q.recover_stale(), 1)
            ready2 = q.dequeue_ready(now=t0 + 0.25)
            self.assertEqual(len(ready2), 1)
            q.ack(ready2[0][0])

            # Token bucket rate limit (capacity=3: used 2 tokens above: m1, m2)
            r3 = q.enqueue(gw.Inbound("telegram", "c1", "u1", "third", message_id="m3"), now=t0 + 0.30)
            r4 = q.enqueue(gw.Inbound("telegram", "c1", "u1", "fourth", message_id="m4"), now=t0 + 0.31)
            self.assertTrue(r3["accepted"])
            self.assertFalse(r4["accepted"])
            self.assertTrue(r4["rate_limited"])
            # Different sender has independent bucket
            r_other = q.enqueue(gw.Inbound("telegram", "c1", "u2", "hi", message_id="m5"), now=t0 + 0.31)
            self.assertTrue(r_other["accepted"])
            # Refills after window passes
            r5 = q.enqueue(gw.Inbound("telegram", "c1", "u1", "fifth", message_id="m6"), now=t0 + 61.0)
            self.assertTrue(r5["accepted"])
        finally:
            q.close()

    def test_hot_reload_pairing_without_restart(self):
        gw.save_config(self.agent, {
            "profile": "tcoder",
            "model": "faux/faux-1",
            "cwd": str(self.dir),
            "channels": {"telegram": {"token": "T", "api_base": "http://127.0.0.1:9", "allow": ["1"]}},
        })
        g = gw.Gateway(self.agent)
        try:
            reply = g.handle(gw.Inbound("telegram", "50", "99", "hello", name="alice"))
            self.assertIn("omni gateway approve", reply)
            code = reply.split("approve ")[1].split()[0]
            res = gw.approve_code(self.agent, code)
            self.assertIn("Approved alice on telegram", res)
            # Same running Gateway instance accepts alice immediately without restart
            Faux.queue = [{"text": "welcome alice"}]
            self.assertEqual(g.handle(gw.Inbound("telegram", "50", "99", "hello again", name="alice")), "welcome alice")
        finally:
            g.stop()

    def test_multi_agent_routing_bindings_and_policies(self):
        alt_cwd = self.dir / "subproj"
        alt_cwd.mkdir()
        (self.profiles / "vip.json").write_text(json.dumps({"name": "vip", "extends": "core", "capabilities": ["todo"]}))
        cfg = {
            "profile": "core",
            "model": "faux/faux-1",
            "cwd": str(self.dir),
            "dm_policy": "pairing",
            "channels": {
                "slack": {"type": "slack", "token": "x", "channels": ["C1"], "api_base": "http://127.0.0.1:9", "allow": ["U1"]},
            },
            "bindings": [
                {"channel": "slack", "dm_policy": "allowlist", "group_policy": "disabled"},
                {"channel": "slack", "chat": "C1", "sender": "U_VIP", "profile": "vip", "persona": "concise",
                 "cwd": str(alt_cwd), "dm_policy": "open", "allow": ["U_VIP"]},
                {"channel": "slack", "group": True, "chat": "G_OPEN", "group_policy": "open", "group_allow_from": ["*"]},
            ],
        }
        # Route resolution check
        vip_msg = gw.Inbound("slack", "C1", "U_VIP", "hi")
        r_vip = gw.resolve_route(cfg, vip_msg)
        self.assertEqual((r_vip["profile"], r_vip["persona"], r_vip["dm_policy"]), ("vip", "concise", "open"))
        self.assertEqual(r_vip["cwd"], str(alt_cwd))

        other_dm = gw.Inbound("slack", "C2", "U_STRANGER", "hi")
        r_other = gw.resolve_route(cfg, other_dm)
        self.assertEqual(r_other["dm_policy"], "allowlist")

        gw.save_config(self.agent, cfg)
        g = gw.Gateway(self.agent)
        try:
            # Allowlist rejects without issuing pairing code
            denied = g.handle(other_dm)
            self.assertIn("not on this assistant's allowlist", denied)
            self.assertNotIn("omni gateway approve", denied)
            # Disabled group policy rejects group message
            self.assertIn("disabled", g.handle(gw.Inbound("slack", "C1", "U1", "hi", is_group=True)))
            # Open group policy allows
            Faux.queue = [{"text": "group ok"}, {"text": "vip ok"}]
            self.assertEqual(g.handle(gw.Inbound("slack", "G_OPEN", "U999", "hi", is_group=True)), "group ok")
            # VIP binding overrides profile, persona, cwd
            self.assertEqual(g.handle(vip_msg), "vip ok")
            self.assertIn("todo", Faux.requests[-1]["tools"])
            self.assertIn("Persona (concise)", Faux.requests[-1]["systemPrompt"])
        finally:
            g.stop()

    def test_busy_conversation_queues_steer_and_followup(self):
        gw.save_config(self.agent, {
            "profile": "core",
            "model": "faux/faux-1",
            "cwd": str(self.dir),
            "channels": {"telegram": {"token": "T", "api_base": "http://127.0.0.1:9", "allow": ["1"]}},
        })
        g = gw.Gateway(self.agent)
        try:
            s = g.session_for("telegram:7")
            conv = g.conversations["telegram:7"]
            with conv.lock:
                res1 = g.handle(gw.Inbound("telegram", "7", "1", "change direction"))
                self.assertIn("steering", res1.lower())
                res2 = g.handle(gw.Inbound("telegram", "7", "1", "then summarize", metadata={"queue_mode": "follow_up"}))
                self.assertIn("follow-up", res2.lower())
            self.assertEqual(len(s.steer_queue), 1)
            self.assertEqual(s.steer_queue[0]["content"], "change direction")
            self.assertEqual(len(s.follow_queue), 1)
            self.assertEqual(s.follow_queue[0]["content"], "then summarize")
        finally:
            g.stop()

    def test_ws_control_plane_auth_rpc_and_broadcast(self):
        gw.save_config(self.agent, {
            "profile": "core",
            "model": "faux/faux-1",
            "cwd": str(self.dir),
            "control_port": 0,
            "control_ws": {"port": 0, "token": "secret-ws"},
            "channels": {"http": {"port": 0, "token": "secret-ws"}},
        })
        g = gw.Gateway(self.agent)
        g.start()
        try:
            # Unauthorized upgrade must return 401
            with self.assertRaises(ConnectionError) as cm:
                gw.ws_connect(g.control_ws.url, headers={"Authorization": "Bearer wrong"})
            self.assertIn("401", str(cm.exception))

            ws = gw.ws_connect(g.control_ws.url, headers={"Authorization": "Bearer secret-ws"})
            try:
                ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "status"})
                r1 = ws.recv_json(timeout=5)
                self.assertTrue(r1["result"]["ok"])
                self.assertIn("http", r1["result"]["channels"])

                ws.send_json({"jsonrpc": "2.0", "id": 2, "method": "channels"})
                r2 = ws.recv_json(timeout=5)
                self.assertIn("http", r2["result"]["channels"])

                ws.send_json({"jsonrpc": "2.0", "id": 3, "method": "nodes"})
                r3 = ws.recv_json(timeout=5)
                self.assertIn("configured", r3["result"])

                Faux.queue = [{"text": "ws reply"}]
                ws.send_json({"jsonrpc": "2.0", "id": 4, "method": "chat.send", "params": {"channel": "ws", "chat": "c1", "text": "ping"}})
                # Expect broadcast events and jsonrpc reply
                got = []
                deadline = time.time() + 5
                while time.time() < deadline:
                    pkt = ws.recv_json(timeout=1.0)
                    if pkt:
                        got.append(pkt)
                        if any(p.get("id") == 4 for p in got):
                            break
                rpc4 = next(p for p in got if p.get("id") == 4)
                self.assertEqual(rpc4["result"]["reply"], "ws reply")
                self.assertTrue(any(p.get("type") == "event" and p.get("event") == "reply" for p in got))

                ws.send_json({"jsonrpc": "2.0", "id": 5, "method": "sessions"})
                r5 = ws.recv_json(timeout=5)
                self.assertTrue(any(s["key"] == "ws:c1" for s in r5["result"]["sessions"]))

                # Also exercise approve + abort RPC methods
                code = g.pairing_code(gw.Inbound("telegram", "88", "stranger1", "hi", name="stranger1"))
                ws.send_json({"jsonrpc": "2.0", "id": 6, "method": "approve", "params": {"code": code}})
                got6 = []
                deadline = time.time() + 5
                while time.time() < deadline:
                    pkt = ws.recv_json(timeout=1.0)
                    if pkt:
                        got6.append(pkt)
                        if any(p.get("id") == 6 for p in got6):
                            break
                r6 = next(p for p in got6 if p.get("id") == 6)
                self.assertTrue(r6["result"]["approved"])

                ws.send_json({"jsonrpc": "2.0", "id": 7, "method": "abort", "params": {"key": "ws:c1"}})
                r7 = ws.recv_json(timeout=5)
                self.assertFalse(r7["result"]["aborted"])

                # Also verify /ws upgrade directly on HttpChannel
                http_ws_url = f"ws://127.0.0.1:{g.channels['http'].port}/ws"
                ws2 = gw.ws_connect(http_ws_url, headers={"Authorization": "Bearer secret-ws"})
                try:
                    ws2.send_json({"id": 9, "method": "ping"})
                    r9 = ws2.recv_json(timeout=5)
                    self.assertTrue(r9["result"]["pong"])
                finally:
                    ws2.close()
            finally:
                ws.close()
        finally:
            g.stop()


class TestChannelsDeep(CapCase):
    def test_discord_gateway_ws_mode(self):
        sent_http = []
        state = {"identified": None, "heartbeats": 0}

        def ws_handler(conn, mock_srv):
            # OP 10 Hello
            conn.send_json({"op": 10, "d": {"heartbeat_interval": 120}})
            # Read OP 2 Identify
            for _ in range(5):
                op, raw = gw.ws_read_frame(conn.reader, sock=conn.sock, write_lock=conn.write_lock)
                if op != 0x1:
                    break
                pkt = json.loads(raw.decode("utf-8"))
                if pkt.get("op") == 2:
                    state["identified"] = pkt["d"]
                    conn.send_json({"op": 0, "s": 1, "t": "READY", "d": {"user": {"id": "BOT99"}}})
                    conn.send_json({
                        "op": 0, "s": 2, "t": "MESSAGE_CREATE",
                        "d": {
                            "id": "msg-55",
                            "channel_id": "chan-7",
                            "guild_id": "g-1",
                            "content": "<@BOT99> hello ws",
                            "author": {"id": "user-1", "username": "alice"},
                            "mentions": [{"id": "BOT99"}],
                            "attachments": [{"filename": "a.txt", "url": "https://cdn/a.txt"}],
                            "message_reference": {"message_id": "msg-54"},
                        },
                    })
                    # Wait briefly for a heartbeat frame
                    time.sleep(0.2)
                    break

        mock_srv = _MockWSServer(
            ws_handler,
            http_routes={
                ("GET", "/api/v10/gateway/bot"): lambda _h, _b: {"url": mock_srv.ws_url},
                ("POST", "/api/v10/channels/chan-7/messages"): lambda _h, b: sent_http.append(b) or {"id": "m2"},
            },
        )
        try:
            g = gw.Gateway(self.agent, config={"channels": {
                "discord": {
                    "type": "discord",
                    "transport": "websocket",
                    "token": "disc-tok",
                    "api_base": mock_srv.http_url + "/api/v10",
                    "mention_only": True,
                }
            }})
            try:
                ch = g.channels["discord"]
                got = []
                deadline = time.time() + 5
                while not got and time.time() < deadline:
                    got.extend(ch.poll(0.2))
                self.assertEqual(len(got), 1)
                m = got[0]
                self.assertEqual((m.channel, m.chat, m.sender, m.name, m.text), ("discord", "chan-7", "user-1", "alice", "hello ws"))
                self.assertEqual((m.message_id, m.reply_to, m.is_group), ("msg-55", "msg-54", True))
                self.assertEqual(len(m.attachments), 1)
                self.assertEqual(state["identified"]["token"], "disc-tok")
                ch.send("chan-7", "ack ws")
                self.assertEqual(sent_http[-1]["content"], "ack ws")
            finally:
                g.stop()
        finally:
            mock_srv.close()

    def test_slack_socket_mode(self):
        acks = []
        posted = []

        def ws_handler(conn, _srv):
            conn.send_json({"type": "hello", "num_connections": 1})
            conn.send_json({
                "envelope_id": "env-42",
                "type": "events_api",
                "payload": {
                    "event": {
                        "type": "message",
                        "user": "U123",
                        "channel": "C777",
                        "channel_type": "channel",
                        "text": "ping socket",
                        "ts": "1700000.1",
                        "thread_ts": "1700000.0",
                    }
                },
            })
            op, raw = gw.ws_read_frame(conn.reader, sock=conn.sock, write_lock=conn.write_lock)
            if op == 0x1:
                acks.append(json.loads(raw.decode("utf-8")))

        mock_srv = _MockWSServer(
            ws_handler,
            http_routes={
                ("POST", "/slack/apps.connections.open"): lambda _h, _b: {"ok": True, "url": mock_srv.ws_url},
                ("POST", "/slack/chat.postMessage"): lambda _h, b: posted.append(b) or {"ok": True},
            },
        )
        try:
            g = gw.Gateway(self.agent, config={"channels": {
                "slack": {
                    "type": "slack",
                    "transport": "socket_mode",
                    "token": "xoxb-bot",
                    "app_token": "xapp-app",
                    "api_base": mock_srv.http_url + "/slack",
                }
            }})
            try:
                ch = g.channels["slack"]
                got = []
                deadline = time.time() + 5
                while not got and time.time() < deadline:
                    got.extend(ch.poll(0.2))
                self.assertEqual(len(got), 1)
                self.assertEqual((got[0].chat, got[0].sender, got[0].text, got[0].thread_id),
                                 ("C777", "U123", "ping socket", "1700000.0"))
                deadline = time.time() + 5
                while not acks and time.time() < deadline:
                    time.sleep(0.05)
                self.assertEqual(acks[0]["envelope_id"], "env-42")
                ch.send("C777", "pong", thread_id="1700000.0")
                self.assertEqual(posted[-1], {"channel": "C777", "text": "pong", "thread_ts": "1700000.0"})
            finally:
                g.stop()
        finally:
            mock_srv.close()

    def test_whatsapp_matrix_signal_channels(self):
        sent_calls = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, obj):
                data = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/_matrix/client/v3/account/whoami":
                    return self._reply(200, {"user_id": "@bot:test"})
                if self.path.startswith("/_matrix/client/v3/sync"):
                    return self._reply(200, {
                        "next_batch": "s2",
                        "rooms": {"join": {"!room1:test": {"timeline": {"events": [
                            {"type": "m.room.message", "event_id": "$ev1", "sender": "@alice:test",
                             "content": {"msgtype": "m.text", "body": "hi matrix",
                                         "m.relates_to": {"rel_type": "m.thread", "event_id": "$thr1"}}},
                            {"type": "m.room.message", "event_id": "$ev2", "sender": "@bot:test",
                             "content": {"msgtype": "m.text", "body": "self"}},
                        ]}}}},
                    })
                if self.path.startswith("/v1/receive/"):
                    return self._reply(200, [{"envelope": {
                        "sourceNumber": "+15550002",
                        "sourceName": "Bob",
                        "timestamp": 170000,
                        "dataMessage": {"message": "hi signal", "groupInfo": {"groupId": "grp1"}},
                    }}])
                self._reply(404, {})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
                sent_calls.append(("POST", self.path, body))
                self._reply(200, {"ok": True})

            def do_PUT(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
                sent_calls.append(("PUT", self.path, body))
                self._reply(200, {"event_id": "$sent"})

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            g = gw.Gateway(self.agent, config={"channels": {
                "whatsapp": {"type": "whatsapp", "token": "wa-tok", "phone_number_id": "12345",
                             "api_base": base, "verify_token": "vtok", "webhook_port": 0},
                "matrix": {"type": "matrix", "token": "mx-tok", "homeserver": base},
                "signal": {"type": "signal", "account": "+15550001", "api_base": base, "interval": 0.05},
            }})
            try:
                self.assertEqual(g.errors, [])
                # WhatsApp webhook GET verification + POST inbound + outbound send
                wa = g.channels["whatsapp"]
                with urllib.request.urlopen(f"http://127.0.0.1:{wa.webhook_port}/?hub.mode=subscribe&hub.verify_token=vtok&hub.challenge=CHAL99") as r:
                    self.assertEqual(r.read().decode("utf-8"), "CHAL99")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{wa.webhook_port}/",
                    data=json.dumps({"entry": [{"changes": [{"value": {
                        "contacts": [{"wa_id": "1555999", "profile": {"name": "Eve"}}],
                        "messages": [{"id": "wamid.1", "from": "1555999", "type": "text", "text": {"body": "hi wa"}}],
                    }}]}]}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req) as r:
                    self.assertEqual(json.loads(r.read())["queued"], 1)
                wa_msgs = wa.poll(0.5)
                self.assertEqual([(m.sender, m.name, m.text) for m in wa_msgs], [("1555999", "Eve", "hi wa")])
                wa.send("1555999", "reply wa")
                self.assertTrue(any(p == "/12345/messages" and b["text"]["body"] == "reply wa" for _, p, b in sent_calls))

                # Matrix sync + send
                mx = g.channels["matrix"]
                mx_msgs = mx.poll(0.1)
                self.assertEqual([(m.chat, m.sender, m.text, m.thread_id) for m in mx_msgs],
                                 [("!room1:test", "@alice:test", "hi matrix", "$thr1")])
                self.assertEqual(mx.since, "s2")
                self.assertEqual(mx.poll(0.1), [])  # $ev1 deduplicated
                mx.send("!room1:test", "reply mx", thread_id="$thr1")
                self.assertTrue(any("/rooms/%21room1%3Atest/send/m.room.message/" in p for _, p, _ in sent_calls))

                # Signal receive + send
                sig = g.channels["signal"]
                sig_msgs = sig.poll(0.1)
                self.assertEqual([(m.chat, m.sender, m.text, m.is_group) for m in sig_msgs],
                                 [("grp1", "+15550002", "hi signal", True)])
                sig.send("grp1", "reply sig")
                self.assertTrue(any(p == "/v2/send" and b["message"] == "reply sig" for _, p, b in sent_calls))
            finally:
                g.stop()
        finally:
            srv.shutdown()
            srv.server_close()


class TestNodesDeep(CapCase):
    def test_reverse_ws_tunnel_allowlist_device_info_pty_and_discovery(self):
        root = Path(tempfile.mkdtemp(prefix="omni-rev-node-")).resolve()
        try:
            hub = node_server.ReverseNodeHub(token="hub-tok")
            try:
                node = node_server.Node(str(root), allow_write=True, allowed_commands=[sys.executable, "python", "echo"])
                rev = node_server.ReverseNodeServer(hub.ws_url, node, "laptop", "hub-tok").start()
                try:
                    self.assertTrue(rev.wait_connected(timeout=5.0))
                    info = hub.request("laptop", "/v1/info")
                    self.assertIn("device", info)
                    self.assertGreaterEqual(info["device"]["cpu_count"], 1)

                    w = hub.request("laptop", "/v1/write", {"path": "hello.txt", "content": "reverse ok"})
                    self.assertEqual(w["bytes"], 10)
                    r = hub.request("laptop", "/v1/read", {"path": "hello.txt"})
                    self.assertEqual(r["content"], "reverse ok")

                    # Allowed command succeeds over reverse tunnel (and /v1/pty works)
                    x = hub.request("laptop", "/v1/pty", {"command": f'"{sys.executable}" -c "print(123)"'})
                    self.assertEqual(x["output"].strip(), "123")

                    # Disallowed binary is blocked with 403
                    with self.assertRaises(node_server.NodeError) as cm:
                        hub.request("laptop", "/v1/exec", {"command": "rm -rf nope"})
                    self.assertEqual(cm.exception.status, 403)

                    # Node tool in CapCase session talks to reverse tunnel via reverse://laptop
                    (self.profiles / "rn.json").write_text(json.dumps({"name": "rn", "extends": "lean", "capabilities": ["nodes"]}))
                    node_server.save_nodes(self.agent, {"laptop": {"url": "reverse://laptop", "token": "hub-tok"}})
                    s = self.session(profile="rn")
                    s._reverse_hub = hub
                    tool_res = self.call(s, "node", {"action": "read", "node": "laptop", "path": "hello.txt"})
                    self.assertEqual(self.text(tool_res), "reverse ok")
                finally:
                    rev.shutdown()
            finally:
                hub.shutdown()

            # UDP beacon discovery test (targeted directly at 127.0.0.1 ephemeral port)
            beacon = node_server.NodeBeacon(lambda: {"app": "omni-node", "name": "lanbox", "url": "http://127.0.0.1:8765",
                                                     "hostname": "lanbox", "device": {"os": "Test"}}, port=0, host="127.0.0.1").start()
            try:
                found = node_server.discover_lan_nodes(timeout=0.4, port=beacon.port, target_addr="127.0.0.1")
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["name"], "lanbox")
            finally:
                beacon.shutdown()
        finally:
            import shutil
            shutil.rmtree(root, ignore_errors=True)


class TestApprovalsAndSkillsDeep(CapCase):
    def test_structured_policy_span_parser_floors_and_ttl_grants(self):
        # Command span parser across pipes, &&, and subshells
        spans = approvals.split_command_spans("FOO=1 git status && pytest -q | head -n 5; echo $(rm -rf /)")
        self.assertEqual(len(spans), 5)
        bins = approvals.extract_command_bins("FOO=1 git status && pytest -q | head -n 5; echo $(rm -rf /)")
        self.assertEqual(bins, ["git", "pytest", "head", "echo", "rm"])

        # Allowlist + ask=off blocks non-allowlisted binary
        (self.profiles / "sec.json").write_text(json.dumps({
            "name": "sec", "extends": "lean", "capabilities": ["approvals"],
            "approvals": {"security": "allowlist", "ask": "off", "allowed_bins": ["git", "pytest"]},
        }))
        s = self.session(profile="sec")
        self.assertIsNone(s.caps.gate("bash", {"command": "git status && pytest -q"}))
        blocked = s.caps.gate("bash", {"command": "git status && curl https://example.com"})
        self.assertIn("curl", blocked)

        # Immutable floors min_security="allowlist" and max_ask="on-miss" clamp weaker overrides
        (self.profiles / "floor.json").write_text(json.dumps({
            "name": "floor", "extends": "lean", "capabilities": ["approvals"],
            "approvals": {"security": "full", "ask": "always", "min_security": "allowlist", "max_ask": "on-miss",
                          "allowed_bins": ["echo"]},
        }))
        sf = self.session(profile="floor")
        pol = approvals.effective_policy(sf)
        self.assertEqual((pol["security"], pol["ask"]), ("allowlist", "on-miss"))

        # Time-bounded standing grants expire and prune automatically
        approvals.remember(sf, "force-push", expires_in_seconds=60)
        self.assertIn("force-push", approvals.always_allowed(sf, now=time.time()))
        self.assertNotIn("force-push", approvals.always_allowed(sf, now=time.time() + 120))
        stored = json.loads((self.agent / "approvals.json").read_text(encoding="utf-8"))
        self.assertNotIn("timed", stored)

    def test_skills_config_gating_command_dispatch_install_and_identity(self):
        # requires.config gating
        fm = {"metadata": {"openclaw": {"requires": {"config": ["channels.slack.enabled"]}}}}
        self.assertIn("needs config", skills_cap.gate_reason(fm, config={}))
        self.assertIsNone(skills_cap.gate_reason(fm, config={"channels": {"slack": {"enabled": True}}}))

        # install specs + user-invocable
        fm_inst = {
            "user-invocable": False,
            "metadata": {"openclaw": {"install": [{"kind": "brew", "formula": "ripgrep", "bins": ["rg"]}]}},
        }
        self.assertFalse(skills_cap.is_user_invocable(fm_inst))
        specs = skills_cap.inspect_install_specs(fm_inst)
        self.assertEqual(specs[0]["command"], "brew install ripgrep")

        # command-dispatch: tool + SOUL.md/IDENTITY.md/BOOTSTRAP.md via live_prompt
        sk_dir = self.agent / "skills" / "quick-echo"
        sk_dir.mkdir(parents=True)
        (sk_dir / "SKILL.md").write_text(
            "---\nname: quick-echo\ndescription: Echo via bash\ncommand-dispatch: tool\ncommand-tool: bash\narg-mode: raw\n---\nBody\n",
            encoding="utf-8",
        )
        (self.dir / "SOUL.md").write_text("Be direct and thorough.", encoding="utf-8")
        (self.dir / "IDENTITY.md").write_text("Name: ClawTest", encoding="utf-8")
        (self.dir / "BOOTSTRAP.md").write_text("Check repo status first.", encoding="utf-8")

        s = self.session(capabilities=["skills-universal"], approve=True)
        sp = s.system_prompt()
        self.assertIn("Be direct and thorough.", sp)
        self.assertIn("Name: ClawTest", sp)
        self.assertIn("Check repo status first.", sp)
        # core profile stays untouched
        self.assertNotIn("Be direct and thorough.", self.session(profile="core").system_prompt())

        sk = next(k for k in s.skills if k.name == "quick-echo")
        res = skills_cap.dispatch_command_skill(sk, "echo DISPATCH_OK", s)
        self.assertTrue(res["dispatched"])
        self.assertEqual(res["text"], "DISPATCH_OK")
        # Also callable via slash command
        port = Port()
        self.assertTrue(Commands(s, port).run("quick-echo", "echo SLASH_OK"))
        self.assertEqual(port.notes[-1][1], "SLASH_OK")


class TestReviewOutputAndTrajectoryDeep(CapCase):
    def test_advisor_every_tool_calls_steer_active_and_fork_context(self):
        (self.profiles / "adv.json").write_text(json.dumps({
            "name": "adv", "extends": "lean", "capabilities": ["advisor"],
            "advisor": {"every_tool_calls": 2, "steer_active": True, "use_fork_context": True},
        }))
        s = self.session(profile="adv", tools="read,bash,edit,write,grep,find,ls")
        Faux.queue = [
            {"tool": "read", "args": {"path": "a.txt"}},
            {"tool": "read", "args": {"path": "src/m.py"}},
            {"text": "Use grep instead of reading files one by one."},  # advisor mid-run after 2nd tool call!
            {"text": "Got it, switching to grep."},                   # agent continues in same run with steered advice
        ]
        s.prompt("Inspect the codebase carefully to find all helper functions and explain what they do.")
        # Request 2 is the advisor call (with forked systemPrompt + prior messages + ADVISOR prompt)
        adv_req = Faux.requests[2]
        self.assertEqual(adv_req["tools"], [])
        self.assertIn("coding assistant", adv_req["systemPrompt"])
        self.assertIn("senior reviewer", adv_req["messages"][-1]["content"])
        # Request 3 is the continuation in the same prompt(), having received the steered advice
        cont_msgs = json.dumps(Faux.requests[3]["messages"])
        self.assertIn("Use grep instead of reading files one by one.", cont_msgs)
        self.assertIsNone(s._advice)  # consumed mid-run via steer(), not left pending

    def test_tokenjuice_command_reducers(self):
        pytest_log = "\n".join([f"tests/test_mod.py::test_ok_{i} PASSED [{i}%]" for i in range(1, 51)]) + (
            "\n=== FAILURES ===\n___ test_broken ___\nE   AssertionError: 1 != 2\n=== 1 failed, 50 passed in 0.4s ==="
        )
        out_py, kind_py = output.reduce_command_output("pytest -v", pytest_log)
        self.assertEqual(kind_py, "pytest")
        self.assertIn("AssertionError: 1 != 2", out_py)
        self.assertIn("1 failed, 50 passed", out_py)
        self.assertIn("50 passing test line(s) collapsed", out_py)
        self.assertLess(len(out_py), len(pytest_log) // 2)

        git_log = "\n".join([
            "On branch main",
            '(use "git add <file>..." to update what will be committed)',
            "Receiving objects: 10% (10/100)",
            "Receiving objects: 50% (50/100)",
            "Receiving objects: 100% (100/100)",
            "\tmodified:   src/pi/gateway.py",
            "fatal: remote origin rejected",
        ])
        out_git, kind_git = output.reduce_command_output("git pull", git_log)
        self.assertEqual(kind_git, "git")
        self.assertIn("src/pi/gateway.py", out_git)
        self.assertIn("fatal: remote origin rejected", out_git)
        self.assertNotIn("use \"git add", out_git)

        cargo_log = "\n".join([f"   Compiling crate_{i} v0.1.0" for i in range(20)]) + "\nerror[E0308]: mismatched types\n"
        out_cargo, kind_cargo = output.reduce_command_output("cargo test", cargo_log)
        self.assertEqual(kind_cargo, "cargo")
        self.assertIn("error[E0308]: mismatched types", out_cargo)
        self.assertIn("20 build step(s) collapsed", out_cargo)

        npm_log = "\n".join([f"npm http fetch GET 200 https://reg/{i}" for i in range(20)]) + "\nnpm ERR! code ELIFECYCLE\n"
        out_npm, kind_npm = output.reduce_command_output("pnpm install", npm_log)
        self.assertEqual(kind_npm, "pnpm")
        self.assertIn("ERR! code ELIFECYCLE", out_npm)

        docker_log = "\n".join([f"#1 [{i}/20] RUN echo {i}" for i in range(1, 21)]) + "\nERROR: failed to solve\n"
        out_dk, kind_dk = output.reduce_command_output("docker build .", docker_log)
        self.assertEqual(kind_dk, "docker")
        self.assertIn("ERROR: failed to solve", out_dk)

    def test_trajectory_export_redacts_joins_and_indexes(self):
        (self.agent / "secrets.txt").write_text("MY_TOKEN=supersecretvalue12345\n", encoding="utf-8")
        s = self.session(capabilities=["tracing"], no_session=False)
        Faux.queue = [{"text": "leaked supersecretvalue12345 and ghp_" + "a1B2" * 9}]
        s.prompt("run something")
        tracing.score_trace(s, name="quality", value=1.0)

        res = trajectory.export_trajectory_bundle(self.agent)
        zip_path = Path(res["path"])
        self.assertTrue(zip_path.is_file())
        self.assertTrue(res["redacted"])
        self.assertGreaterEqual(res["redaction_count"], 2)
        self.assertGreaterEqual(res["counts"]["traces"], 1)
        self.assertEqual(res["counts"]["scores"], 1)

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            self.assertTrue({"manifest.json", "warnings.json", "trajectory.json", "session.jsonl", "traces.jsonl"} <= names)
            raw_traj = zf.read("trajectory.json").decode("utf-8")
            self.assertNotIn("supersecretvalue12345", raw_traj)
            self.assertIn("[REDACTED:MY_TOKEN]", raw_traj)
            self.assertIn("[REDACTED:GITHUB_TOKEN]", raw_traj)

        with sqlite3.connect(self.agent / "trajectories.sqlite") as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            rows = conn.execute("SELECT id, session_id FROM trajectory_bundles").fetchall()
        self.assertEqual(mode.lower(), "wal")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], res["id"])

        # CLI list / inspect / prune
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(trajectory.cli(["list"], self.agent), 0)
            self.assertEqual(trajectory.cli(["inspect", str(zip_path)], self.agent), 0)
            self.assertEqual(trajectory.cli(["prune", "--keep", "0"], self.agent), 0)
        self.assertFalse(zip_path.exists())


if __name__ == "__main__":
    unittest.main()
