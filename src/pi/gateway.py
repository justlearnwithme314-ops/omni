"""`omni gateway`: talk to Omni from chat apps (OpenClaw's gateway, Hermes' messaging platforms).

The gateway is a long-running frontend. Every conversation (one Telegram chat, one HTTP client id) gets its own
`AgentSession` with its own session file, so context survives restarts and conversations never mix.

Configuration: `<agent-dir>/gateway.json`

    {
      "profile": "assistant",                    profile for gateway sessions (default: the active profile)
      "cwd": "D:/work/notes",                    working directory for them (default: where the gateway was started)
      "channels": {
        "telegram": {"token": "$TELEGRAM_BOT_TOKEN", "allow": [123456789]},
        "http":     {"port": 18790, "token": "choose-a-secret"}
      }
    }

Access: only senders in `allow` are answered. Anyone else gets a one-time pairing code; `omni gateway approve
<code>` on this machine adds them (OpenClaw's DM pairing). The HTTP channel requires its bearer token and listens
on 127.0.0.1 only.

In a chat: `/new` starts a fresh conversation, `/status` shows model, profile and context use, `/stop` interrupts
the current run. Everything else goes to the agent.

Channels are pluggable: `register_channel("name", factory)` adds one; a channel implements `poll()` and `send()`.
Commands: `omni gateway` (run), `omni gateway status`, `omni gateway approve <code>`.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import http.server
import json
import os
import queue
import secrets
import socket
import sqlite3
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

MAX_CHUNK = 3900
PAIRING_TTL = 3600
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_FRAME = 16 * 1024 * 1024


# ------------------------------------------------------------------------------------------- RFC 6455 WebSocket
def ws_accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key.strip() + WS_GUID).encode("ascii")).digest()).decode("ascii")


def _read_exact(stream: Any, n: int) -> bytes:
    if n <= 0:
        return b""
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.recv(n - len(buf)) if hasattr(stream, "recv") else stream.read(n - len(buf))
        if not chunk:
            raise EOFError("WebSocket connection closed")
        buf.extend(chunk)
    return bytes(buf)


def ws_write_frame(sock: Any, opcode: int, payload: bytes = b"", mask: bool = False,
                   write_lock: Optional[threading.Lock] = None) -> None:
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    b1 = 0x80 | (opcode & 0x0F)
    n = len(payload)
    mask_bit = 0x80 if mask else 0x00
    if n <= 125:
        hdr = bytes([b1, mask_bit | n])
    elif n <= 65535:
        hdr = bytes([b1, mask_bit | 126]) + struct.pack("!H", n)
    else:
        hdr = bytes([b1, mask_bit | 127]) + struct.pack("!Q", n)
    if mask:
        key = os.urandom(4)
        masked = bytes(b ^ key[i & 3] for i, b in enumerate(payload))
        frame = hdr + key + masked
    else:
        frame = hdr + payload
    if write_lock is not None:
        with write_lock:
            sock.sendall(frame)
    else:
        sock.sendall(frame)


def _ws_read_single(reader: Any) -> Tuple[bool, int, bytes]:
    b1, b2 = _read_exact(reader, 2)
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    is_masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _read_exact(reader, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(reader, 8))[0]
    if length > MAX_WS_FRAME:
        raise ValueError(f"WebSocket frame too large: {length}")
    mask_key = _read_exact(reader, 4) if is_masked else b""
    payload = _read_exact(reader, length) if length else b""
    if is_masked and mask_key:
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return fin, opcode, payload


def ws_read_frame(reader: Any, sock: Any = None, write_lock: Optional[threading.Lock] = None,
                  client_mask: bool = False, raise_timeout: bool = False) -> Tuple[Optional[int], bytes]:
    """Read one complete RFC 6455 message (assembling fragments, auto-ponging pings)."""
    msg_opcode: Optional[int] = None
    chunks: List[bytes] = []
    while True:
        try:
            fin, opcode, payload = _ws_read_single(reader)
        except (socket.timeout, TimeoutError):
            if raise_timeout and not chunks:
                raise
            return None, b""
        except (EOFError, OSError, ValueError):
            return None, b""
        if opcode == 0x8:  # close
            return 0x8, payload
        if opcode == 0x9:  # ping -> pong
            if sock is not None:
                try:
                    ws_write_frame(sock, 0xA, payload, mask=client_mask, write_lock=write_lock)
                except OSError:
                    return None, b""
            continue
        if opcode == 0xA:  # pong
            continue
        if opcode != 0x0:
            msg_opcode = opcode
            chunks = [payload]
        else:
            chunks.append(payload)
        if fin:
            return msg_opcode, b"".join(chunks)


class WebSocketClient:
    """Pure-stdlib RFC 6455 WebSocket client (supports ws:// and wss://)."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self._write_lock = threading.Lock()
        self._closed = False

    def send_text(self, text: str) -> None:
        ws_write_frame(self.sock, 0x1, text.encode("utf-8"), mask=True, write_lock=self._write_lock)

    def send_bytes(self, data: bytes) -> None:
        ws_write_frame(self.sock, 0x2, data, mask=True, write_lock=self._write_lock)

    def send_json(self, obj: Any) -> None:
        self.send_text(json.dumps(obj, ensure_ascii=False))

    def ping(self, data: bytes = b"") -> None:
        ws_write_frame(self.sock, 0x9, data, mask=True, write_lock=self._write_lock)

    def recv(self, timeout: Optional[float] = None, raise_timeout: bool = False) -> Tuple[Optional[int], bytes]:
        old = self.sock.gettimeout()
        if timeout is not None:
            self.sock.settimeout(timeout)
        try:
            return ws_read_frame(self.sock, sock=self.sock, write_lock=self._write_lock,
                                 client_mask=True, raise_timeout=raise_timeout)
        finally:
            if timeout is not None:
                try:
                    self.sock.settimeout(old)
                except OSError:
                    pass

    def recv_text(self, timeout: Optional[float] = None) -> Optional[str]:
        op, data = self.recv(timeout=timeout)
        if op is None or op == 0x8:
            return None
        return data.decode("utf-8", errors="replace")

    def recv_json(self, timeout: Optional[float] = None) -> Any:
        txt = self.recv_text(timeout=timeout)
        if txt is None:
            return None
        return json.loads(txt)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            ws_write_frame(self.sock, 0x8, b"", mask=True, write_lock=self._write_lock)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def ws_connect(url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 15.0,
               ssl_context: Optional[ssl.SSLContext] = None, verify: bool = True) -> WebSocketClient:
    """Connect to a ws:// or wss:// endpoint via pure stdlib sockets + RFC 6455 handshake."""
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("ws", "wss"):
        raise ValueError(f"unsupported WebSocket scheme: {url}")
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "wss" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query

    raw_sock = socket.create_connection((host, port), timeout=timeout)
    sock: socket.socket = raw_sock
    try:
        if scheme == "wss":
            if ssl_context is None:
                ssl_context = ssl.create_default_context()
                if not verify:
                    ssl_context.check_hostname = False
                    ssl_context.verify_mode = ssl.CERT_NONE
            sock = ssl_context.wrap_socket(raw_sock, server_hostname=host)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_hdr = f"{host}:{port}" if parsed.port else host
        req_headers = {
            "Host": host_hdr,
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": ws_key,
            "Sec-WebSocket-Version": "13",
        }
        for k, v in (headers or {}).items():
            req_headers[k] = v
        lines = [f"GET {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in req_headers.items()] + ["", ""]
        sock.sendall("\r\n".join(lines).encode("ascii"))

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            ch = sock.recv(1)
            if not ch:
                raise ConnectionError("WebSocket server closed before handshake completed")
            buf.extend(ch)
            if len(buf) > 32768:
                raise ValueError("WebSocket handshake response header too large")
        head_text = buf.decode("utf-8", errors="replace")
        head_lines = head_text.split("\r\n")
        status_line = head_lines[0]
        parts = status_line.split(" ", 2)
        status_code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        if status_code != 101:
            raise ConnectionError(f"WebSocket upgrade rejected: {status_line}")
        resp_hdrs: Dict[str, str] = {}
        for ln in head_lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                resp_hdrs[k.strip().lower()] = v.strip()
        expected = ws_accept_key(ws_key)
        if resp_hdrs.get("sec-websocket-accept") != expected:
            raise ConnectionError("WebSocket handshake Sec-WebSocket-Accept mismatch")
        sock.settimeout(None)
        return WebSocketClient(sock)
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


@dataclass
class Inbound:
    channel: str
    chat: str                 # conversation id within the channel
    sender: str               # who wrote (for the allowlist)
    text: str
    name: str = ""
    reply: Optional[Callable[[str], None]] = None   # channels that answer in the same request (HTTP) set this
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    thread_id: Optional[str] = None
    reply_to: Optional[str] = None
    reactions: List[str] = field(default_factory=list)
    message_id: Optional[str] = None
    is_group: bool = False
    account: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


class Channel:
    name = "channel"

    def poll(self, timeout: float) -> List[Inbound]:
        raise NotImplementedError

    def send(self, chat: str, text: str) -> None:
        raise NotImplementedError

    def typing(self, chat: str) -> None:
        pass

    def edit_message(self, chat: str, message_id: str, text: str) -> Any:
        pass

    def react(self, chat: str, message_id: str, emoji: str) -> Any:
        pass

    def send_media(self, chat: str, media: Any = None, caption: str = "", **kwargs: Any) -> Any:
        pass

    def close(self) -> None:
        pass


def resolve_secret(value: Any) -> str:
    v = str(value or "")
    return os.environ.get(v[1:], "") if v.startswith("$") else v


# ------------------------------------------------------------------------------------------- telegram
class TelegramChannel(Channel):
    name = "telegram"

    def __init__(self, cfg: Dict[str, Any]):
        self.token = resolve_secret(cfg.get("token"))
        if not self.token:
            raise ValueError("telegram: token is missing (set it, or \"$TELEGRAM_BOT_TOKEN\" with the variable defined)")
        self.base = str(cfg.get("api_base") or "https://api.telegram.org").rstrip("/")
        self.offset = 0

    def _call(self, method: str, params: Dict[str, Any], timeout: float = 30.0) -> Any:
        req = urllib.request.Request(f"{self.base}/bot{self.token}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        if not data.get("ok"):
            raise RuntimeError(f"telegram {method}: {data.get('description')}")
        return data.get("result")

    def poll(self, timeout: float) -> List[Inbound]:
        try:
            updates = self._call("getUpdates", {"offset": self.offset, "timeout": int(timeout), "allowed_updates": ["message"]},
                                 timeout=timeout + 10)
        except (urllib.error.URLError, OSError, RuntimeError, ValueError):
            time.sleep(min(timeout, 2.0))
            return []
        out = []
        for u in updates or []:
            self.offset = max(self.offset, int(u.get("update_id", 0)) + 1)
            m = u.get("message") or {}
            text = m.get("text") or m.get("caption") or ""
            atts: List[Dict[str, Any]] = []
            for kind in ("document", "audio", "voice", "video"):
                if isinstance(m.get(kind), dict):
                    atts.append({"type": kind, **m[kind]})
            if isinstance(m.get("photo"), list) and m["photo"]:
                atts.append({"type": "photo", **m["photo"][-1]})
            if (not text and not atts) or not m.get("chat"):
                continue
            who = m.get("from") or {}
            chat_obj = m["chat"]
            is_group = str(chat_obj.get("type") or "") in ("group", "supergroup")
            reply_msg = m.get("reply_to_message") or {}
            out.append(Inbound(
                "telegram",
                str(chat_obj["id"]),
                str(who.get("id") or chat_obj["id"]),
                text or "[media attachment]",
                name=who.get("username") or who.get("first_name") or "",
                attachments=atts,
                thread_id=str(m["message_thread_id"]) if m.get("message_thread_id") is not None else None,
                reply_to=str(reply_msg["message_id"]) if reply_msg.get("message_id") is not None else None,
                message_id=str(m["message_id"]) if m.get("message_id") is not None else None,
                is_group=is_group,
            ))
        return out

    def send(self, chat: str, text: str) -> None:
        for i in range(0, len(text) or 1, MAX_CHUNK):
            self._call("sendMessage", {"chat_id": chat, "text": text[i:i + MAX_CHUNK] or "(empty)"})

    def typing(self, chat: str) -> None:
        try:
            self._call("sendChatAction", {"chat_id": chat, "action": "typing"}, timeout=10)
        except Exception:
            pass

    def edit_message(self, chat: str, message_id: str, text: str) -> Any:
        return self._call("editMessageText", {"chat_id": chat, "message_id": int(message_id) if str(message_id).isdigit() else message_id,
                                              "text": text[:MAX_CHUNK]})

    def react(self, chat: str, message_id: str, emoji: str) -> Any:
        return self._call("setMessageReaction", {"chat_id": chat, "message_id": int(message_id) if str(message_id).isdigit() else message_id,
                                                 "reaction": [{"type": "emoji", "emoji": emoji}]})

    def send_media(self, chat: str, media: Any = None, caption: str = "", **kwargs: Any) -> Any:
        method = "sendPhoto" if str(kwargs.get("media_type") or "").lower() == "photo" else "sendDocument"
        field_name = "photo" if method == "sendPhoto" else "document"
        params: Dict[str, Any] = {"chat_id": chat, field_name: str(media)}
        if caption:
            params["caption"] = caption[:1024]
        return self._call(method, params)


# ------------------------------------------------------------------------------------------- http
class HttpChannel(Channel):
    """POST /message {"chat": "...", "text": "..."} with `Authorization: Bearer <token>` -> {"reply": "..."}.
    Also upgrades GET /ws with bearer auth when attached to a GatewayControlWS hub."""
    name = "http"

    def __init__(self, cfg: Dict[str, Any]):
        self.token = resolve_secret(cfg.get("token"))
        self.agent_dir = Path(cfg.get("_agent_dir") or ".")
        if not self.token:
            raise ValueError("http: a token is required (requests must send it as a bearer token)")
        self.inbox: "queue.Queue[Inbound]" = queue.Queue()
        self.ws_hub: Optional[Any] = None
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: Any) -> None:
                pass

            def _json(self, status: int, obj: Dict[str, Any], close: bool = False) -> None:
                body = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if close:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(body)

            def _drain_body(self) -> int:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = 0
                if n > 0:
                    try:
                        self.rfile.read(min(n, 1024 * 1024))
                    except Exception:
                        pass
                return n

            def _auth_ok(self) -> bool:
                auth = self.headers.get("Authorization", "")
                if secrets.compare_digest(auth, f"Bearer {outer.token}"):
                    return True
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                qtok = (qs.get("token") or [""])[0]
                return bool(qtok) and secrets.compare_digest(qtok, outer.token)

            def do_GET(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                if path == "/health":
                    return self._json(200, {"status": "ok", "app": "omni-gateway"})
                if path == "/ws" and str(self.headers.get("Upgrade") or "").lower() == "websocket":
                    if not self._auth_ok():
                        self._drain_body()
                        return self._json(401, {"error": "bad or missing bearer token"}, close=True)
                    ws_key = self.headers.get("Sec-WebSocket-Key", "")
                    if not ws_key:
                        return self._json(400, {"error": "missing Sec-WebSocket-Key"}, close=True)
                    if outer.ws_hub is None:
                        return self._json(503, {"error": "control plane not attached"}, close=True)
                    outer.ws_hub.handle_upgrade(self, ws_key)
                    return
                self._json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                if path.startswith("/nodes/") and "/v1/" in path:
                    if not secrets.compare_digest(self.headers.get("Authorization", ""), f"Bearer {outer.token}"):
                        self._drain_body()
                        return self._json(401, {"error": "bad or missing bearer token"}, close=True)
                    try:
                        n = int(self.headers.get("Content-Length") or 0)
                        raw = self.rfile.read(n).decode("utf-8") if n else "{}"
                        payload = json.loads(raw or "{}")
                    except (ValueError, UnicodeDecodeError):
                        return self._json(400, {"error": "body must be JSON"})
                    if outer.ws_hub is None:
                        return self._json(503, {"error": "node hub not attached"})
                    rest = path[len("/nodes/"):]
                    node_name, _, ep = rest.partition("/")
                    endpoint = "/" + ep
                    status, resp = outer.ws_hub.forward_node_http(node_name, endpoint, payload)
                    return self._json(status, resp)

                if path not in ("/message", "/signal"):
                    self._drain_body()
                    return self._json(404, {"error": "not found"})
                if not secrets.compare_digest(self.headers.get("Authorization", ""), f"Bearer {outer.token}"):
                    self._drain_body()
                    return self._json(401, {"error": "bad or missing bearer token"})
                if path == "/signal":  # wake jobs waiting `on <name>` (webhooks, CI, other programs)
                    try:
                        n = int(self.headers.get("Content-Length") or 0)
                        data = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                        from .caps.scheduler import send_signal
                        waiting = send_signal(outer.agent_dir, str(data["name"]), str(data.get("payload") or ""))
                    except (ValueError, KeyError, TypeError) as e:
                        return self._json(400, {"error": f"body must be JSON with a valid `name`: {e}"})
                    return self._json(200, {"queued": True, "waiting_jobs": waiting})
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    data = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                    text, chat = str(data["text"]), str(data.get("chat") or "default")
                except (ValueError, KeyError, TypeError):
                    return self._json(400, {"error": "body must be JSON with a `text` field"})
                done, box = threading.Event(), {}

                def reply(t: str) -> None:
                    box["reply"] = t
                    done.set()
                outer.inbox.put(Inbound(
                    "http",
                    chat,
                    str(data.get("sender") or "http"),
                    text,
                    name=str(data.get("name") or ""),
                    reply=reply,
                    attachments=list(data.get("attachments") or []),
                    thread_id=data.get("thread_id"),
                    reply_to=data.get("reply_to"),
                    message_id=data.get("message_id"),
                    is_group=bool(data.get("is_group", False)),
                ))
                if not done.wait(float(data.get("timeout") or 600)):
                    return self._json(504, {"error": "the agent did not answer in time"})
                self._json(200, {"reply": box.get("reply", "")})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", int(cfg.get("port") or 18790)), H)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True, name="omni-gateway-http").start()

    def poll(self, timeout: float) -> List[Inbound]:
        try:
            first = self.inbox.get(timeout=timeout)
        except queue.Empty:
            return []
        out = [first]
        while not self.inbox.empty():
            out.append(self.inbox.get_nowait())
        return out

    def send(self, chat: str, text: str) -> None:
        pass  # replies travel back in the HTTP response

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class WebhookChannel(Channel):
    """Outbound only: post messages to an incoming-webhook URL (Slack, Discord, Teams, or your own endpoint).
    Use it as a delivery target for scheduled jobs: `deliver: "alerts:any"` with a channel named `alerts`.

        "alerts": {"type": "webhook", "url": "$SLACK_WEBHOOK_URL", "format": "slack" | "discord" | "json"}
    """
    name = "webhook"

    def __init__(self, cfg: Dict[str, Any]):
        self.url = resolve_secret(cfg.get("url"))
        if not self.url.startswith(("http://", "https://")):
            raise ValueError("webhook: url is missing or not an http(s) URL")
        self.format = str(cfg.get("format") or ("discord" if "discord" in self.url else "slack"))

    def poll(self, timeout: float) -> List[Inbound]:
        time.sleep(min(timeout, 5.0))
        return []

    def send(self, chat: str, text: str) -> None:
        body = {"content": text[:1900]} if self.format == "discord" else {"text": text} if self.format == "slack" else {"chat": chat, "text": text}
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()


CHANNEL_TYPES: Dict[str, Callable[[Dict[str, Any]], Channel]] = {"telegram": TelegramChannel, "http": HttpChannel,
                                                                "webhook": WebhookChannel}


def register_channel(name: str, factory: Callable[[Dict[str, Any]], Channel]) -> None:
    CHANNEL_TYPES[name] = factory


def _install_more_channels() -> None:
    import sys
    from . import gateway_channels
    gateway_channels.install(sys.modules[__name__])   # slack, discord, whatsapp, matrix, signal


# ------------------------------------------------------------------------------------------- durable ingress queue
class IngressQueue:
    """Durable SQLite WAL ingress queue with dedup, burst coalescing, and per-sender token-bucket rate limiting."""

    def __init__(self, db_path: Path, coalesce_ms: int = 0, rate_limit: Any = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.coalesce_ms = max(0, int(coalesce_ms or 0))
        self.rate_limit = rate_limit
        with self._db(init=True) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS ingress_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedup_key TEXT,
                    channel TEXT NOT NULL,
                    chat TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL,
                    available_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_ingress_status_avail ON ingress_messages(status, available_at);
                CREATE TABLE IF NOT EXISTS dedup_seen (
                    dedup_key TEXT PRIMARY KEY,
                    seen_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rate_buckets (
                    bucket_key TEXT PRIMARY KEY,
                    tokens REAL NOT NULL,
                    last_refill REAL NOT NULL
                );
            """)

    @contextlib.contextmanager
    def _db(self, init: bool = False):
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=10.0)
            conn.row_factory = sqlite3.Row
            try:
                if init:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA busy_timeout=5000")
                with conn:
                    yield conn
            finally:
                conn.close()

    def configure(self, coalesce_ms: Optional[int] = None, rate_limit: Any = ...) -> None:
        with self._lock:
            if coalesce_ms is not None:
                self.coalesce_ms = max(0, int(coalesce_ms or 0))
            if rate_limit is not ...:
                self.rate_limit = rate_limit

    @staticmethod
    def _parse_rate_limit(spec: Any) -> Optional[Tuple[float, float]]:
        if not spec:
            return None
        if isinstance(spec, (int, float)):
            cap = float(spec)
            return (cap, cap / 60.0) if cap > 0 else None
        if isinstance(spec, dict):
            if spec.get("enabled") is False:
                return None
            cap = float(spec.get("capacity") or spec.get("burst") or spec.get("max_messages") or spec.get("tokens") or 0)
            if cap <= 0:
                return None
            if spec.get("refill_per_sec") is not None:
                rate = float(spec["refill_per_sec"])
            elif spec.get("rate") is not None:
                rate = float(spec["rate"])
            elif spec.get("window_seconds") or spec.get("per_seconds"):
                win = max(0.001, float(spec.get("window_seconds") or spec.get("per_seconds")))
                rate = cap / win
            else:
                rate = cap / 60.0
            return cap, max(0.0, rate)
        return None

    def _check_rate_limit_conn(self, conn: sqlite3.Connection, channel: str, sender: str, now: float) -> bool:
        parsed = self._parse_rate_limit(self.rate_limit)
        if parsed is None:
            return True
        cap, refill = parsed
        bkey = f"{channel}:{sender}"
        row = conn.execute("SELECT tokens, last_refill FROM rate_buckets WHERE bucket_key = ?", (bkey,)).fetchone()
        if row is None:
            tokens = cap
            last_refill = now
        else:
            elapsed = max(0.0, now - float(row["last_refill"]))
            tokens = min(cap, float(row["tokens"]) + elapsed * refill)
            last_refill = now
        if tokens < 1.0:
            conn.execute(
                "INSERT OR REPLACE INTO rate_buckets(bucket_key, tokens, last_refill) VALUES (?, ?, ?)",
                (bkey, tokens, last_refill),
            )
            return False
        tokens -= 1.0
        conn.execute(
            "INSERT OR REPLACE INTO rate_buckets(bucket_key, tokens, last_refill) VALUES (?, ?, ?)",
            (bkey, tokens, last_refill),
        )
        return True

    def check_rate_limit(self, channel: str, sender: str, now: Optional[float] = None) -> bool:
        ts = time.time() if now is None else float(now)
        with self._db() as conn:
            return self._check_rate_limit_conn(conn, channel, sender, ts)

    def _is_duplicate_conn(self, conn: sqlite3.Connection, msg: Inbound, now: float, record: bool) -> bool:
        if not msg.message_id:
            return False
        dkey = f"{msg.channel}:{msg.chat}:{msg.message_id}"
        row = conn.execute("SELECT 1 FROM dedup_seen WHERE dedup_key = ?", (dkey,)).fetchone()
        if row is not None:
            return True
        if record:
            conn.execute("INSERT OR IGNORE INTO dedup_seen(dedup_key, seen_at) VALUES (?, ?)", (dkey, now))
        return False

    def is_duplicate(self, msg: Inbound, now: Optional[float] = None, record: bool = True) -> bool:
        if not msg.message_id:
            return False
        ts = time.time() if now is None else float(now)
        with self._db() as conn:
            return self._is_duplicate_conn(conn, msg, ts, record)

    @staticmethod
    def _encode_payload(msg: Inbound) -> str:
        return json.dumps({
            "attachments": msg.attachments,
            "thread_id": msg.thread_id,
            "reply_to": msg.reply_to,
            "reactions": msg.reactions,
            "message_id": msg.message_id,
            "is_group": msg.is_group,
            "account": msg.account,
            "metadata": msg.metadata,
        }, ensure_ascii=False)

    @staticmethod
    def _decode_row(row: sqlite3.Row) -> Inbound:
        p = json.loads(row["payload_json"])
        return Inbound(
            channel=row["channel"],
            chat=row["chat"],
            sender=row["sender"],
            text=row["text"],
            name=row["name"],
            attachments=list(p.get("attachments") or []),
            thread_id=p.get("thread_id"),
            reply_to=p.get("reply_to"),
            reactions=list(p.get("reactions") or []),
            message_id=p.get("message_id"),
            is_group=bool(p.get("is_group", False)),
            account=p.get("account"),
            metadata=dict(p.get("metadata") or {}),
        )

    def enqueue(self, msg: Inbound, coalesce_ms: Optional[int] = None, now: Optional[float] = None) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        window_ms = self.coalesce_ms if coalesce_ms is None else max(0, int(coalesce_ms))
        with self._db() as conn:
            if msg.message_id and self._is_duplicate_conn(conn, msg, ts, record=True):
                return {"accepted": False, "id": None, "deduplicated": True, "rate_limited": False, "coalesced": False}
            if not self._check_rate_limit_conn(conn, msg.channel, msg.sender, ts):
                return {"accepted": False, "id": None, "deduplicated": False, "rate_limited": True, "coalesced": False}
            dkey = f"{msg.channel}:{msg.chat}:{msg.message_id}" if msg.message_id else None
            avail = ts + (window_ms / 1000.0)
            if window_ms > 0:
                rows = conn.execute(
                    "SELECT * FROM ingress_messages WHERE channel = ? AND chat = ? AND sender = ? AND status = 'pending' "
                    "ORDER BY id DESC LIMIT 5",
                    (msg.channel, msg.chat, msg.sender),
                ).fetchall()
                for row in rows:
                    prev_p = json.loads(row["payload_json"])
                    if prev_p.get("thread_id") != msg.thread_id:
                        continue
                    merged_text = f"{row['text']}\n{msg.text}" if msg.text else row["text"]
                    prev_p["attachments"] = list(prev_p.get("attachments") or []) + list(msg.attachments or [])
                    prev_p["reactions"] = list(prev_p.get("reactions") or []) + list(msg.reactions or [])
                    if msg.message_id:
                        prev_p.setdefault("coalesced_message_ids", []).append(msg.message_id)
                    conn.execute(
                        "UPDATE ingress_messages SET text = ?, payload_json = ?, available_at = ?, updated_at = ? WHERE id = ?",
                        (merged_text, json.dumps(prev_p, ensure_ascii=False), avail, ts, row["id"]),
                    )
                    return {"accepted": True, "id": int(row["id"]), "deduplicated": False, "rate_limited": False, "coalesced": True}
            cur = conn.execute(
                "INSERT INTO ingress_messages(dedup_key, channel, chat, sender, name, text, payload_json, status, created_at, available_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (dkey, msg.channel, msg.chat, msg.sender, msg.name, msg.text, self._encode_payload(msg), ts, avail, ts),
            )
            return {"accepted": True, "id": int(cur.lastrowid), "deduplicated": False, "rate_limited": False, "coalesced": False}

    def claim(self, item_id: int) -> bool:
        with self._db() as conn:
            cur = conn.execute(
                "UPDATE ingress_messages SET status = 'processing', updated_at = ? WHERE id = ? AND status = 'pending'",
                (time.time(), int(item_id)),
            )
            return cur.rowcount > 0

    def dequeue_ready(self, now: Optional[float] = None, limit: int = 10) -> List[Tuple[int, Inbound]]:
        ts = time.time() if now is None else float(now)
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM ingress_messages WHERE status = 'pending' AND available_at <= ? ORDER BY id ASC LIMIT ?",
                (ts, max(1, int(limit))),
            ).fetchall()
            out: List[Tuple[int, Inbound]] = []
            for row in rows:
                conn.execute(
                    "UPDATE ingress_messages SET status = 'processing', updated_at = ? WHERE id = ?",
                    (ts, row["id"]),
                )
                out.append((int(row["id"]), self._decode_row(row)))
            return out

    def ack(self, item_id: int) -> None:
        with self._db() as conn:
            conn.execute(
                "UPDATE ingress_messages SET status = 'done', updated_at = ? WHERE id = ?",
                (time.time(), int(item_id)),
            )

    def mark_done(self, item_id: int) -> None:
        self.ack(item_id)

    def mark_failed(self, item_id: int, error: str) -> None:
        with self._db() as conn:
            conn.execute(
                "UPDATE ingress_messages SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                (str(error)[:1000], time.time(), int(item_id)),
            )

    def recover_stale(self) -> int:
        with self._db() as conn:
            cur = conn.execute(
                "UPDATE ingress_messages SET status = 'pending', updated_at = ? WHERE status = 'processing'",
                (time.time(),),
            )
            return int(cur.rowcount)

    def pending_count(self) -> int:
        with self._db() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM ingress_messages WHERE status = 'pending'").fetchone()
            return int(row["n"]) if row else 0

    def list_pending(self) -> List[Dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM ingress_messages WHERE status = 'pending' ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def close(self) -> None:
        pass


# ------------------------------------------------------------------------------------------- routing & bindings
def _match_criterion(expected: Any, actual: Any) -> Tuple[bool, int]:
    """Return (matched, specificity_weight)."""
    if expected is None or expected == "*":
        return True, 0
    if isinstance(expected, (list, tuple, set)):
        vals = list(expected)
        if "*" in vals:
            return True, 0
        ok = any(str(v) == str(actual) for v in vals if actual is not None)
        return ok, 1 if ok else 0
    if actual is None:
        return False, 0
    if isinstance(expected, bool):
        return bool(actual) is expected, 1
    return str(expected) == str(actual), 1


def resolve_route(config: Dict[str, Any], msg: Inbound) -> Dict[str, Any]:
    """Match `bindings` rules (`channel`, `chat`, `account`, `group`, `sender`) to resolve per-conversation overrides."""
    cfg = config if isinstance(config, dict) else {}
    ch_cfg = ((cfg.get("channels") or {}).get(msg.channel) or {})
    if not isinstance(ch_cfg, dict):
        ch_cfg = {}

    route: Dict[str, Any] = {
        "profile": ch_cfg.get("profile") if ch_cfg.get("profile") is not None else cfg.get("profile"),
        "model": ch_cfg.get("model") if ch_cfg.get("model") is not None else cfg.get("model"),
        "cwd": ch_cfg.get("cwd") if ch_cfg.get("cwd") is not None else cfg.get("cwd"),
        "persona": ch_cfg.get("persona") if ch_cfg.get("persona") is not None else cfg.get("persona"),
        "dm_policy": str(ch_cfg.get("dm_policy") or cfg.get("dm_policy") or "pairing").lower(),
        "group_policy": str(ch_cfg.get("group_policy") or cfg.get("group_policy") or ch_cfg.get("dm_policy") or cfg.get("dm_policy") or "pairing").lower(),
        "allow": [str(x) for x in (ch_cfg.get("allow") or ch_cfg.get("allow_from") or [])],
        "group_allow_from": [str(x) for x in (ch_cfg.get("group_allow_from") or cfg.get("group_allow_from") or [])],
        "busy_mode": str(ch_cfg.get("busy_mode") or cfg.get("busy_mode") or "steer").lower(),
        "agent": ch_cfg.get("agent") or cfg.get("agent"),
        "matched_binding": None,
    }

    bindings = cfg.get("bindings") or []
    if not isinstance(bindings, list):
        return route

    account_val = msg.account or (msg.metadata.get("account") if isinstance(msg.metadata, dict) else None)
    group_val = msg.chat if msg.is_group else None
    matched: List[Tuple[int, int, Dict[str, Any]]] = []
    for idx, rule in enumerate(bindings):
        if not isinstance(rule, dict):
            continue
        m = rule.get("match") if isinstance(rule.get("match"), dict) else rule
        spec = 0
        ok = True
        for key, actual in (
            ("channel", msg.channel),
            ("chat", msg.chat),
            ("account", account_val),
            ("sender", msg.sender),
        ):
            if key in m:
                hit, w = _match_criterion(m.get(key), actual)
                if not hit:
                    ok = False
                    break
                spec += w
        if ok and "group" in m:
            g_exp = m.get("group")
            if isinstance(g_exp, bool):
                if bool(msg.is_group) is not g_exp:
                    ok = False
                else:
                    spec += 1
            else:
                hit, w = _match_criterion(g_exp, group_val)
                if not hit:
                    ok = False
                else:
                    spec += w
        if ok:
            matched.append((spec, -idx, rule))

    if not matched:
        return route

    matched.sort(key=lambda item: (item[0], item[1]))
    for _spec, _neg_idx, rule in matched:
        for field_name in ("profile", "model", "cwd", "persona", "agent"):
            if rule.get(field_name) is not None:
                route[field_name] = rule[field_name]
        for pol_key in ("dm_policy", "group_policy", "busy_mode"):
            if rule.get(pol_key) is not None:
                route[pol_key] = str(rule[pol_key]).lower()
        if "allow" in rule and isinstance(rule["allow"], list):
            route["allow"] = [str(x) for x in rule["allow"]]
        if "allow_from" in rule and isinstance(rule["allow_from"], list):
            route["allow"] = [str(x) for x in rule["allow_from"]]
        if "group_allow_from" in rule and isinstance(rule["group_allow_from"], list):
            route["group_allow_from"] = [str(x) for x in rule["group_allow_from"]]
        route["matched_binding"] = rule
    return route


# ------------------------------------------------------------------------------------------- gateway
def config_path(agent_dir: Path) -> Path:
    return Path(agent_dir) / "gateway.json"


def load_config(agent_dir: Path) -> Dict[str, Any]:
    try:
        d = json.loads(config_path(agent_dir).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(agent_dir: Path, cfg: Dict[str, Any]) -> None:
    p = config_path(agent_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _file_sig(p: Path) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(p)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


@dataclass
class Conversation:
    key: str
    session: Any = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    notify: Optional[Callable[[str], None]] = None      # send an extra message into this conversation (not for HTTP)
    pending: Optional["queue.Queue[str]"] = None        # an approval question waiting for the user's reply


class _WsClientConn:
    """Server-side RFC 6455 WebSocket client handle with thread-safe writes."""

    def __init__(self, sock: socket.socket, reader: Any = None):
        self.sock = sock
        self.reader = reader if reader is not None else sock
        self.write_lock = threading.Lock()
        self.closed = False

    def send_json(self, obj: Any) -> None:
        ws_write_frame(self.sock, 0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       mask=False, write_lock=self.write_lock)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            ws_write_frame(self.sock, 0x8, b"", mask=False, write_lock=self.write_lock)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class GatewayControlWS:
    """Pure-stdlib RFC 6455 WebSocket Control Plane + Reverse-Node Tunnel hub for Gateway."""

    def __init__(self, gateway: "Gateway", host: str = "127.0.0.1", port: Optional[int] = None,
                 token: Optional[str] = None):
        self.gateway = gateway
        self.host = host
        self.token = resolve_secret(token) if token is not None else resolve_secret(
            (gateway.config.get("control_ws") or {}).get("token")
            if isinstance(gateway.config.get("control_ws"), dict)
            else gateway.config.get("control_token")
            or ((gateway.config.get("channels") or {}).get("http") or {}).get("token")
            or ""
        )
        self._lock = threading.Lock()
        self._clients: List[_WsClientConn] = []
        self._reverse_nodes: Dict[str, Dict[str, Any]] = {}
        self._pending_node_calls: Dict[str, Dict[str, Any]] = {}
        self.server: Optional[http.server.ThreadingHTTPServer] = None
        self.port: Optional[int] = None
        if port is not None:
            self._start_server(int(port))

    def _start_server(self, port: int) -> None:
        hub = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: Any) -> None:
                pass

            def _json(self, status: int, obj: Dict[str, Any], close: bool = False) -> None:
                body = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if close:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(body)

            def _drain(self) -> None:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = 0
                if n > 0:
                    try:
                        self.rfile.read(min(n, 1024 * 1024))
                    except Exception:
                        pass

            def _auth_ok(self) -> bool:
                if not hub.token:
                    return True
                auth = self.headers.get("Authorization", "")
                if secrets.compare_digest(auth, f"Bearer {hub.token}"):
                    return True
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                qtok = (qs.get("token") or [""])[0]
                return bool(qtok) and secrets.compare_digest(qtok, hub.token)

            def do_GET(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                if path == "/health":
                    return self._json(200, {"status": "ok", "app": "omni-gateway-ws"})
                if path in ("/ws", "/node/ws", "/"):
                    if str(self.headers.get("Upgrade") or "").lower() != "websocket":
                        return self._json(426, {"error": "WebSocket upgrade required"}, close=True)
                    if not self._auth_ok():
                        self._drain()
                        return self._json(401, {"error": "bad or missing bearer token"}, close=True)
                    ws_key = self.headers.get("Sec-WebSocket-Key", "")
                    if not ws_key:
                        return self._json(400, {"error": "missing Sec-WebSocket-Key"}, close=True)
                    hub.handle_upgrade(self, ws_key)
                    return
                self._json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                if not self._auth_ok():
                    self._drain()
                    return self._json(401, {"error": "bad or missing bearer token"}, close=True)
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(n).decode("utf-8") if n else "{}"
                    payload = json.loads(raw or "{}")
                except (ValueError, UnicodeDecodeError):
                    return self._json(400, {"error": "body must be JSON"})
                if path.startswith("/nodes/") and "/v1/" in path:
                    rest = path[len("/nodes/"):]
                    node_name, _, ep = rest.partition("/")
                    status, resp = hub.forward_node_http(node_name, "/" + ep, payload)
                    return self._json(status, resp)
                self._json(404, {"error": "not found"})

        self.server = http.server.ThreadingHTTPServer((self.host, port), H)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True, name="omni-gateway-ws").start()

    @property
    def url(self) -> Optional[str]:
        return f"ws://{self.host}:{self.port}/ws" if self.port is not None else None

    def broadcast(self, event: Dict[str, Any]) -> None:
        packet = {"type": "event", "event": event.get("type", "gateway"), "payload": event, "ts": time.time()}
        with self._lock:
            clients = list(self._clients)
        dead: List[_WsClientConn] = []
        for c in clients:
            try:
                c.send_json(packet)
            except OSError:
                dead.append(c)
        if dead:
            with self._lock:
                for c in dead:
                    if c in self._clients:
                        self._clients.remove(c)

    def reverse_nodes(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {name: dict(entry.get("info") or {}, name=name, connected=not entry["conn"].closed)
                    for name, entry in self._reverse_nodes.items()}

    def forward_node_http(self, name: str, endpoint: str, payload: Dict[str, Any], timeout: float = 30.0) -> Tuple[int, Dict[str, Any]]:
        with self._lock:
            entry = self._reverse_nodes.get(name)
        if entry is None or entry["conn"].closed:
            return 404, {"error": f"reverse node '{name}' is not connected"}
        req_id = uuid.uuid4().hex
        box: Dict[str, Any] = {"event": threading.Event(), "response": None}
        with self._lock:
            self._pending_node_calls[req_id] = box
        try:
            entry["conn"].send_json({"type": "node_request", "id": req_id, "endpoint": endpoint, "payload": payload})
            wait_s = max(float(timeout), float((payload or {}).get("timeout") or 0) + 10.0)
            if not box["event"].wait(wait_s):
                return 504, {"error": f"reverse node '{name}' timed out"}
            resp = box["response"] or {}
            status = int(resp.get("status") or 200)
            if status >= 400:
                return status, {"error": resp.get("error") or "node error"}
            return 200, resp.get("result") if isinstance(resp.get("result"), dict) else {}
        except OSError as e:
            return 502, {"error": f"reverse node '{name}' disconnected: {e}"}
        finally:
            with self._lock:
                self._pending_node_calls.pop(req_id, None)

    def _rpc(self, method: str, params: Dict[str, Any]) -> Any:
        gw = self.gateway
        m = str(method or "").strip()
        if m == "ping":
            return {"pong": True, "ts": time.time()}
        if m == "status":
            gw.reload_if_changed()
            return {
                "ok": True,
                "cwd": gw.cwd,
                "channels": sorted(gw.channels),
                "conversations": len(gw.conversations),
                "pending_ingress": gw.ingress.pending_count(),
                "reverse_nodes": sorted(self.reverse_nodes()),
                "errors": list(gw.errors),
            }
        if m == "sessions":
            files = gw._load_state("conversations.json")
            out = []
            for key in sorted(set(files) | set(gw.conversations)):
                conv = gw.conversations.get(key)
                sess = conv.session if conv else None
                out.append({
                    "key": key,
                    "file": files.get(key),
                    "active": sess is not None,
                    "streaming": bool(getattr(sess, "is_streaming", False)) if sess else False,
                    "profile": (sess.profile.get("name") if sess and isinstance(sess.profile, dict) else None),
                })
            return {"sessions": out}
        if m in ("send", "chat.send", "agent"):
            target = str(params.get("target") or "")
            if ":" in target and not params.get("channel"):
                ch_name, _, chat_id = target.partition(":")
            else:
                ch_name = str(params.get("channel") or "ws")
                chat_id = str(params.get("chat") or "default")
            text = str(params.get("text") or "")
            if not text:
                raise ValueError("params.text is required")
            if m in ("chat.send", "agent") or params.get("inbound") or ch_name not in gw.channels:
                msg = Inbound(
                    ch_name, chat_id, str(params.get("sender") or "ws"), text,
                    name=str(params.get("name") or "ws"),
                    thread_id=params.get("thread_id"),
                    reply_to=params.get("reply_to"),
                    message_id=params.get("message_id"),
                    is_group=bool(params.get("is_group", False)),
                    metadata={"control_ws": True},
                )
                reply = gw.handle(msg)
                if params.get("deliver") and ch_name in gw.channels:
                    gw.channels[ch_name].send(chat_id, reply)
                return {"ok": True, "reply": reply, "channel": ch_name, "chat": chat_id}
            gw.channels[ch_name].send(chat_id, text)
            return {"ok": True, "sent": True, "channel": ch_name, "chat": chat_id}
        if m == "abort":
            key = str(params.get("key") or f"{params.get('channel', '')}:{params.get('chat', '')}")
            conv = gw.conversations.get(key)
            if conv is not None and conv.session is not None and getattr(conv.session, "is_streaming", False):
                conv.session.abort()
                return {"aborted": True, "key": key}
            return {"aborted": False, "key": key}
        if m == "approve":
            code = str(params.get("code") or "")
            if not code:
                raise ValueError("params.code is required")
            res = approve(gw.agent_dir, code)
            gw.reload_if_changed()
            approved = res.startswith("Approved")
            if approved:
                self.broadcast({"type": "pairing_approved", "message": res})
            return {"approved": approved, "message": res}
        if m == "channels":
            return {
                "channels": {
                    name: {"type": ch.name, "error": getattr(ch, "error", "")}
                    for name, ch in sorted(gw.channels.items())
                }
            }
        if m == "nodes":
            from .node_server import load_nodes
            configured = load_nodes(gw.agent_dir)
            rev = self.reverse_nodes()
            return {"configured": configured, "reverse": rev}
        raise KeyError(f"unknown method: {m}")

    def handle_upgrade(self, handler: http.server.BaseHTTPRequestHandler, ws_key: str) -> None:
        accept = ws_accept_key(ws_key)
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii")
        handler.wfile.write(resp)
        handler.wfile.flush()
        handler.close_connection = True
        conn = _WsClientConn(handler.connection, reader=handler.rfile)
        with self._lock:
            self._clients.append(conn)
        registered_node: Optional[str] = None
        try:
            while not self.gateway._stop.is_set() and not conn.closed:
                op, data = ws_read_frame(conn.reader, sock=conn.sock, write_lock=conn.write_lock, client_mask=False)
                if op is None or op == 0x8:
                    break
                if op != 0x1:
                    continue
                try:
                    pkt = json.loads(data.decode("utf-8", errors="replace"))
                except ValueError:
                    conn.send_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                    continue
                if not isinstance(pkt, dict):
                    continue
                # Reverse-WS node tunnel messages
                ptype = pkt.get("type")
                if ptype == "node_register":
                    nname = str(pkt.get("name") or "").strip()
                    ntok = str(pkt.get("token") or "")
                    if self.token and not secrets.compare_digest(ntok, self.token):
                        conn.send_json({"type": "node_registered", "ok": False, "error": "unauthorized"})
                        break
                    if not nname:
                        conn.send_json({"type": "node_registered", "ok": False, "error": "name required"})
                        continue
                    registered_node = nname
                    with self._lock:
                        self._reverse_nodes[nname] = {"conn": conn, "info": pkt.get("info") or {}, "at": time.time()}
                        if conn in self._clients:
                            self._clients.remove(conn)
                    conn.send_json({"type": "node_registered", "ok": True, "name": nname})
                    self.broadcast({"type": "node_connected", "name": nname})
                    continue
                if ptype == "node_response":
                    rid = str(pkt.get("id") or "")
                    with self._lock:
                        box = self._pending_node_calls.get(rid)
                    if box is not None:
                        box["response"] = pkt
                        box["event"].set()
                    continue
                if ptype == "ping":
                    conn.send_json({"type": "pong", "ts": time.time()})
                    continue
                req_id = pkt.get("id")
                method = pkt.get("method")
                params = pkt.get("params") if isinstance(pkt.get("params"), dict) else {}
                try:
                    result = self._rpc(method, params)
                    conn.send_json({"jsonrpc": "2.0", "id": req_id, "result": result})
                except KeyError as e:
                    conn.send_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": str(e)}})
                except Exception as e:
                    conn.send_json({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(e)}})
        finally:
            conn.close()
            with self._lock:
                if conn in self._clients:
                    self._clients.remove(conn)
                if registered_node and self._reverse_nodes.get(registered_node, {}).get("conn") is conn:
                    self._reverse_nodes.pop(registered_node, None)

    def stop(self) -> None:
        with self._lock:
            clients = list(self._clients) + [e["conn"] for e in self._reverse_nodes.values()]
            self._clients.clear()
            self._reverse_nodes.clear()
        for c in clients:
            c.close()
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None


class Gateway:
    def __init__(self, agent_dir: Path, cwd: Optional[str] = None, config: Optional[Dict[str, Any]] = None):
        self.agent_dir = Path(agent_dir)
        self._explicit_config = config is not None
        self.config = config if config is not None else load_config(self.agent_dir)
        self._config_sig = _file_sig(config_path(self.agent_dir))
        self.cwd = str(self.config.get("cwd") or cwd or os.getcwd())
        self.channels: Dict[str, Channel] = {}
        self.errors: List[str] = []
        self._state_dir = self.agent_dir / "gateway"
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._guard = threading.Lock()
        self._live_callbacks: Dict[int, Tuple[Channel, Callable[[str], None]]] = {}
        self._ingress_wake = threading.Event()
        self.ingress = IngressQueue(
            self._state_dir / "ingress.sqlite",
            coalesce_ms=int(self.config.get("coalesce_ms") or 0),
            rate_limit=self.config.get("rate_limit"),
        )
        self.ingress.recover_stale()
        ctrl_port = self.config.get("control_port")
        ctrl_cfg = self.config.get("control_ws") if isinstance(self.config.get("control_ws"), dict) else {}
        if ctrl_port is None and ctrl_cfg.get("port") is not None:
            ctrl_port = ctrl_cfg.get("port")
        self.control_ws = GatewayControlWS(
            self,
            host=str(ctrl_cfg.get("host") or "127.0.0.1"),
            port=int(ctrl_port) if ctrl_port is not None else None,
            token=ctrl_cfg.get("token") if ctrl_cfg else None,
        )

        import sys
        from . import gateway_channels
        _install_more_channels()
        self.errors += gateway_channels.load_plugins(sys.modules[__name__], self.agent_dir)   # <agent-dir>/channels/*.py
        for name, cfg in (self.config.get("channels") or {}).items():
            factory = CHANNEL_TYPES.get(str(cfg.get("type") or name)) if isinstance(cfg, dict) else None
            if factory is None:
                self.errors.append(f"channel '{name}': unknown type")
                continue
            if cfg.get("enabled") is False:
                continue
            try:
                ch = factory(dict(cfg, _agent_dir=str(self.agent_dir)))
                if hasattr(ch, "ws_hub"):
                    ch.ws_hub = self.control_ws
                self.channels[name] = ch
            except Exception as e:
                self.errors.append(f"channel '{name}': {e}")
        self.conversations: Dict[str, Conversation] = {}

    # --- live broadcast & hot-reload
    def broadcast(self, event: Dict[str, Any]) -> None:
        self.control_ws.broadcast(event)

    def reload_if_changed(self) -> bool:
        p = config_path(self.agent_dir)
        sig = _file_sig(p)
        if sig is None or sig == self._config_sig:
            return False
        with self._guard:
            sig2 = _file_sig(p)
            if sig2 is None or sig2 == self._config_sig:
                return False
            disk = load_config(self.agent_dir)
            if not self._explicit_config:
                self.config = disk
            else:
                # Merge updated allowlists / bindings without wiping explicit test config
                for cname, ccfg in (disk.get("channels") or {}).items():
                    if isinstance(ccfg, dict) and isinstance((self.config.get("channels") or {}).get(cname), dict):
                        self.config["channels"][cname]["allow"] = list(ccfg.get("allow") or [])
                if "bindings" in disk:
                    self.config["bindings"] = disk["bindings"]
            self._config_sig = sig2
            self.ingress.configure(
                coalesce_ms=int(self.config.get("coalesce_ms") or 0),
                rate_limit=self.config.get("rate_limit"),
            )
            return True

    # --- persistence of conversation -> session file, and pairing codes
    def _load_state(self, name: str) -> Dict[str, Any]:
        try:
            d = json.loads((self._state_dir / name).read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self, name: str, data: Dict[str, Any]) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._state_dir / (name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self._state_dir / name)

    # --- access control
    def _effective_policy(self, msg: Inbound, route: Optional[Dict[str, Any]] = None) -> Tuple[str, List[str]]:
        r = route or resolve_route(self.config, msg)
        if msg.is_group:
            pol = str(r.get("group_policy") or "pairing").lower()
            allow = list(r.get("group_allow_from") or r.get("allow") or [])
        else:
            pol = str(r.get("dm_policy") or "pairing").lower()
            allow = list(r.get("allow") or [])
        return pol, [str(x) for x in allow]

    def allowed(self, msg: Inbound, route: Optional[Dict[str, Any]] = None) -> bool:
        self.reload_if_changed()
        if msg.channel == "http" or (isinstance(msg.metadata, dict) and msg.metadata.get("control_ws")):
            return True  # already authenticated by its bearer token
        pol, allow = self._effective_policy(msg, route)
        if pol == "disabled":
            return False
        if pol == "open":
            return True
        return msg.sender in allow or "*" in allow

    def pairing_code(self, msg: Inbound) -> str:
        with self._guard:
            pending = {c: p for c, p in self._load_state("pairing.json").items() if time.time() - p.get("at", 0) < PAIRING_TTL}
            code = next((c for c, p in pending.items() if p["channel"] == msg.channel and p["sender"] == msg.sender), None)
            if code is None:
                code = secrets.token_hex(3).upper()
                pending[code] = {"channel": msg.channel, "sender": msg.sender, "name": msg.name, "at": time.time()}
            self._save_state("pairing.json", pending)
        return code

    # --- sessions
    def _persona_text(self, persona_name: Optional[str]) -> str:
        if not persona_name or str(persona_name).lower() == "off":
            return ""
        name = str(persona_name).strip().lower()
        custom = self.agent_dir / "personas" / f"{name}.md"
        if custom.is_file():
            try:
                txt = custom.read_text(encoding="utf-8").strip()
                if txt:
                    return f"Persona ({name}): {txt[:4000]}"
            except OSError:
                pass
        from .caps.polish import BUILTIN_PERSONAS
        if name in BUILTIN_PERSONAS:
            return f"Persona ({name}): {BUILTIN_PERSONAS[name]}"
        return f"Persona: {persona_name}"

    def session_for(self, key: str, fresh: bool = False, route: Optional[Dict[str, Any]] = None) -> Any:
        from .agent import AgentSession, SessionOptions
        from .modes import HeadlessUI
        conv = self.conversations.setdefault(key, Conversation(key))
        if conv.session is not None and not fresh:
            return conv.session
        if conv.session is not None:
            try:
                conv.session.shutdown()
            except Exception:
                pass
        r = route or {}
        files = self._load_state("conversations.json")
        path = None if fresh else files.get(key)
        if path and not os.path.isfile(path):
            path = None
        append = ("You are being used through a chat app. Keep answers short and plain (no tables, minimal "
                  "markdown). Nobody can answer interactive prompts; if you need a decision, ask in your reply.")
        persona_name = r.get("persona") or self.config.get("persona")
        p_txt = self._persona_text(persona_name)
        if p_txt:
            append = append + "\n\n" + p_txt
        opts = SessionOptions(
            cwd=str(r.get("cwd") or self.cwd),
            mode="print",
            profile=r.get("profile") or self.config.get("profile") or None,
            model=r.get("model") or self.config.get("model") or None,
            agent_dir=str(self.agent_dir),
            session=path,
            session_name=f"gateway {key}",
            approve=True,
            append_system_prompt=append,
        )
        s = AgentSession(opts, ui=HeadlessUI())
        if persona_name:
            s._persona = str(persona_name).lower()
        s.approver = lambda question, c=conv: self._ask_in_chat(c, question)   # used by the `approvals` capability
        s.gateway_target = key                                                  # scheduled jobs created here report back here
        s.start()
        conv.session = s
        files[key] = str(s.sessions.file or "")
        self._save_state("conversations.json", files)
        return s

    def _ask_in_chat(self, conv: Conversation, question: str, timeout: float = 300.0) -> str:
        if conv.notify is None:
            return "unattended"  # nowhere to ask (HTTP request/response, tests calling handle directly)
        conv.pending = queue.Queue()
        try:
            conv.notify(question + "\nReply yes, always or no.")
            return conv.pending.get(timeout=timeout)
        except queue.Empty:
            return "deny"
        finally:
            conv.pending = None

    @staticmethod
    def _format_inbound_text(msg: Inbound) -> str:
        text = msg.text
        if msg.attachments:
            notes = []
            for a in msg.attachments:
                if isinstance(a, dict):
                    kind = a.get("type") or "attachment"
                    loc = a.get("url") or a.get("path") or a.get("file_name") or a.get("id") or ""
                    notes.append(f"[{kind}: {loc}]" if loc else f"[{kind}]")
            if notes:
                text = (text + "\n" + "\n".join(notes)).strip()
        return text

    # --- handling
    def handle(self, msg: Inbound) -> str:
        """Process one inbound message and return the reply text (also used directly by tests)."""
        self.reload_if_changed()
        route = resolve_route(self.config, msg)
        if not self.allowed(msg, route=route):
            pol, _allow = self._effective_policy(msg, route)
            if pol == "disabled":
                return "Messages are disabled for this assistant."
            if pol == "allowlist":
                return "Access denied: you are not on this assistant's allowlist."
            code = self.pairing_code(msg)
            self.broadcast({"type": "pairing_requested", "channel": msg.channel, "sender": msg.sender, "code": code})
            return (f"This assistant is private. To get access, ask its owner to run:\n  omni gateway approve {code}\n"
                    "(the code is valid for one hour)")
        key = f"{msg.channel}:{msg.chat}" + (f":thread:{msg.thread_id}" if msg.thread_id else "")
        conv = self.conversations.setdefault(key, Conversation(key))
        cmd = msg.text.strip().split()[0].lower() if msg.text.strip().startswith("/") else ""
        cmd = cmd.split("@")[0]
        if conv.pending is not None and not cmd:  # this message answers an approval question
            word = msg.text.strip().lower().rstrip(".!")
            answer = "once" if word in ("yes", "y", "ok", "approve", "allow") else "always" if word == "always" else "deny"
            conv.pending.put(answer)
            return {"once": "Approved once.", "always": "Approved; I will not ask about this kind again.", "deny": "Denied."}[answer]
        if cmd == "/stop":
            if conv.session is not None and conv.session.is_streaming:
                conv.session.abort()
                return "Stopped."
            return "Nothing is running."

        prompt_text = self._format_inbound_text(msg)
        acquired = conv.lock.acquire(timeout=0.05)
        if not acquired:
            if conv.session is not None and not cmd:
                qmode = str((msg.metadata or {}).get("queue_mode") or route.get("busy_mode") or "steer").lower()
                if qmode in ("follow_up", "followup", "follow-up") and hasattr(conv.session, "follow_up"):
                    conv.session.follow_up(prompt_text)
                    self.broadcast({"type": "queued", "mode": "follow_up", "key": key, "text": prompt_text})
                    return "Queued follow-up message."
                if hasattr(conv.session, "steer"):
                    conv.session.steer(prompt_text)
                    self.broadcast({"type": "queued", "mode": "steer", "key": key, "text": prompt_text})
                    return "Queued steering message into the active turn."
            conv.lock.acquire()
        try:
            if cmd in ("/new", "/start", "/reset"):
                self.session_for(key, fresh=True, route=route)
                return "Started a new conversation."
            s = self.session_for(key, route=route)
            if cmd == "/status":
                from .ai.models import model_key
                u = s.context_usage()
                pct = f"{u.get('percent', 0):.0f}%" if isinstance(u, dict) and u.get("percent") is not None else "?"
                return (f"model {model_key(s.model)} · profile {s.profile.get('name')} · context {pct} · "
                        f"{len(s.active_tool_names)} tools · session {s.sessions.session_id[:8]}")
            self.broadcast({"type": "inbound", "key": key, "channel": msg.channel, "chat": msg.chat, "sender": msg.sender})
            before = len(s.sessions.entries)
            try:
                s.prompt(prompt_text, source=f"gateway:{msg.channel}")
            except Exception as e:
                return f"Something went wrong: {type(e).__name__}: {e}"
            new = [e["message"] for e in s.sessions.entries[before:] if e.get("type") == "message" and e["message"].get("role") == "assistant"]
            if not new:
                return "(no answer)"
            last = new[-1]
            text = "".join(b.get("text", "") for b in last.get("content") or [] if b.get("type") == "text").strip()
            if last.get("stopReason") == "error":
                return f"The model returned an error: {last.get('errorMessage') or 'unknown'}"
            reply_text = text or "(done, with nothing to say)"
            self.broadcast({"type": "reply", "key": key, "channel": msg.channel, "chat": msg.chat, "text": reply_text[:500]})
            return reply_text
        finally:
            conv.lock.release()

    def _deliver_reply(self, channel: Channel, msg: Inbound, reply: str) -> None:
        try:
            if msg.reply is not None:
                msg.reply(reply)
            elif msg.thread_id:
                try:
                    channel.send(msg.chat, reply, thread_id=msg.thread_id)  # type: ignore[call-arg]
                except TypeError:
                    channel.send(msg.chat, reply)
            else:
                channel.send(msg.chat, reply)
        except Exception as e:
            self.errors.append(f"{channel.name}: could not deliver a reply: {e}")

    def _dispatch(self, channel: Channel, msg: Inbound, item_id: Optional[int] = None) -> None:
        stop_typing = threading.Event()

        def keep_typing() -> None:
            while not stop_typing.wait(4.0):
                channel.typing(msg.chat)
        key = f"{msg.channel}:{msg.chat}" + (f":thread:{msg.thread_id}" if msg.thread_id else "")
        if msg.reply is None:
            self.conversations.setdefault(key, Conversation(key)).notify = \
                lambda text, c=channel, chat=msg.chat: c.send(chat, text)
        channel.typing(msg.chat)
        threading.Thread(target=keep_typing, daemon=True).start()
        try:
            reply = self.handle(msg)
            if item_id is not None:
                self.ingress.ack(item_id)
        except Exception as e:
            if item_id is not None:
                self.ingress.mark_failed(item_id, str(e))
            reply = f"Something went wrong: {type(e).__name__}: {e}"
        finally:
            stop_typing.set()
        self._deliver_reply(channel, msg, reply)

    def _coalesce_loop(self) -> None:
        while not self._stop.is_set():
            ready = self.ingress.dequeue_ready()
            for item_id, msg in ready:
                cb_pair = self._live_callbacks.pop(item_id, None)
                if cb_pair is not None:
                    ch, reply_fn = cb_pair
                    msg.reply = reply_fn
                else:
                    ch = self.channels.get(msg.channel)
                if ch is None:
                    self.ingress.mark_failed(item_id, f"unknown channel '{msg.channel}'")
                    continue
                threading.Thread(target=self._dispatch, args=(ch, msg, item_id), daemon=True, name=f"omni-gw-{ch.name}").start()
            self._ingress_wake.wait(timeout=0.05)
            self._ingress_wake.clear()

    def _loop(self, channel: Channel) -> None:
        while not self._stop.is_set():
            try:
                batch = channel.poll(20.0 if channel.name != "http" else 1.0)
            except Exception as e:
                self.errors.append(f"{channel.name}: {e}")
                time.sleep(2.0)
                continue
            for msg in batch:
                res = self.ingress.enqueue(msg)
                if not res["accepted"]:
                    if res.get("rate_limited"):
                        self._deliver_reply(channel, msg, "Rate limit exceeded. Please wait a moment before sending another message.")
                    continue
                item_id = int(res["id"])
                if self.ingress.coalesce_ms > 0:
                    if msg.reply is not None:
                        self._live_callbacks[item_id] = (channel, msg.reply)
                    self._ingress_wake.set()
                else:
                    self.ingress.claim(item_id)
                    threading.Thread(target=self._dispatch, args=(channel, msg, item_id), daemon=True, name=f"omni-gw-{channel.name}").start()

    def start(self) -> None:
        t_coal = threading.Thread(target=self._coalesce_loop, daemon=True, name="omni-gateway-ingress")
        t_coal.start()
        self._threads.append(t_coal)
        for ch in self.channels.values():
            t = threading.Thread(target=self._loop, args=(ch,), daemon=True, name=f"omni-gateway-{ch.name}")
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self._ingress_wake.set()
        self.control_ws.stop()
        for ch in self.channels.values():
            try:
                ch.close()
            except Exception:
                pass
        for conv in self.conversations.values():
            if conv.session is not None:
                try:
                    conv.session.shutdown()
                except Exception:
                    pass
        self.ingress.close()


def deliver(agent_dir: Path, target: str, text: str) -> Optional[str]:
    """Send `text` to a conversation ("telegram:<chat id>") using the channel settings in gateway.json.
    Returns None on success, else why it could not be delivered. Used for scheduled-job results."""
    name, _, chat = str(target).partition(":")
    cfg = (load_config(agent_dir).get("channels") or {}).get(name)
    if not isinstance(cfg, dict) or not chat:
        return f"no channel '{name}' in gateway.json"
    factory = CHANNEL_TYPES.get(str(cfg.get("type") or name))
    if factory is None or name == "http":
        return f"channel '{name}' cannot receive unprompted messages"
    try:
        ch = factory(cfg)
        try:
            ch.send(chat, text)
        finally:
            ch.close()
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return None


def approve(agent_dir: Path, code: str) -> str:
    state = Path(agent_dir) / "gateway" / "pairing.json"
    try:
        pending = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pending = {}
    p = pending.get(code.strip().upper())
    if not p or time.time() - p.get("at", 0) > PAIRING_TTL:
        return f"No pending pairing request with code {code}."
    cfg = load_config(agent_dir)
    ch = cfg.setdefault("channels", {}).setdefault(p["channel"], {})
    allow = [str(x) for x in ch.get("allow") or []]
    if p["sender"] not in allow:
        allow.append(p["sender"])
    ch["allow"] = allow
    save_config(agent_dir, cfg)
    del pending[code.strip().upper()]
    state.write_text(json.dumps(pending, indent=2), encoding="utf-8")
    return f"Approved {p.get('name') or p['sender']} on {p['channel']}."


approve_code = approve


def cli(argv: List[str], agent_dir: Path) -> int:
    sub = argv[0] if argv else "run"
    if sub == "approve" and len(argv) > 1:
        print(approve(agent_dir, argv[1]))
        return 0
    cfg = load_config(agent_dir)
    if sub == "status":
        chans = cfg.get("channels") or {}
        print(f"config: {config_path(agent_dir)}" + ("" if chans else "  (no channels configured)"))
        for name, c in chans.items():
            print(f"  {name}: {'on' if c.get('enabled') is not False else 'off'} · allow {c.get('allow') or '[]'}")
        return 0
    if sub != "run":
        print("usage: omni gateway [run] | status | approve <code>")
        return 2
    if not cfg.get("channels"):
        print(f"No channels configured. Create {config_path(agent_dir)}, for example:\n" + json.dumps(
            {"profile": "assistant", "channels": {"telegram": {"token": "$TELEGRAM_BOT_TOKEN", "allow": []}}}, indent=2))
        return 1
    gw = Gateway(agent_dir)
    for e in gw.errors:
        print(f"warning: {e}")
    if not gw.channels:
        print("No channel could be started.")
        return 1
    gw.start()
    print(f"omni gateway running · channels: {', '.join(gw.channels)} · working directory {gw.cwd} · Ctrl+C to stop")
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        gw.stop()
    return 0
