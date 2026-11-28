"""More gateway channels: Slack and Discord (by polling, no websocket library needed), and channel plugins.

    "channels": {
      "slack":   {"type": "slack",   "token": "$SLACK_BOT_TOKEN",   "channels": ["C0123456789"], "interval": 3},
      "discord": {"type": "discord", "token": "$DISCORD_BOT_TOKEN", "channels": ["1234567890"],  "interval": 3}
    }

Both read new messages in the listed channel ids every `interval` seconds through the services' HTTP APIs and
answer in the same channel. Only messages written after the gateway started are answered, and the bot's own
messages are skipped. The Slack bot needs `channels:history` (or `groups:history` / `im:history`) and `chat:write`;
the Discord bot needs the Message Content intent and permission to read and send in the channel. With
`"mention_only": true` the bot answers only messages that mention it. Polling costs one request per channel per
interval; for busy workspaces raise the interval. Not tried against the live services.

Channel plugins: every `<agent-dir>/channels/*.py` is imported when the gateway starts. A plugin either calls
`register_channel("name", factory)` (passed into its namespace) or defines `CHANNELS = {"name": factory}`, where
`factory(cfg)` returns an object with `poll(timeout) -> [Inbound]`, `send(chat, text)` and optionally `typing(chat)`
and `close()`. `Channel` and `Inbound` are in its namespace too. This is the slot for what Hermes calls platform
plugins and OpenClaw calls channel plugins. Hermes platform plugins themselves also load unchanged, as channel
type `hermes:<name>` (see hermes_platforms.py).
"""
from __future__ import annotations

import base64
import http.server
import json
import queue
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

MAX_SLACK, MAX_DISCORD, MAX_WHATSAPP, MAX_MATRIX, MAX_SIGNAL = 3500, 1900, 4000, 8000, 4000


def _chunks(text: str, size: int) -> List[str]:
    return [text[i:i + size] for i in range(0, len(text), size)] or ["(empty)"]


def _build_ssl_context(cfg: Dict[str, Any]) -> Optional[ssl.SSLContext]:
    ca = cfg.get("ca")
    verify = cfg.get("ssl_verify", True)
    if ca:
        return ssl.create_default_context(cafile=str(ca))
    if verify is False:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return None


def _drain_queue(q: "queue.Queue[Any]", timeout: float) -> List[Any]:
    try:
        first = q.get(timeout=max(0.01, timeout))
    except queue.Empty:
        return []
    out = [first]
    while not q.empty():
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            break
    return out


def _make(gw: Any) -> Dict[str, Any]:
    Channel, Inbound, resolve_secret = gw.Channel, gw.Inbound, gw.resolve_secret

    class PollingChannel(Channel):
        def __init__(self, cfg: Dict[str, Any], default_base: str, require_channels: bool = True):
            self.token = resolve_secret(cfg.get("token"))
            if not self.token:
                raise ValueError(f"{self.name}: token is missing")
            self.ids = [str(c) for c in cfg.get("channels") or []]
            if require_channels and not self.ids:
                raise ValueError(f"{self.name}: list the channel ids to read in \"channels\"")
            self.base = str(cfg.get("api_base") or default_base).rstrip("/")
            self.interval = max(0.05, float(cfg.get("interval") or 3))
            self.mention_only = bool(cfg.get("mention_only"))
            self.cursor: Dict[str, str] = {}
            self.me: Optional[str] = None
            self.error = ""

        def _request(self, method: str, url: str, body: Optional[Dict[str, Any]] = None,
                     headers: Optional[Dict[str, str]] = None) -> Any:
            hdrs = {"Authorization": self._auth(), "Content-Type": "application/json; charset=utf-8",
                    "User-Agent": "omni-gateway (https://github.com, 1.0)"}
            if headers:
                hdrs.update(headers)
            req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                         method=method, headers=hdrs)
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else None

        def poll(self, timeout: float) -> List[Any]:
            time.sleep(min(self.interval, max(0.05, timeout)))
            out: List[Any] = []
            for cid in self.ids:
                try:
                    out += self._read(cid)
                    self.error = ""
                except (urllib.error.URLError, OSError, RuntimeError, ValueError, KeyError) as e:
                    self.error = f"{cid}: {getattr(e, 'reason', e)}"
            return out

    class SlackChannel(PollingChannel):
        name = "slack"

        def __init__(self, cfg: Dict[str, Any]):
            transport = str(cfg.get("transport") or "polling").lower()
            self._ws_mode = transport in ("websocket", "socket_mode", "socket", "ws")
            super().__init__(cfg, "https://slack.com/api", require_channels=not self._ws_mode)
            self.started = f"{time.time():.6f}"
            self.app_token = resolve_secret(cfg.get("app_token") or cfg.get("appToken")) or self.token
            self._ws_url = str(cfg.get("ws_url") or cfg.get("socket_url") or "")
            self._ssl_ctx = _build_ssl_context(cfg)
            self._ws_verify = bool(cfg.get("ssl_verify", True))
            self._ws_inbox: "queue.Queue[Any]" = queue.Queue()
            self._stop = threading.Event()
            self._ws_client: Optional[Any] = None
            self._ws_thread: Optional[threading.Thread] = None
            self.me = str(cfg.get("bot_user_id") or "") or None
            if self._ws_mode:
                self._start_socket_mode()

        def _auth(self) -> str:
            return f"Bearer {self.token}"

        def _api(self, method: str, http: str = "GET", body: Optional[Dict[str, Any]] = None,
                 token_override: Optional[str] = None, **query: Any) -> Any:
            url = f"{self.base}/{method}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
            hdrs = {"Authorization": f"Bearer {token_override}"} if token_override else None
            data = self._request(http, url, body, headers=hdrs)
            if not data or not data.get("ok"):
                raise RuntimeError(f"slack {method}: {(data or {}).get('error')}")
            return data

        def _start_socket_mode(self) -> None:
            def loop() -> None:
                while not self._stop.is_set():
                    try:
                        ws_url = self._ws_url
                        if not ws_url:
                            res = self._api("apps.connections.open", "POST", {}, token_override=self.app_token)
                            ws_url = str(res.get("url") or "")
                        if not ws_url:
                            raise RuntimeError("slack apps.connections.open returned no url")
                        ws = gw.ws_connect(ws_url, ssl_context=self._ssl_ctx, verify=self._ws_verify)
                        self._ws_client = ws
                        self.error = ""
                        while not self._stop.is_set():
                            try:
                                op, raw = ws.recv(timeout=0.5, raise_timeout=True)
                            except (TimeoutError, OSError) as exc:
                                if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
                                    continue
                                raise
                            if op is None or op == 0x8:
                                break
                            if op != 0x1:
                                continue
                            pkt = json.loads(raw.decode("utf-8", errors="replace"))
                            if not isinstance(pkt, dict):
                                continue
                            eid = pkt.get("envelope_id")
                            if eid:
                                ws.send_json({"envelope_id": eid})
                            if pkt.get("type") == "disconnect":
                                break
                            if pkt.get("type") == "events_api":
                                ev = (pkt.get("payload") or {}).get("event") or {}
                                if ev.get("type") not in ("message", "app_mention"):
                                    continue
                                if ev.get("subtype") or ev.get("bot_id"):
                                    continue
                                user = str(ev.get("user") or "")
                                if self.me and user == self.me:
                                    continue
                                cid = str(ev.get("channel") or "")
                                if self.ids and cid not in self.ids:
                                    continue
                                text = str(ev.get("text") or "")
                                if not text:
                                    continue
                                tag = f"<@{self.me}>" if self.me else ""
                                if self.mention_only and tag and tag not in text:
                                    continue
                                if tag:
                                    text = text.replace(tag, "").strip()
                                self._ws_inbox.put(Inbound(
                                    "slack", cid, user, text, name=user,
                                    attachments=list(ev.get("files") or []),
                                    thread_id=ev.get("thread_ts"),
                                    message_id=ev.get("ts"),
                                    is_group=ev.get("channel_type") != "im",
                                ))
                    except Exception as e:
                        self.error = f"socket_mode: {e}"
                    finally:
                        if self._ws_client is not None:
                            try:
                                self._ws_client.close()
                            except Exception:
                                pass
                            self._ws_client = None
                    if not self._stop.wait(0.3):
                        continue
                    break

            self._ws_thread = threading.Thread(target=loop, daemon=True, name="omni-gw-slack-ws")
            self._ws_thread.start()

        def poll(self, timeout: float) -> List[Any]:
            if self._ws_mode:
                return _drain_queue(self._ws_inbox, timeout)
            return super().poll(timeout)

        def _read(self, cid: str) -> List[Any]:
            if self.me is None:
                self.me = str(self._api("auth.test").get("user_id") or "")
            data = self._api("conversations.history", channel=cid, oldest=self.cursor.get(cid, self.started), limit=50)
            out = []
            for m in sorted(data.get("messages") or [], key=lambda m: float(m.get("ts") or 0)):
                ts = str(m.get("ts") or "")
                if ts and float(ts) > float(self.cursor.get(cid, self.started)):
                    self.cursor[cid] = ts
                text = str(m.get("text") or "")
                if m.get("subtype") or m.get("bot_id") or not text or m.get("user") == self.me:
                    continue
                tag = f"<@{self.me}>"
                if self.mention_only and tag not in text:
                    continue
                out.append(Inbound(
                    "slack", cid, str(m.get("user") or ""), text.replace(tag, "").strip(),
                    name=str(m.get("user") or ""),
                    attachments=list(m.get("files") or []),
                    thread_id=m.get("thread_ts"),
                    message_id=ts or None,
                    is_group=not str(cid).startswith("D"),
                ))
            return out

        def send(self, chat: str, text: str, thread_id: Optional[str] = None) -> None:
            for part in _chunks(text, MAX_SLACK):
                body: Dict[str, Any] = {"channel": chat, "text": part}
                if thread_id:
                    body["thread_ts"] = thread_id
                self._api("chat.postMessage", "POST", body)

        def edit_message(self, chat: str, message_id: str, text: str) -> Any:
            return self._api("chat.update", "POST", {"channel": chat, "ts": message_id, "text": text[:MAX_SLACK]})

        def react(self, chat: str, message_id: str, emoji: str) -> Any:
            return self._api("reactions.add", "POST", {"channel": chat, "timestamp": message_id, "name": emoji.strip(":")})

        def send_media(self, chat: str, media: Any = None, caption: str = "", **kwargs: Any) -> Any:
            txt = f"{caption}\n{media}".strip() if media else caption
            self.send(chat, txt or "(media)", thread_id=kwargs.get("thread_id"))

        def close(self) -> None:
            self._stop.set()
            if self._ws_client is not None:
                try:
                    self._ws_client.close()
                except Exception:
                    pass
            if self._ws_thread is not None:
                self._ws_thread.join(timeout=2.0)

    class DiscordChannel(PollingChannel):
        name = "discord"

        def __init__(self, cfg: Dict[str, Any]):
            transport = str(cfg.get("transport") or "polling").lower()
            self._ws_mode = transport in ("websocket", "ws", "gateway")
            super().__init__(cfg, "https://discord.com/api/v10", require_channels=not self._ws_mode)
            self._ws_url = str(cfg.get("gateway_url") or cfg.get("ws_url") or "")
            self.intents = int(cfg.get("intents") or (1 | 512 | 4096 | 32768))
            self._ssl_ctx = _build_ssl_context(cfg)
            self._ws_verify = bool(cfg.get("ssl_verify", True))
            self._ws_inbox: "queue.Queue[Any]" = queue.Queue()
            self._stop = threading.Event()
            self._ws_client: Optional[Any] = None
            self._ws_thread: Optional[threading.Thread] = None
            self.me = str(cfg.get("bot_user_id") or "") or None
            if self._ws_mode:
                self._start_gateway_ws()

        def _auth(self) -> str:
            return f"Bot {self.token}"

        def _start_gateway_ws(self) -> None:
            def loop() -> None:
                while not self._stop.is_set():
                    try:
                        ws_url = self._ws_url
                        if not ws_url:
                            info = self._request("GET", f"{self.base}/gateway/bot") or {}
                            ws_url = str(info.get("url") or "").rstrip("/")
                            if ws_url and "?" not in ws_url:
                                ws_url += "/?v=10&encoding=json"
                        if not ws_url:
                            raise RuntimeError("discord /gateway/bot returned no url")
                        ws = gw.ws_connect(ws_url, ssl_context=self._ssl_ctx, verify=self._ws_verify)
                        self._ws_client = ws
                        self.error = ""
                        # OP 10 Hello
                        hello_op, hello_raw = ws.recv(timeout=10.0)
                        if hello_op != 0x1:
                            raise RuntimeError("discord gateway did not send Hello")
                        hello = json.loads(hello_raw.decode("utf-8"))
                        hb_ms = float(((hello.get("d") or {}).get("heartbeat_interval")) or 41250)
                        hb_sec = max(0.05, hb_ms / 1000.0)
                        # OP 2 Identify
                        ws.send_json({
                            "op": 2,
                            "d": {
                                "token": self.token,
                                "intents": self.intents,
                                "properties": {"os": "linux", "browser": "omni", "device": "omni"},
                            },
                        })
                        last_hb = time.monotonic()
                        last_seq: Optional[int] = None
                        while not self._stop.is_set():
                            now = time.monotonic()
                            if now - last_hb >= hb_sec:
                                ws.send_json({"op": 1, "d": last_seq})
                                last_hb = now
                            wait_t = max(0.02, min(0.25, hb_sec - (now - last_hb)))
                            try:
                                op, raw = ws.recv(timeout=wait_t, raise_timeout=True)
                            except (TimeoutError, OSError) as exc:
                                if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
                                    continue
                                raise
                            if op is None or op == 0x8:
                                break
                            if op != 0x1:
                                continue
                            pkt = json.loads(raw.decode("utf-8", errors="replace"))
                            if not isinstance(pkt, dict):
                                continue
                            if pkt.get("s") is not None:
                                last_seq = pkt["s"]
                            gop = pkt.get("op")
                            if gop == 1:
                                ws.send_json({"op": 1, "d": last_seq})
                                last_hb = time.monotonic()
                            elif gop in (7, 9):
                                break
                            elif gop == 0:
                                ev_t = pkt.get("t")
                                d = pkt.get("d") or {}
                                if ev_t == "READY":
                                    uid = str((d.get("user") or {}).get("id") or "")
                                    if uid:
                                        self.me = uid
                                elif ev_t == "MESSAGE_CREATE":
                                    cid = str(d.get("channel_id") or "")
                                    if self.ids and cid not in self.ids:
                                        continue
                                    author = d.get("author") or {}
                                    uid = str(author.get("id") or "")
                                    if author.get("bot") or (self.me and uid == self.me):
                                        continue
                                    text = str(d.get("content") or "")
                                    if not text:
                                        continue
                                    mentioned = bool(self.me and any(str(u.get("id")) == self.me for u in d.get("mentions") or []))
                                    if self.mention_only and not mentioned:
                                        continue
                                    if self.me:
                                        for tag in (f"<@{self.me}>", f"<@!{self.me}>"):
                                            text = text.replace(tag, "")
                                    ref = d.get("message_reference") or {}
                                    self._ws_inbox.put(Inbound(
                                        "discord", cid, uid, text.strip(),
                                        name=str(author.get("username") or ""),
                                        attachments=list(d.get("attachments") or []),
                                        reply_to=str(ref["message_id"]) if ref.get("message_id") else None,
                                        message_id=str(d["id"]) if d.get("id") else None,
                                        is_group=bool(d.get("guild_id")),
                                    ))
                    except Exception as e:
                        self.error = f"websocket: {e}"
                    finally:
                        if self._ws_client is not None:
                            try:
                                self._ws_client.close()
                            except Exception:
                                pass
                            self._ws_client = None
                    if not self._stop.wait(0.3):
                        continue
                    break

            self._ws_thread = threading.Thread(target=loop, daemon=True, name="omni-gw-discord-ws")
            self._ws_thread.start()

        def poll(self, timeout: float) -> List[Any]:
            if self._ws_mode:
                return _drain_queue(self._ws_inbox, timeout)
            return super().poll(timeout)

        def _read(self, cid: str) -> List[Any]:
            if self.me is None:
                self.me = str((self._request("GET", f"{self.base}/users/@me") or {}).get("id") or "")
            if cid not in self.cursor:      # first look: remember the newest message, answer nothing older
                latest = self._request("GET", f"{self.base}/channels/{cid}/messages?limit=1") or []
                self.cursor[cid] = str(latest[0]["id"]) if latest else "0"
                return []
            rows = self._request("GET", f"{self.base}/channels/{cid}/messages?limit=50&after={self.cursor[cid]}") or []
            out = []
            for m in sorted(rows, key=lambda m: int(m["id"])):
                self.cursor[cid] = str(max(int(self.cursor[cid]), int(m["id"])))
                author = m.get("author") or {}
                text = str(m.get("content") or "")
                if author.get("bot") or str(author.get("id")) == self.me or not text:
                    continue
                mentioned = any(str(u.get("id")) == self.me for u in m.get("mentions") or [])
                if self.mention_only and not mentioned:
                    continue
                for tag in (f"<@{self.me}>", f"<@!{self.me}>"):
                    text = text.replace(tag, "")
                ref = m.get("message_reference") or {}
                out.append(Inbound(
                    "discord", cid, str(author.get("id") or ""), text.strip(),
                    name=str(author.get("username") or ""),
                    attachments=list(m.get("attachments") or []),
                    reply_to=str(ref["message_id"]) if ref.get("message_id") else None,
                    message_id=str(m.get("id") or "") or None,
                    is_group=bool(m.get("guild_id")),
                ))
            return out

        def send(self, chat: str, text: str, thread_id: Optional[str] = None) -> None:
            target = thread_id or chat
            for part in _chunks(text, MAX_DISCORD):
                self._request("POST", f"{self.base}/channels/{target}/messages", {"content": part})

        def typing(self, chat: str) -> None:
            try:
                self._request("POST", f"{self.base}/channels/{chat}/typing", {})
            except Exception:
                pass

        def edit_message(self, chat: str, message_id: str, text: str) -> Any:
            return self._request("PATCH", f"{self.base}/channels/{chat}/messages/{message_id}", {"content": text[:MAX_DISCORD]})

        def react(self, chat: str, message_id: str, emoji: str) -> Any:
            enc = urllib.parse.quote(emoji, safe="")
            return self._request("PUT", f"{self.base}/channels/{chat}/messages/{message_id}/reactions/{enc}/@me")

        def send_media(self, chat: str, media: Any = None, caption: str = "", **kwargs: Any) -> Any:
            txt = f"{caption}\n{media}".strip() if media else caption
            self.send(chat, txt or "(media)", thread_id=kwargs.get("thread_id"))

        def close(self) -> None:
            self._stop.set()
            if self._ws_client is not None:
                try:
                    self._ws_client.close()
                except Exception:
                    pass
            if self._ws_thread is not None:
                self._ws_thread.join(timeout=2.0)

    class WhatsAppChannel(Channel):
        """WhatsApp Cloud API (Graph API outbound + webhook inbound queue + optional embedded HTTP webhook)."""
        name = "whatsapp"

        def __init__(self, cfg: Dict[str, Any]):
            self.token = resolve_secret(cfg.get("token"))
            self.phone_number_id = str(cfg.get("phone_number_id") or cfg.get("phoneNumberId") or "").strip()
            if not self.token:
                raise ValueError("whatsapp: token is missing")
            if not self.phone_number_id:
                raise ValueError("whatsapp: phone_number_id is missing")
            self.verify_token = resolve_secret(cfg.get("verify_token") or cfg.get("verifyToken"))
            self.base = str(cfg.get("api_base") or "https://graph.facebook.com/v19.0").rstrip("/")
            self.inbox: "queue.Queue[Any]" = queue.Queue()
            self.error = ""
            self.webhook_server: Optional[http.server.ThreadingHTTPServer] = None
            self.webhook_port: Optional[int] = None
            if cfg.get("webhook_port") is not None:
                self._start_webhook(str(cfg.get("webhook_host") or "127.0.0.1"), int(cfg["webhook_port"]))

        def _start_webhook(self, host: str, port: int) -> None:
            outer = self

            class WH(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, *_a: Any) -> None:
                    pass

                def _reply(self, status: int, body: bytes, ctype: str = "application/json") -> None:
                    self.send_response(status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self) -> None:  # noqa: N802
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    mode = (qs.get("hub.mode") or [""])[0]
                    tok = (qs.get("hub.verify_token") or [""])[0]
                    chal = (qs.get("hub.challenge") or [""])[0]
                    if mode == "subscribe" and (not outer.verify_token or secrets.compare_digest(tok, outer.verify_token)):
                        return self._reply(200, chal.encode("utf-8"), "text/plain")
                    self._reply(403, b'{"error":"forbidden"}')

                def do_POST(self) -> None:  # noqa: N802
                    try:
                        n = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        n = 0
                    raw = self.rfile.read(min(n, 5 * 1024 * 1024)) if n > 0 else b"{}"
                    try:
                        payload = json.loads(raw.decode("utf-8") or "{}")
                    except ValueError:
                        return self._reply(400, b'{"error":"invalid json"}')
                    count = outer.push_webhook(payload)
                    self._reply(200, json.dumps({"ok": True, "queued": count}).encode("utf-8"))

            self.webhook_server = http.server.ThreadingHTTPServer((host, port), WH)
            self.webhook_server.daemon_threads = True
            self.webhook_port = self.webhook_server.server_address[1]
            threading.Thread(target=self.webhook_server.serve_forever, daemon=True, name="omni-gw-whatsapp-wh").start()

        def push_webhook(self, payload: Dict[str, Any]) -> int:
            queued = 0
            for entry in payload.get("entry") or []:
                for chg in entry.get("changes") or []:
                    val = chg.get("value") or {}
                    names: Dict[str, str] = {}
                    for c in val.get("contacts") or []:
                        wa_id = str(c.get("wa_id") or "")
                        prof = (c.get("profile") or {}).get("name") or ""
                        if wa_id and prof:
                            names[wa_id] = str(prof)
                    for m in val.get("messages") or []:
                        sender = str(m.get("from") or "")
                        if not sender:
                            continue
                        mtype = str(m.get("type") or "text")
                        text = ""
                        atts: List[Dict[str, Any]] = []
                        if mtype == "text":
                            text = str((m.get("text") or {}).get("body") or "")
                        elif mtype in ("image", "document", "audio", "video", "voice"):
                            media_obj = m.get(mtype) or {}
                            text = str(media_obj.get("caption") or f"[{mtype}]")
                            atts.append({"type": mtype, **media_obj})
                        elif mtype == "reaction":
                            r_obj = m.get("reaction") or {}
                            emoji = str(r_obj.get("emoji") or "")
                            text = emoji or "[reaction]"
                        ctx = m.get("context") or {}
                        chat = str(m.get("group_id") or sender)
                        self.inbox.put(Inbound(
                            "whatsapp", chat, sender, text,
                            name=names.get(sender, ""),
                            attachments=atts,
                            thread_id=ctx.get("id") if m.get("group_id") else None,
                            reply_to=ctx.get("id"),
                            message_id=str(m.get("id") or "") or None,
                            is_group=bool(m.get("group_id")),
                        ))
                        queued += 1
            return queued

        def _post(self, body: Dict[str, Any]) -> Any:
            req = urllib.request.Request(
                f"{self.base}/{self.phone_number_id}/messages",
                data=json.dumps(body).encode("utf-8"),
                method="POST",
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def poll(self, timeout: float) -> List[Any]:
            return _drain_queue(self.inbox, timeout)

        def send(self, chat: str, text: str, reply_to: Optional[str] = None, thread_id: Optional[str] = None) -> None:
            for part in _chunks(text, MAX_WHATSAPP):
                body: Dict[str, Any] = {
                    "messaging_product": "whatsapp",
                    "to": chat,
                    "type": "text",
                    "text": {"body": part},
                }
                if reply_to or thread_id:
                    body["context"] = {"message_id": reply_to or thread_id}
                self._post(body)

        def send_media(self, chat: str, media: Any = None, caption: str = "", media_type: str = "image", **kwargs: Any) -> Any:
            mtype = str(media_type or "image").lower()
            mval = str(media or "")
            obj: Dict[str, Any] = {"link": mval} if mval.startswith(("http://", "https://")) else {"id": mval}
            if caption and mtype in ("image", "document", "video"):
                obj["caption"] = caption
            return self._post({"messaging_product": "whatsapp", "to": chat, "type": mtype, mtype: obj})

        def react(self, chat: str, message_id: str, emoji: str) -> Any:
            return self._post({
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": chat,
                "type": "reaction",
                "reaction": {"message_id": message_id, "emoji": emoji},
            })

        def close(self) -> None:
            if self.webhook_server is not None:
                self.webhook_server.shutdown()
                self.webhook_server.server_close()
                self.webhook_server = None

    class MatrixChannel(Channel):
        """Matrix Client-Server API (/sync long-poll + /rooms/{roomId}/send/m.room.message)."""
        name = "matrix"

        def __init__(self, cfg: Dict[str, Any]):
            self.token = resolve_secret(cfg.get("token") or cfg.get("access_token"))
            if not self.token:
                raise ValueError("matrix: token (access_token) is missing")
            self.base = str(cfg.get("homeserver") or cfg.get("api_base") or "https://matrix.org").rstrip("/")
            self.rooms = {str(r) for r in cfg.get("rooms") or []}
            self.user_id: Optional[str] = str(cfg.get("user_id") or "") or None
            self.since: Optional[str] = str(cfg.get("since") or "") or None
            self.sync_timeout_ms = int(cfg.get("sync_timeout_ms") or 5000)
            self.skip_initial = bool(cfg.get("skip_initial", False))
            self._seen: set = set()
            self.error = ""

        def _req(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, timeout: float = 20.0) -> Any:
            req = urllib.request.Request(
                f"{self.base}{path}",
                data=json.dumps(body).encode("utf-8") if body is not None else None,
                method=method,
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def _ensure_me(self) -> None:
            if self.user_id is None:
                try:
                    who = self._req("GET", "/_matrix/client/v3/account/whoami", timeout=10.0) or {}
                    self.user_id = str(who.get("user_id") or "")
                except Exception:
                    self.user_id = ""

        def poll(self, timeout: float) -> List[Any]:
            self._ensure_me()
            ms = min(self.sync_timeout_ms, max(50, int(timeout * 1000)))
            params: Dict[str, Any] = {"timeout": ms}
            is_initial = self.since is None
            if self.since:
                params["since"] = self.since
            try:
                data = self._req("GET", "/_matrix/client/v3/sync?" + urllib.parse.urlencode(params), timeout=ms / 1000.0 + 10.0)
                self.error = ""
            except (urllib.error.URLError, OSError, ValueError) as e:
                self.error = f"sync: {getattr(e, 'reason', e)}"
                time.sleep(min(timeout, 0.2))
                return []
            if not isinstance(data, dict):
                return []
            if data.get("next_batch"):
                self.since = str(data["next_batch"])
            if is_initial and self.skip_initial:
                return []
            out: List[Any] = []
            joined = ((data.get("rooms") or {}).get("join") or {})
            for room_id, rdata in joined.items():
                if self.rooms and room_id not in self.rooms:
                    continue
                for ev in ((rdata.get("timeline") or {}).get("events") or []):
                    if ev.get("type") != "m.room.message":
                        continue
                    eid = str(ev.get("event_id") or "")
                    if eid and eid in self._seen:
                        continue
                    if eid:
                        self._seen.add(eid)
                    sender = str(ev.get("sender") or "")
                    if self.user_id and sender == self.user_id:
                        continue
                    content = ev.get("content") or {}
                    msgtype = str(content.get("msgtype") or "m.text")
                    text = str(content.get("body") or "")
                    atts: List[Dict[str, Any]] = []
                    if msgtype in ("m.image", "m.file", "m.audio", "m.video"):
                        atts.append({"type": msgtype[2:], "url": content.get("url"), "body": text})
                    if not text and not atts:
                        continue
                    rel = content.get("m.relates_to") or {}
                    thread_id = rel.get("event_id") if rel.get("rel_type") == "m.thread" else None
                    reply_to = (rel.get("m.in_reply_to") or {}).get("event_id")
                    out.append(Inbound(
                        "matrix", room_id, sender, text or f"[{msgtype}]",
                        name=sender,
                        attachments=atts,
                        thread_id=thread_id,
                        reply_to=reply_to,
                        message_id=eid or None,
                        is_group=True,
                    ))
            return out

        def send(self, chat: str, text: str, thread_id: Optional[str] = None) -> None:
            room_q = urllib.parse.quote(chat, safe="")
            for part in _chunks(text, MAX_MATRIX):
                txn = uuid.uuid4().hex
                body: Dict[str, Any] = {"msgtype": "m.text", "body": part}
                if thread_id:
                    body["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread_id}
                self._req("PUT", f"/_matrix/client/v3/rooms/{room_q}/send/m.room.message/{txn}", body)

        def edit_message(self, chat: str, message_id: str, text: str) -> Any:
            room_q = urllib.parse.quote(chat, safe="")
            txn = uuid.uuid4().hex
            return self._req("PUT", f"/_matrix/client/v3/rooms/{room_q}/send/m.room.message/{txn}", {
                "msgtype": "m.text",
                "body": f"* {text[:MAX_MATRIX]}",
                "m.new_content": {"msgtype": "m.text", "body": text[:MAX_MATRIX]},
                "m.relates_to": {"rel_type": "m.replace", "event_id": message_id},
            })

        def react(self, chat: str, message_id: str, emoji: str) -> Any:
            room_q = urllib.parse.quote(chat, safe="")
            txn = uuid.uuid4().hex
            return self._req("PUT", f"/_matrix/client/v3/rooms/{room_q}/send/m.reaction/{txn}", {
                "m.relates_to": {"rel_type": "m.annotation", "event_id": message_id, "key": emoji},
            })

        def typing(self, chat: str) -> None:
            self._ensure_me()
            if not self.user_id:
                return
            try:
                room_q = urllib.parse.quote(chat, safe="")
                user_q = urllib.parse.quote(self.user_id, safe="")
                self._req("PUT", f"/_matrix/client/v3/rooms/{room_q}/typing/{user_q}", {"typing": True, "timeout": 10000}, timeout=5.0)
            except Exception:
                pass

    class SignalChannel(Channel):
        """Signal via `signal-cli` REST bridge (/v1/receive, /v2/send) or JSON-RPC (/api/v1/rpc)."""
        name = "signal"

        def __init__(self, cfg: Dict[str, Any]):
            self.account = str(cfg.get("account") or cfg.get("number") or "").strip()
            if not self.account:
                raise ValueError("signal: account (phone number) is missing")
            self.base = str(cfg.get("api_base") or cfg.get("url") or "http://127.0.0.1:8080").rstrip("/")
            self.token = resolve_secret(cfg.get("token"))
            self.transport = str(cfg.get("transport") or "rest").lower()
            self.interval = max(0.05, float(cfg.get("interval") or 0.5))
            self.error = ""

        def _req(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
            hdrs = {"Content-Type": "application/json"}
            if self.token:
                hdrs["Authorization"] = f"Bearer {self.token}"
            req = urllib.request.Request(
                f"{self.base}{path}",
                data=json.dumps(body).encode("utf-8") if body is not None else None,
                method=method,
                headers=hdrs,
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else None

        def poll(self, timeout: float) -> List[Any]:
            time.sleep(min(self.interval, max(0.02, timeout)))
            try:
                if self.transport == "jsonrpc":
                    resp = self._req("POST", "/api/v1/rpc", {
                        "jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "receive", "params": {"account": self.account}
                    }) or {}
                    rows = resp.get("result") or []
                else:
                    acct_q = urllib.parse.quote(self.account, safe="")
                    rows = self._req("GET", f"/v1/receive/{acct_q}") or []
                self.error = ""
            except (urllib.error.URLError, OSError, ValueError) as e:
                self.error = f"receive: {getattr(e, 'reason', e)}"
                return []
            out: List[Any] = []
            for item in rows if isinstance(rows, list) else []:
                env = item.get("envelope") if isinstance(item, dict) and "envelope" in item else item
                if not isinstance(env, dict):
                    continue
                dm = env.get("dataMessage") or {}
                if not isinstance(dm, dict):
                    continue
                sender = str(env.get("sourceNumber") or env.get("source") or "")
                if not sender or sender == self.account:
                    continue
                text = str(dm.get("message") or "")
                atts = list(dm.get("attachments") or [])
                if not text and not atts:
                    continue
                ginfo = dm.get("groupInfo") or {}
                gid = str(ginfo.get("groupId") or "")
                chat = gid or sender
                quote = dm.get("quote") or {}
                out.append(Inbound(
                    "signal", chat, sender, text or "[attachment]",
                    name=str(env.get("sourceName") or sender),
                    attachments=atts,
                    reply_to=str(quote["id"]) if quote.get("id") is not None else None,
                    message_id=str(dm.get("timestamp") or env.get("timestamp") or "") or None,
                    is_group=bool(gid),
                ))
            return out

        def send(self, chat: str, text: str) -> None:
            for part in _chunks(text, MAX_SIGNAL):
                if self.transport == "jsonrpc":
                    self._req("POST", "/api/v1/rpc", {
                        "jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "send",
                        "params": {"account": self.account, "recipient": [chat], "message": part},
                    })
                else:
                    self._req("POST", "/v2/send", {"message": part, "number": self.account, "recipients": [chat]})

        def react(self, chat: str, message_id: str, emoji: str) -> Any:
            acct_q = urllib.parse.quote(self.account, safe="")
            ts = int(message_id) if str(message_id).isdigit() else message_id
            return self._req("POST", f"/v1/reactions/{acct_q}", {
                "reaction": emoji, "recipient": chat, "target_author": chat, "timestamp": ts,
            })

        def send_media(self, chat: str, media: Any = None, caption: str = "", **kwargs: Any) -> Any:
            att_list: List[str] = []
            if media:
                p = Path(str(media))
                if p.is_file():
                    att_list.append(base64.b64encode(p.read_bytes()).decode("ascii"))
                else:
                    att_list.append(str(media))
            return self._req("POST", "/v2/send", {
                "message": caption or "", "number": self.account, "recipients": [chat], "base64_attachments": att_list,
            })

    return {
        "slack": SlackChannel,
        "discord": DiscordChannel,
        "whatsapp": WhatsAppChannel,
        "matrix": MatrixChannel,
        "signal": SignalChannel,
    }


def install(gw: Any) -> None:
    """Called by gateway.py once its base classes exist."""
    for name, factory in _make(gw).items():
        gw.CHANNEL_TYPES.setdefault(name, factory)


def load_plugins(gw: Any, agent_dir: Any) -> List[str]:
    """Import <agent-dir>/channels/*.py. Returns problems (one line each)."""
    problems: List[str] = []
    folder = Path(agent_dir) / "channels"
    for path in sorted(folder.glob("*.py")) if folder.is_dir() else []:   # (edited for Hermes platforms: no early return)
        if path.name.startswith("_"):
            continue
        ns: Dict[str, Any] = {"__name__": f"omni_channel_{path.stem}", "__file__": str(path), "register_channel": gw.register_channel,
                              "Channel": gw.Channel, "Inbound": gw.Inbound}
        try:
            exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), ns)
            table = ns.get("CHANNELS")
            if isinstance(table, dict):
                for name, factory in table.items():
                    gw.register_channel(str(name), factory)
        except Exception as e:
            problems.append(f"channel plugin {path.name}: {type(e).__name__}: {e}")
    # --- Hermes platform plugins as `hermes:<name>` channel types (see hermes_platforms.py) -------------------
    try:
        from . import hermes_platforms
        problems += hermes_platforms.install(gw, agent_dir)
    except Exception as e:
        problems.append(f"hermes platform plugins: {type(e).__name__}: {e}")
    # --- end Hermes platform plugins ------------------------------------------------------------------------------
    return problems
