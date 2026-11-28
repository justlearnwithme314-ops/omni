"""Comprehensive offline tests for Daytona sandbox infrastructure and `caps/sandbox.py`."""
from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase, Port  # noqa: E402
from src.pi.commands import Commands  # noqa: E402
from src.pi.sandbox_backends import (  # noqa: E402
    DaytonaApiBackend,
    EgressProxyServer,
    Image,
    LocalContainerBackend,
    NetworkPolicy,
    SandboxError,
    SnapshotRegistry,
    VolumeMount,
    VolumeService,
    WorktreeBackend,
)


# Fake Docker/Podman runtime simulating container FS, lifecycle, git, python3, interactive streams, and LSP.
FAKE_CONTAINER_RUNTIME = r'''
import json, os, shutil, subprocess, sys

a = sys.argv[1:]
log_path = sys.argv[0] + ".log"
root = os.environ["OMNI_FAKE_CONTAINER_ROOT"]
os.makedirs(root, exist_ok=True)
with open(log_path, "a", encoding="utf-8") as lf:
    lf.write(json.dumps(a) + "\n")

state_file = os.path.join(root, "_containers.json")
try:
    with open(state_file, "r", encoding="utf-8") as f:
        st = json.load(f)
except Exception:
    st = {}

def save():
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(st, f)

def map_path(cname, p):
    cdir = os.path.join(root, "containers", cname)
    ws = os.path.join(cdir, "workspace")
    tmp = os.path.join(cdir, "tmp")
    os.makedirs(ws, exist_ok=True)
    os.makedirs(tmp, exist_ok=True)
    p = p.replace("\\", "/")
    if p == "/workspace" or p.startswith("/workspace/"):
        rel = p[len("/workspace"):].lstrip("/")
        return os.path.join(ws, rel) if rel else ws
    if p == "/tmp" or p.startswith("/tmp/"):
        rel = p[len("/tmp"):].lstrip("/")
        return os.path.join(tmp, rel) if rel else tmp
    if p.startswith("/"):
        return os.path.join(cdir, p.lstrip("/"))
    return os.path.join(ws, p)

cmd = a[0]
if cmd == "run":
    name = a[a.index("--name") + 1]
    img = a[-3]
    cdir = os.path.join(root, "containers", name)
    os.makedirs(os.path.join(cdir, "workspace"), exist_ok=True)
    os.makedirs(os.path.join(cdir, "tmp"), exist_ok=True)
    # If forked/recovered from committed image snapshot, restore snapshot FS
    snap_dir = os.path.join(root, "images", img.replace(":", "_"))
    if os.path.isdir(snap_dir):
        shutil.copytree(snap_dir, cdir, dirs_exist_ok=True)
    st[name] = {"image": img, "state": "running"}
    save()
    print(f"cid-{name}")
elif cmd == "start":
    name = a[1]
    if name in st:
        st[name]["state"] = "running"
        save()
    print(name)
elif cmd == "stop":
    name = a[1]
    if name in st:
        st[name]["state"] = "stopped"
        save()
elif cmd == "pause":
    name = a[1]
    if name in st:
        st[name]["state"] = "paused"
        save()
elif cmd == "unpause":
    name = a[1]
    if name in st:
        st[name]["state"] = "running"
        save()
elif cmd == "commit":
    name, tag = a[1], a[2]
    cdir = os.path.join(root, "containers", name)
    snap_dir = os.path.join(root, "images", tag.replace(":", "_"))
    if os.path.isdir(snap_dir):
        shutil.rmtree(snap_dir)
    if os.path.isdir(cdir):
        shutil.copytree(cdir, snap_dir)
    print("sha256:fakecommit")
elif cmd == "rm":
    name = a[-1]
    st.pop(name, None)
    shutil.rmtree(os.path.join(root, "containers", name), ignore_errors=True)
    save()
elif cmd == "update":
    pass
elif cmd == "build":
    pass
elif cmd == "exec":
    i = 1
    interactive = False
    wd = "/workspace"
    exec_env = {}
    while i < len(a):
        if a[i] == "-i":
            interactive = True
            i += 1
        elif a[i] == "-w":
            wd = a[i + 1]
            i += 2
        elif a[i] == "-e":
            k, _, v = a[i + 1].partition("=")
            exec_env[k] = v
            i += 2
        else:
            break
    os.environ.update(exec_env)
    cname = a[i]
    inner = a[i + 1:]
    ws = map_path(cname, wd)
    if inner and inner[0] == "python3" and len(inner) >= 3 and inner[1] == "-c":
        code = inner[2]
        py_args = [map_path(cname, x) if (x.startswith("/workspace") or x.startswith("/tmp")) else x for x in inner[3:]]
        code = code.replace("'/tmp/", "'" + map_path(cname, "/tmp").replace("\\", "/") + "/")
        code = code.replace('"/tmp/', '"' + map_path(cname, "/tmp").replace("\\", "/") + "/")
        ns = {"__name__": "__main__"}
        sys.argv = ["python3"] + py_args
        os.chdir(ws)
        exec(compile(code, "<fake-exec-py>", "exec"), ns)
    elif inner and inner[0] == "sh" and len(inner) >= 3 and inner[1] == "-lc":
        sh_cmd = inner[2]
        if 'cat > "$1"' in sh_cmd and len(inner) >= 5:
            target = map_path(cname, inner[4])
            os.makedirs(os.path.dirname(target), exist_ok=True)
            data = sys.stdin.buffer.read()
            with open(target, "wb") as f:
                f.write(data)
        elif 'mv "$1" "$2"' in sh_cmd and len(inner) >= 6:
            src = map_path(cname, inner[4])
            dst = map_path(cname, inner[5])
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
        elif sh_cmd.startswith("git -C "):
            import shlex
            parts = shlex.split(sh_cmd, posix=True)
            mapped = [map_path(cname, p) if p.startswith("/") else p for p in parts]
            p = subprocess.run(mapped, cwd=ws)
            sys.exit(p.returncode)
        elif sh_cmd.startswith("git clone "):
            import shlex
            parts = shlex.split(sh_cmd, posix=True)
            mapped = [map_path(cname, p) if p.startswith("/workspace") else p for p in parts]
            p = subprocess.run(mapped, cwd=ws)
            sys.exit(p.returncode)
        elif "python3 -c" in sh_cmd and "openpty" in sh_cmd:
            import shlex
            parts = shlex.split(sh_cmd, posix=True)
            real_cmd = parts[-1]
            sys.stdout.write(f"PTY({os.environ.get('COLUMNS', '80')}x{os.environ.get('LINES', '24')}): {real_cmd}\n")
        elif "cat" in sh_cmd and len(inner) >= 5:
            target = map_path(cname, inner[4])
            if os.path.isdir(target):
                sys.stderr.write(f"EISDIR: {inner[4]}\n"); sys.exit(21)
            if not os.path.exists(target):
                sys.stderr.write(f"ENOENT: {inner[4]}\n"); sys.exit(2)
            with open(target, "rb") as tf:
                sys.stdout.buffer.write(tf.read())
        elif "interactive-echo" in sh_cmd:
            for line in sys.stdin:
                sys.stdout.write("ECHO:" + line)
                sys.stdout.flush()
                if "quit" in line:
                    break
        else:
            sys.stdout.write("ran: " + sh_cmd + "\n")
    elif inner and inner[0] == "chmod" and len(inner) >= 3:
        target = map_path(cname, inner[2])
        if os.path.exists(target):
            os.chmod(target, int(inner[1], 8))
    elif inner and inner[0] == "rm" and len(inner) >= 3:
        target = map_path(cname, inner[2])
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
        elif os.path.exists(target):
            os.unlink(target)
    elif inner and inner[0] == "mock-lsp":
        # Minimal JSON-RPC 2.0 Language Server over stdio
        while True:
            hdrs = {}
            while True:
                ln = sys.stdin.buffer.readline()
                if not ln:
                    sys.exit(0)
                t = ln.decode("ascii", "replace").strip()
                if not t:
                    break
                k, _, v = t.partition(":")
                hdrs[k.strip().lower()] = v.strip()
            n = int(hdrs.get("content-length") or 0)
            body = sys.stdin.buffer.read(n)
            msg = json.loads(body.decode("utf-8"))
            method = msg.get("method")
            req_id = msg.get("id")
            if req_id is None:
                continue
            if method == "initialize":
                res = {"capabilities": {"completionProvider": {}, "documentSymbolProvider": True, "hoverProvider": True}}
            elif method == "textDocument/documentSymbol":
                res = [{"name": "hello_fn", "kind": 12, "location": {"uri": msg["params"]["textDocument"]["uri"]}}]
            elif method == "textDocument/completion":
                res = {"isIncomplete": False, "items": [{"label": "print", "kind": 3}]}
            elif method == "textDocument/hover":
                res = {"contents": {"kind": "plaintext", "value": "def hello_fn() -> None"}}
            else:
                res = {}
            out = json.dumps({"jsonrpc": "2.0", "id": req_id, "result": res}).encode("utf-8")
            sys.stdout.buffer.write(f"Content-Length: {len(out)}\r\n\r\n".encode("ascii") + out)
            sys.stdout.buffer.flush()
'''


class _FakeRuntimeMixin:
    def _setup_fake_runtime(self):
        self.fake_rt = self.dir / "fake_docker.py"
        self.fake_rt.write_text(FAKE_CONTAINER_RUNTIME, encoding="utf-8")
        self.fake_root = self.dir / "fake_container_root"
        self.fake_root.mkdir(exist_ok=True)
        self._old_rt = os.environ.get("OMNI_SANDBOX_RUNTIME")
        self._old_root = os.environ.get("OMNI_FAKE_CONTAINER_ROOT")
        os.environ["OMNI_SANDBOX_RUNTIME"] = f'"{sys.executable}" "{self.fake_rt}"'
        os.environ["OMNI_FAKE_CONTAINER_ROOT"] = str(self.fake_root)

    def _teardown_fake_runtime(self):
        if self._old_rt is None:
            os.environ.pop("OMNI_SANDBOX_RUNTIME", None)
        else:
            os.environ["OMNI_SANDBOX_RUNTIME"] = self._old_rt
        if self._old_root is None:
            os.environ.pop("OMNI_FAKE_CONTAINER_ROOT", None)
        else:
            os.environ["OMNI_FAKE_CONTAINER_ROOT"] = self._old_root

    def rt_log(self):
        p = Path(str(self.fake_rt) + ".log")
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


class TestImageAndSnapshots(CapCase, _FakeRuntimeMixin):
    def setUp(self):
        super().setUp()
        self._setup_fake_runtime()

    def tearDown(self):
        self._teardown_fake_runtime()
        super().tearDown()

    def test_fluent_image_builder_and_immutability(self):
        req = self.dir / "requirements.txt"
        req.write_text("httpx==0.27.0\npydantic>=2.0\n", encoding="utf-8")
        local_cfg = self.dir / "app.cfg"
        local_cfg.write_text("DEBUG=false\n", encoding="utf-8")

        base = Image.debian_slim("3.12")
        branch_a = (
            base.pip_install("fastapi", "uvicorn")
            .pip_install_from_requirements(req)
            .run_commands("apt-get update && apt-get install -y git")
            .env(APP_ENV="prod", PORT="8000")
            .workdir("/app")
            .add_local_file(local_cfg, "/app/app.cfg")
            .entrypoint("python3", "-m", "uvicorn")
            .cmd("main:app", "--host", "0.0.0.0")
        )
        branch_b = Image.base("node:22-slim").run_commands("npm install -g pnpm")

        # Base remained untouched
        self.assertEqual(base.to_dockerfile().strip(), "FROM python:3.12-slim")

        df = branch_a.to_dockerfile()
        self.assertIn("FROM python:3.12-slim", df)
        self.assertIn("RUN pip install --no-cache-dir fastapi uvicorn", df)
        self.assertIn("-r /tmp/.omni_ctx_", df)
        self.assertIn("RUN apt-get update && apt-get install -y git", df)
        self.assertIn('ENV APP_ENV="prod" PORT="8000"', df)
        self.assertIn("WORKDIR /app", df)
        self.assertIn("/app/app.cfg", df)
        self.assertIn('ENTRYPOINT ["python3", "-m", "uvicorn"]', df)
        self.assertIn('CMD ["main:app", "--host", "0.0.0.0"]', df)
        self.assertIn("FROM node:22-slim\nRUN npm install -g pnpm", branch_b.to_dockerfile())

        df_path = self.dir / "Dockerfile.custom"
        df_path.write_text("FROM alpine:3.19\nRUN apk add curl\n", encoding="utf-8")
        from_df = Image.from_dockerfile(df_path).env(FOO="bar")
        self.assertIn("FROM alpine:3.19\nRUN apk add curl\nENV FOO=\"bar\"", from_df.to_dockerfile())

        tag = branch_a.build(None, "omni-test:v1")
        self.assertEqual(tag, "omni-test:v1")
        self.assertEqual(self.rt_log()[-1][0], "build")
        self.assertEqual(self.rt_log()[-1][2], "omni-test:v1")

    def test_snapshot_registry_lifecycle(self):
        reg = SnapshotRegistry(self.agent)
        img = Image.debian_slim("3.12").pip_install("numpy")
        snap = reg.create("ml-base", img, cpu=4, memory="8g", disk="20g", gpu=1, activate=False)
        self.assertEqual(snap.state, "inactive")
        self.assertIn("RUN pip install --no-cache-dir numpy", snap.dockerfile or "")
        self.assertEqual([s.name for s in reg.list(include_inactive=False)], [])

        reg.activate("ml-base")
        got = reg.get("ml-base")
        self.assertIsNotNone(got)
        self.assertEqual((got["state"], got["cpu"], got["memory"], got["gpu"]), ("active", 4, "8g", 1))

        old_ts = got.last_used_at
        time.sleep(0.02)
        touched = reg.touch("ml-base")
        self.assertGreater(touched.last_used_at, old_ts)

        # Persisted across fresh SnapshotRegistry instance
        reg2 = SnapshotRegistry(self.agent)
        self.assertEqual(len(reg2.list()), 1)
        self.assertTrue(reg2.delete("ml-base"))
        self.assertIsNone(reg2.get("ml-base"))


class TestVolumeService(CapCase):
    def test_volumes_and_subpath_mount_safety(self):
        vols = VolumeService(self.agent)
        v1 = vols.create("shared-cache")
        custom_dir = self.dir / "custom-vol"
        v2 = vols.create("models", host_path=str(custom_dir))
        self.assertTrue(Path(v1.host_path).is_dir())
        self.assertEqual(os.path.abspath(str(custom_dir)), v2.host_path)

        with self.assertRaises(SandboxError):
            vols.create("shared-cache")

        binds = vols.resolve_mounts([
            VolumeMount(volume_id="shared-cache", mount_path="/cache", subpath="pip", read_only=False),
            VolumeMount(volume_id=v2.id, mount_path="/models", read_only=True),
        ])
        self.assertTrue(binds[0].endswith(":/cache:rw") and os.path.isdir(os.path.join(v1.host_path, "pip")))
        self.assertEqual(binds[1], f"{v2.host_path}:/models:ro")

        with self.assertRaises(SandboxError):
            VolumeMount(volume_id="shared-cache", mount_path="/bad", subpath="../../escape").to_docker_bind(v1.host_path)

        self.assertTrue(vols.delete("shared-cache", remove_data=True))
        self.assertFalse(Path(v1.host_path).exists())


class TestNetworkPolicyAndEgressProxy(unittest.TestCase):
    def setUp(self):
        self.received = []
        test_case = self

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n).decode("utf-8", "replace")
                test_case.received.append((self.path, dict(self.headers), body))
                resp = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def do_GET(self):
                test_case.received.append((self.path, dict(self.headers), ""))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.up_port = self.upstream.server_address[1]

    def tearDown(self):
        self.upstream.shutdown()
        self.upstream.server_close()

    def test_domain_cidr_allowlist_and_secret_injection_proxy(self):
        policy = NetworkPolicy(
            block_all=True,
            cidr_allow_list=["127.0.0.0/8"],
            domain_allow_list=["*.github.com"],
            credential_placeholders={"API_TOKEN": "sk-supersecret1234567890", "__CUSTOM__": "ghp_realTokenValue987654"},
        )
        self.assertTrue(policy.is_allowed("https://api.github.com/repos")[0])
        self.assertFalse(policy.is_allowed("https://evil-github.com/steal")[0])
        self.assertFalse(policy.is_allowed("https://example.com")[0])
        self.assertEqual(policy.container_env(), {"API_TOKEN": "<<OMNI_SECRET:API_TOKEN>>"})

        # Test proxy enforcing domain allowlist (localhost allowed only when explicitly added)
        strict_pol = NetworkPolicy(
            block_all=True,
            domain_allow_list=["127.0.0.1"],
            credential_placeholders={"API_TOKEN": "sk-supersecret1234567890"},
        )
        with EgressProxyServer(strict_pol) as proxy:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy.url}))
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.up_port}/v1/test",
                data=b'{"token": "<<OMNI_SECRET:API_TOKEN>>"}',
                headers={"Authorization": "Bearer <<OMNI_SECRET:API_TOKEN>>", "Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read()), {"ok": True})

            self.assertEqual(self.received[0][1]["Authorization"], "Bearer sk-supersecret1234567890")
            self.assertEqual(self.received[0][2], '{"token": "sk-supersecret1234567890"}')

            # Disallowed domain blocked with 403
            blocked_req = urllib.request.Request("http://example.invalid/exfil", method="GET")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(blocked_req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

            # Logs must NEVER leak real secrets
            serialized_logs = json.dumps(proxy.logs)
            self.assertNotIn("sk-supersecret1234567890", serialized_logs)
            self.assertTrue(proxy.logs[0]["allowed"])
            self.assertFalse(proxy.logs[1]["allowed"])

            # CONNECT tunneling: allowed vs blocked
            with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as sock:
                sock.sendall(b"CONNECT evil.example.com:443 HTTP/1.1\r\nHost: evil.example.com:443\r\n\r\n")
                resp_line = sock.recv(1024).decode("utf-8", "replace")
                self.assertIn("403", resp_line)

            with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as sock:
                sock.sendall(f"CONNECT 127.0.0.1:{self.up_port} HTTP/1.1\r\nHost: 127.0.0.1:{self.up_port}\r\n\r\n".encode("ascii"))
                hdr_buf = b""
                while b"\r\n\r\n" not in hdr_buf:
                    chunk = sock.recv(1024)
                    if not chunk:
                        break
                    hdr_buf += chunk
                self.assertIn("200", hdr_buf.decode("utf-8", "replace"))
                sock.sendall(f"GET /tunnel HTTP/1.1\r\nHost: 127.0.0.1:{self.up_port}\r\nConnection: close\r\n\r\n".encode("ascii"))
                tun_chunks = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    tun_chunks.append(chunk)
                self.assertIn("ok", b"".join(tun_chunks).decode("utf-8", "replace"))


class TestLocalContainerBackendLifecycle(CapCase, _FakeRuntimeMixin):
    def setUp(self):
        super().setUp()
        self._setup_fake_runtime()

    def tearDown(self):
        self._teardown_fake_runtime()
        super().tearDown()

    def test_hardening_flags_volumes_ports_and_lifecycle(self):
        backend = LocalContainerBackend(self.agent)
        vol = backend.volumes.create("data-vol")
        snap = backend.snapshots.create("py-snap", "python:3.12-slim", cpu=2, memory="2g")

        sbx = backend.create({
            "name": "worker-1",
            "snapshot": snap.name,
            "cwd": str(self.dir),
            "read_only": True,
            "user": "1000:1000",
            "gpu": "1",
            "ports": ["8080:80"],
            "volumes": [VolumeMount(volume_id="data-vol", mount_path="/data", read_only=True)],
            "labels": {"env": "ci", "team": "core"},
            "network_policy": {
                "block_all": True,
                "domain_allow_list": ["pypi.org"],
                "credential_placeholders": {"PYPI_TOKEN": "pypi-top-secret-value"},
            },
        })
        try:
            run = self.rt_log()[0]
            self.assertEqual(run[0], "run")
            # Hardening flags present before [image, "sleep", "infinity"]
            self.assertIn("--cap-drop=ALL", run)
            self.assertIn("--security-opt=no-new-privileges", run)
            self.assertIn("--pids-limit=256", run)
            self.assertIn("--read-only", run)
            self.assertIn("/tmp:rw,size=64m", run)
            self.assertEqual(run[run.index("--gpus") + 1], "1")
            self.assertEqual(run[run.index("--user") + 1], "1000:1000")
            self.assertEqual(run[run.index("-p") + 1], "8080:80")
            self.assertEqual(run[run.index("--memory") + 1], "2g")
            self.assertEqual(run[run.index("--cpus") + 1], "2")
            self.assertEqual(run[-3:], ["python:3.12-slim", "sleep", "infinity"])
            # Real secret NEVER passed to container -e flags; placeholder is passed instead
            joined = " ".join(run)
            self.assertNotIn("pypi-top-secret-value", joined)
            self.assertIn("PYPI_TOKEN=<<OMNI_SECRET:PYPI_TOKEN>>", run)
            self.assertIn("HTTP_PROXY=", joined)
            self.assertIn(f"{vol.host_path}:/data:ro", run)

            # Pause -> Unpause -> Stop -> Start -> Archive -> Recover -> Fork -> Resize -> Delete
            sbx = backend.pause(sbx.id)
            self.assertEqual(sbx.state, "paused")
            sbx = backend.unpause(sbx.id)
            self.assertEqual(sbx.state, "running")
            sbx = backend.stop(sbx.id)
            self.assertEqual(sbx.state, "stopped")
            sbx = backend.start(sbx.id)
            self.assertEqual(sbx.state, "running")

            sbx = backend.archive(sbx.id)
            self.assertEqual(sbx.state, "archived")
            self.assertTrue(sbx.snapshot_image and sbx.snapshot_image.startswith("omni-archive-"))
            sbx = backend.recover(sbx.id)
            self.assertEqual(sbx.state, "running")

            forked = backend.fork(sbx.id, new_name="worker-fork", labels={"role": "canary"})
            self.assertEqual(forked.state, "running")
            self.assertEqual(forked.labels["omni.forked_from"], sbx.id)
            self.assertEqual(forked.labels["role"], "canary")

            sbx = backend.resize(sbx.id, {"cpu": 4, "memory": "4g"})
            self.assertEqual((sbx.resources["cpu"], sbx.resources["memory"]), (4, "4g"))

            # Filtering list by states and labels
            listed = backend.list(states=["running"], labels={"role": "canary"})
            self.assertEqual([x.id for x in listed], [forked.id])

            # Persisted in <agent-dir>/sandboxes.json
            backend2 = LocalContainerBackend(self.agent)
            self.assertIsNotNone(backend2.get(sbx.id))
            self.assertIsNotNone(backend2.get(forked.id))
        finally:
            for item in list(backend.list()):
                backend.delete(item.id)

    def test_hardening_can_be_disabled_and_auto_policies_enforced(self):
        backend = LocalContainerBackend(self.agent)
        sbx = backend.create({
            "name": "auto-box",
            "image": "alpine:3.19",
            "hardening": False,
            "auto_stop_interval": 1.0,      # 1 minute
            "auto_archive_interval": 2.0,   # 2 minutes after stop
            "auto_delete_interval": 3.0,    # 3 minutes after archive
        })
        run = self.rt_log()[0]
        self.assertNotIn("--cap-drop=ALL", run)
        self.assertNotIn("--security-opt=no-new-privileges", run)

        t0 = sbx.last_activity
        self.assertEqual(backend.enforce_auto_policies(now=t0 + 10), [])
        acts1 = backend.enforce_auto_policies(now=t0 + 70)
        self.assertEqual(acts1, [{"id": sbx.id, "action": "stopped"}])
        self.assertEqual(backend.get(sbx.id).state, "stopped")

        t_stop = backend.get(sbx.id).stopped_at
        acts2 = backend.enforce_auto_policies(now=t_stop + 130)
        self.assertEqual(acts2, [{"id": sbx.id, "action": "archived"}])
        self.assertEqual(backend.get(sbx.id).state, "archived")

        t_arch = backend.get(sbx.id).archived_at
        acts3 = backend.enforce_auto_policies(now=t_arch + 190)
        self.assertEqual(acts3, [{"id": sbx.id, "action": "deleted"}])
        self.assertIsNone(backend.get(sbx.id))


class TestContainerNativeAPIs(CapCase, _FakeRuntimeMixin):
    def setUp(self):
        super().setUp()
        self._setup_fake_runtime()
        self.backend = LocalContainerBackend(self.agent)
        self.sbx = self.backend.create({"name": "native-box", "image": "python:3.12-slim", "cwd": str(self.dir)})

    def tearDown(self):
        self.backend.delete(self.sbx.id)
        self._teardown_fake_runtime()
        super().tearDown()

    def test_sandbox_fs_operations_and_binary_transfer(self):
        fs = self.backend.fs(self.sbx.id)
        fs.write_file("src/app.py", "def greet():\n    return 'hello world'\n")
        self.assertIn("hello world", fs.read_file("src/app.py"))

        # Binary upload/download roundtrip
        raw_bin = b"\x89PNG\r\n\x1a\n\x00\xff\xfe\xfd"
        fs.upload_file(raw_bin, "assets/logo.png")
        dl_path = self.dir / "downloaded.png"
        got_bin = fs.download_file("assets/logo.png", local_path=dl_path)
        self.assertEqual(got_bin, raw_bin)
        self.assertEqual(dl_path.read_bytes(), raw_bin)

        listing = fs.list_files("src")
        self.assertEqual([e["name"] for e in listing], ["app.py"])
        self.assertEqual(fs.find_files(".", "*.py"), ["src/app.py"])

        hits = fs.search_files(".", "hello")
        self.assertEqual((hits[0]["file"], hits[0]["line"]), ("src/app.py", 2))

        rep = fs.replace_in_files(["src/app.py"], "hello world", "hello daytona")
        self.assertEqual(rep[0]["replacements"], 1)
        self.assertIn("hello daytona", fs.read_file("src/app.py"))

        fs.move_files("src/app.py", "src/main.py")
        self.assertEqual(fs.find_files("src", "*.py"), ["main.py"])
        fs.set_permissions("src/main.py", mode="644")
        fs.delete_file("assets", recursive=True)
        with self.assertRaises(SandboxError):
            fs.read_file("assets/logo.png")

    def test_sandbox_git_operations(self):
        # Initialize a git repo inside the container workspace
        ws = self.fake_root / "containers" / self.sbx.name / "workspace"
        subprocess.run(["git", "init"], cwd=ws, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=ws, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws, check=True, capture_output=True)

        fs = self.backend.fs(self.sbx.id)
        git = self.backend.git(self.sbx.id)
        fs.write_file("README.md", "v1\n")
        git.add(".", ["README.md"])
        c1 = git.commit(".", "initial")
        self.assertTrue(c1["sha"])

        st = git.status(".")
        self.assertEqual(st["file_status"], [])
        git.create_branch(".", "feat/daytona", checkout=True)
        self.assertIn("feat/daytona", git.branches("."))

        fs.write_file("README.md", "v2\n")
        self.assertIn("+v2", git.diff("."))
        self.assertEqual(git.status(".")["file_status"][0]["name"], "README.md")

    def test_process_sessions_pty_stateful_code_interpreter_and_lsp(self):
        proc = self.backend.process(self.sbx.id)
        proc.create_session("bg")
        sync_res = proc.exec_async("bg", "echo sync-ok", run_async=False)
        self.assertIn("sync-ok", sync_res["output"])

        async_res = proc.exec_async("bg", "interactive-echo", run_async=True)
        proc.send_input("bg", async_res["cmd_id"], "ping\nquit\n")
        deadline = time.time() + 5
        out = ""
        while time.time() < deadline:
            out = proc.logs("bg", async_res["cmd_id"])
            if "ECHO:ping" in out:
                break
            time.sleep(0.05)
        self.assertIn("ECHO:ping", out)
        self.assertEqual(len(proc.list_sessions()), 1)
        self.assertTrue(proc.delete_session("bg"))

        pty_res = proc.exec_pty("tput cols", cols=120, rows=40)
        self.assertIn("PTY(120x40)", pty_res.output)

        # Stateful Python CodeInterpreter across calls
        ci = self.backend.code_interpreter(self.sbx.id)
        ctx = ci.create_context()
        r1 = ci.run_code("x = 21\ndef twice(n):\n    return n * 2\n", context_id=ctx["id"])
        self.assertEqual(r1.exit_code, 0)
        r2 = ci.run_code("twice(x)", context_id=ctx["id"])
        self.assertEqual((r2.exit_code, r2.output.strip()), (0, "42"))
        self.assertTrue(ci.delete_context(ctx["id"]))

        # Container-native LSP over exec -i
        lsp = self.backend.lsp(self.sbx.id, command=["mock-lsp"])
        try:
            lsp.start()
            lsp.did_open("/workspace/app.py", text="def hello_fn():\n    pass\n")
            syms = lsp.document_symbols("/workspace/app.py")
            self.assertEqual(syms[0]["name"], "hello_fn")
            comp = lsp.completions("/workspace/app.py", 0, 1)
            self.assertEqual(comp["items"][0]["label"], "print")
            hov = lsp.hover("/workspace/app.py", 0, 4)
            self.assertIn("hello_fn", hov["contents"]["value"])
            lsp.did_close("/workspace/app.py")
        finally:
            lsp.stop()


class TestIsolatedFsAndCapabilityWiring(CapCase, _FakeRuntimeMixin):
    def setUp(self):
        super().setUp()
        self._setup_fake_runtime()

    def tearDown(self):
        self._teardown_fake_runtime()
        super().tearDown()

    def test_isolate_fs_tools_management_tool_and_slash_commands(self):
        (self.profiles / "iso.json").write_text(json.dumps({
            "name": "iso",
            "extends": "lean",
            "capabilities": ["sandbox"],
            "sandbox": {"image": "python:3.12-slim", "isolate_fs": True, "ports": ["8080:8080"]},
        }), encoding="utf-8")
        s = self.session(profile="iso")
        for tname in ("bash", "read", "write", "edit", "ls", "find", "grep", "sandbox"):
            self.assertEqual(s.all_tools()[tname].source, "capability:sandbox")

        # Write via isolated tool goes into container root, NOT host cwd
        self.call(s, "write", {"path": "inside.txt", "content": "alpha\nbeta\ngamma\n"})
        self.assertFalse((self.dir / "inside.txt").exists())
        read_out = self.text(self.call(s, "read", {"path": "inside.txt", "offset": 2, "limit": 1}))
        self.assertTrue(read_out.startswith("beta"))
        self.assertIn("offset=3", read_out)

        ed = self.call(s, "edit", {"path": "inside.txt", "edits": [{"oldText": "beta", "newText": "BETA"}]})
        self.assertFalse(ed.get("isError", False))
        self.assertIn("BETA", self.text(self.call(s, "read", {"path": "inside.txt"})))
        self.assertIn("inside.txt", self.text(self.call(s, "ls", {"path": "."})))
        self.assertIn("inside.txt", self.text(self.call(s, "find", {"pattern": "*.txt"})))
        self.assertIn("BETA", self.text(self.call(s, "grep", {"pattern": "BETA"})))

        # Management tool actions
        c_res = self.call(s, "sandbox", {"action": "code_run", "code": "val = 7 * 6\nval"})
        self.assertEqual(self.text(c_res).strip(), "42")
        l_res = self.call(s, "sandbox", {"action": "list"})
        self.assertIn("running", self.text(l_res))
        p_res = self.call(s, "sandbox", {"action": "preview", "port": 8080})
        self.assertIn("http://127.0.0.1:8080", self.text(p_res))

        # Slash commands
        port = Port()
        cmds = Commands(s, port)
        cmds.run("sandbox", "volumes create myvol")
        self.assertIn("myvol", port.notes[-1][1])
        cmds.run("sandbox", "preview 8080")
        self.assertIn("http://127.0.0.1:8080", port.notes[-1][1])
        cmds.run("sandbox", "network allow pypi.org")
        self.assertIn("Allowed domain 'pypi.org'", port.notes[-1][1])
        s.shutdown()


class TestWorktreeBackend(CapCase):
    def setUp(self):
        super().setUp()
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "omni@example.com"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Omni"], cwd=self.repo, check=True, capture_output=True)
        (self.repo / "app.py").write_bytes(b"VALUE = 1\n")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.repo, check=True, capture_output=True)

    def test_worktree_lifecycle_fs_code_interpreter_and_merge(self):
        # Uncommitted tracked change should carry into the worktree
        (self.repo / "app.py").write_bytes(b"VALUE = 2\n")
        wb = WorktreeBackend(self.agent, repo_dir=str(self.repo))
        wt = wb.create({"name": "feature-wt", "cwd": str(self.repo)})
        self.assertTrue(os.path.isdir(wt.worktree_path))
        fs = wb.fs(wt.id)
        self.assertEqual(fs.read_file("app.py").replace("\r\n", "\n"), "VALUE = 2\n")

        # Path escape rejected
        with self.assertRaises(SandboxError):
            fs.read_file("../outside.txt")

        # Reset main repo change so fast-forward merge is clean
        subprocess.run(["git", "checkout", "--", "app.py"], cwd=self.repo, check=True, capture_output=True)

        fs.write_file("app.py", "VALUE = 99\n")
        self.assertIn("+VALUE = 99", wb.diff(wt.id))

        # SandboxGit inside worktree
        wgit = wb.git(wt.id)
        self.assertEqual(wgit.status()["file_status"][0]["name"], "app.py")
        self.assertIn(wt.branch, wgit.branches())

        # Archive and recover worktree
        wt = wb.archive(wt.id)
        self.assertEqual(wt.state, "archived")
        self.assertFalse(os.path.exists(wt.worktree_path))
        wt = wb.recover(wt.id)
        self.assertEqual(wt.state, "running")
        self.assertEqual(fs.read_file("app.py").replace("\r\n", "\n"), "VALUE = 99\n")

        # Stateful Python CodeInterpreter inside worktree
        ci = wb.code_interpreter(wt.id)
        ci.run_code("a = 10")
        res = ci.run_code("a + 5")
        self.assertEqual(res.output.strip(), "15")

        # Fork creates another branch/worktree, discard cleans it up
        wt_fork = wb.fork(wt.id, new_name="forked-wt")
        self.assertTrue(wb.discard(wt_fork.id))

        # Merge worktree back to main checkout
        ok, msg = wb.merge(wt.id)
        self.assertTrue(ok, msg)
        self.assertEqual((self.repo / "app.py").read_bytes().replace(b"\r\n", b"\n"), b"VALUE = 99\n")
        self.assertEqual(wb.list(), [])

    def test_worktree_session_capability(self):
        (self.profiles / "wt.json").write_text(json.dumps({
            "name": "wt",
            "extends": "lean",
            "capabilities": ["sandbox"],
            "sandbox": {"backend": "worktree", "isolate_fs": True},
        }), encoding="utf-8")
        s = self.session(profile="wt", cwd=str(self.repo))
        r = self.call(s, "write", {"path": "wt_file.txt", "content": "isolated\n"})
        self.assertFalse(r.get("isError", False))
        self.assertFalse((self.repo / "wt_file.txt").exists())
        port = Port()
        Commands(s, port).run("sandbox", "worktree list")
        self.assertIn("omni/", port.notes[-1][1])
        s.shutdown()


class TestDaytonaApiBackend(CapCase):
    def setUp(self):
        super().setUp()
        self.state = {
            "sandboxes": {},
            "snapshots": {},
            "volumes": {},
            "files": {},
            "sessions": {},
            "contexts": {},
            "lsp_open": [],
            "auth_headers": [],
            "expired_tokens": [],
            "revoked_ssh": [],
        }
        st = self.state
        test_case = self

        class MockDaytonaHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, payload):
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                self.send_response(code)
                if not isinstance(payload, bytes):
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n > 0 else b""

            def _json(self):
                raw = self._body()
                return json.loads(raw.decode("utf-8")) if raw else {}

            def do_GET(self):
                st["auth_headers"].append(self.headers.get("Authorization"))
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                if path == "/sandbox":
                    items = list(st["sandboxes"].values())
                    if "states" in qs:
                        want = set(qs["states"][0].split(","))
                        items = [x for x in items if x["state"] in want]
                    return self._send(200, items)
                if path == "/snapshots":
                    return self._send(200, list(st["snapshots"].values()))
                if path == "/volumes":
                    return self._send(200, list(st["volumes"].values()))
                if path.startswith("/sandbox/") and "/ports/" in path:
                    parts = path.strip("/").split("/")
                    sid, port = parts[1], int(parts[3])
                    kind = parts[4]
                    if kind == "preview-url":
                        return self._send(200, {"url": f"https://{port}-{sid}.daytona.app", "token": "tok-prev"})
                    if kind == "signed-preview-url":
                        return self._send(200, {"url": f"https://{port}-{sid}.daytona.app?token=sig-1", "token": "sig-1"})
                if path.startswith("/sandbox/"):
                    sid = path.split("/")[2]
                    sbx = st["sandboxes"].get(sid)
                    return self._send(200, sbx) if sbx else self._send(404, {"message": "not found"})
                if path.startswith("/toolbox/"):
                    parts = path.strip("/").split("/", 2)
                    sid, sub = parts[1], "/" + parts[2]
                    if sub == "/files/download":
                        fp = qs["path"][0]
                        data = st["files"].get((sid, fp))
                        return self._send(200, data) if data is not None else self._send(404, {"message": "ENOENT"})
                    if sub == "/files":
                        return self._send(200, [{"name": k[1], "path": k[1], "is_dir": False, "size": len(v)}
                                                for k, v in st["files"].items() if k[0] == sid])
                    if sub == "/files/find":
                        return self._send(200, [k[1] for k in st["files"] if k[0] == sid])
                    if sub == "/files/search":
                        pat = qs.get("pattern", [""])[0]
                        return self._send(200, [{"file": k[1], "line": 1, "content": v.decode("utf-8", "replace")}
                                                for k, v in st["files"].items() if k[0] == sid and pat in v.decode("utf-8", "replace")])
                    if sub == "/git/status":
                        return self._send(200, {"current_branch": "main", "file_status": []})
                    if sub == "/git/branches":
                        return self._send(200, ["main", "dev"])
                    if sub == "/git/diff":
                        return self._send(200, {"diff": "+mock"})
                    if sub == "/process/session":
                        return self._send(200, list(st["sessions"].values()))
                    if sub.endswith("/logs"):
                        return self._send(200, {"logs": "async-output\n"})
                    if sub == "/lsp/document-symbols":
                        return self._send(200, [{"name": "fn_remote", "kind": 12}])
                self._send(404, {"message": f"unhandled GET {path}"})

            def do_POST(self):
                st["auth_headers"].append(self.headers.get("Authorization"))
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                if path == "/sandbox":
                    body = self._json()
                    sid = f"dtn-{len(st['sandboxes']) + 1}"
                    rec = {
                        "id": sid,
                        "name": body.get("name") or sid,
                        "image": body.get("image") or body.get("snapshot") or "python:3.12-slim",
                        "state": "started",
                        "cpu": body.get("cpu", 2),
                        "memory": body.get("memory", 4),
                        "labels": body.get("labels") or {},
                        "toolboxUrl": f"http://127.0.0.1:{test_case.port}/toolbox/{sid}",
                    }
                    st["sandboxes"][sid] = rec
                    return self._send(200, rec)
                if path == "/snapshots":
                    body = self._json()
                    rec = {"id": f"snap-{len(st['snapshots']) + 1}", **body}
                    st["snapshots"][rec["id"]] = rec
                    return self._send(200, rec)
                if path == "/volumes":
                    body = self._json()
                    rec = {"id": f"vol-{len(st['volumes']) + 1}", **body}
                    st["volumes"][rec["id"]] = rec
                    return self._send(200, rec)
                if path.startswith("/sandbox/"):
                    parts = path.strip("/").split("/")
                    sid = parts[1]
                    sbx = st["sandboxes"].get(sid)
                    if not sbx:
                        return self._send(404, {"message": "not found"})
                    action = parts[2]
                    if action in ("start", "recover", "unpause"):
                        sbx["state"] = "started"
                        return self._send(200, sbx)
                    if action == "stop":
                        sbx["state"] = "stopped"
                        return self._send(200, sbx)
                    if action == "pause":
                        sbx["state"] = "paused"
                        return self._send(200, sbx)
                    if action == "archive":
                        sbx["state"] = "archived"
                        return self._send(200, sbx)
                    if action == "resize":
                        sbx.update(self._json())
                        return self._send(200, sbx)
                    if action == "fork":
                        body = self._json()
                        fid = f"dtn-fork-{len(st['sandboxes']) + 1}"
                        frec = dict(sbx, id=fid, name=body.get("name") or fid, labels=body.get("labels") or {},
                                    toolboxUrl=f"http://127.0.0.1:{test_case.port}/toolbox/{fid}")
                        st["sandboxes"][fid] = frec
                        return self._send(200, frec)
                    if action == "refresh-activity":
                        return self._send(200, sbx)
                    if action == "ssh-access":
                        return self._send(200, {"token": "ssh-tok-1", "sshCommand": f"ssh ssh-tok-1@ssh.daytona.app"})
                    if action == "ports" and "expire" in parts:
                        st["expired_tokens"].append(parts[-2])
                        return self._send(200, {"expired": True})
                if path.startswith("/toolbox/"):
                    parts = path.strip("/").split("/", 2)
                    sid, sub = parts[1], "/" + parts[2]
                    if sub == "/files/upload":
                        st["files"][(sid, qs["path"][0])] = self._body()
                        return self._send(200, {"ok": True})
                    if sub == "/files/move":
                        src, dst = qs["source"][0], qs["destination"][0]
                        st["files"][(sid, dst)] = st["files"].pop((sid, src), b"")
                        return self._send(200, {"ok": True})
                    if sub == "/files/replace":
                        body = self._json()
                        for fp in body["files"]:
                            txt = st["files"][(sid, fp)].decode("utf-8").replace(body["pattern"], body["newValue"])
                            st["files"][(sid, fp)] = txt.encode("utf-8")
                        return self._send(200, [{"file": fp, "success": True, "replacements": 1} for fp in body["files"]])
                    if sub == "/files/permissions":
                        return self._send(200, {"ok": True})
                    if sub.startswith("/git/"):
                        return self._send(200, {"sha": "abc123", "ok": True})
                    if sub == "/process/execute":
                        body = self._json()
                        return self._send(200, {"exitCode": 0, "result": f"remote:{body['command']}"})
                    if sub == "/process/session":
                        body = self._json()
                        st["sessions"][body["sessionId"]] = {"session_id": body["sessionId"]}
                        return self._send(200, st["sessions"][body["sessionId"]])
                    if sub.startswith("/process/session/") and sub.endswith("/exec"):
                        return self._send(200, {"cmd_id": "cmd-1", "exit_code": 0, "output": "ok"})
                    if sub.endswith("/input"):
                        return self._send(200, {"ok": True})
                    if sub == "/process/interpreter/context":
                        body = self._json()
                        cid = "ctx-remote-1"
                        st["contexts"][cid] = {"id": cid, **body}
                        return self._send(200, st["contexts"][cid])
                    if sub == "/process/code-run":
                        body = self._json()
                        return self._send(200, {"exitCode": 0, "result": f"eval({body['code']})", "stdout": "84"})
                    if sub.startswith("/lsp/"):
                        body = self._json()
                        st["lsp_open"].append((sub, body))
                        return self._send(200, {"items": [{"label": "remote_sym"}]} if "completions" in sub else {"ok": True})
                self._send(404, {"message": f"unhandled POST {path}"})

            def do_DELETE(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                if path.startswith("/sandbox/") and path.endswith("/ssh-access"):
                    st["revoked_ssh"].append(qs.get("token", [""])[0])
                    return self._send(200, {"revoked": True})
                if path.startswith("/sandbox/"):
                    sid = path.split("/")[2]
                    st["sandboxes"].pop(sid, None)
                    return self._send(200, {"deleted": True})
                if path.startswith("/snapshots/"):
                    st["snapshots"].pop(path.split("/")[2], None)
                    return self._send(200, {"deleted": True})
                if path.startswith("/volumes/"):
                    st["volumes"].pop(path.split("/")[2], None)
                    return self._send(200, {"deleted": True})
                if path.startswith("/toolbox/"):
                    parts = path.strip("/").split("/", 2)
                    sid, sub = parts[1], "/" + parts[2]
                    if sub == "/files":
                        st["files"].pop((sid, qs["path"][0]), None)
                        return self._send(200, {"ok": True})
                    if sub.startswith("/process/session/"):
                        st["sessions"].pop(sub.split("/")[-1], None)
                        return self._send(200, {"deleted": True})
                self._send(404, {"message": f"unhandled DELETE {path}"})

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockDaytonaHandler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.api_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def test_daytona_rest_and_toolbox_full_lifecycle(self):
        backend = DaytonaApiBackend(
            api_key="dtn-test-key",
            api_url=self.api_url,
            target="us",
            organization_id="org-1",
            use_sdk=False,
        )
        sbx = backend.create({"name": "cloud-box", "image": Image.debian_slim("3.12"), "cpu": 4, "memory": 8})
        self.assertEqual(sbx.state, "started")
        self.assertIn("Bearer dtn-test-key", self.state["auth_headers"])

        # Lifecycle
        self.assertEqual(backend.stop(sbx.id).state, "stopped")
        self.assertEqual(backend.start(sbx.id).state, "started")
        self.assertEqual(backend.pause(sbx.id).state, "paused")
        self.assertEqual(backend.unpause(sbx.id).state, "started")
        self.assertEqual(backend.archive(sbx.id).state, "archived")
        self.assertEqual(backend.recover(sbx.id).state, "started")
        resized = backend.resize(sbx.id, {"cpu": 8, "memory": 16})
        self.assertEqual((resized.resources["cpu"], resized.resources["memory"]), (8, 16))
        forked = backend.fork(sbx.id, new_name="cloud-fork")
        self.assertEqual(forked.name, "cloud-fork")
        self.assertGreaterEqual(len(backend.list(states=["started"])), 2)

        # Preview & SSH
        prev = backend.get_preview_link(sbx.id, 3000)
        self.assertIn("3000", prev["url"])
        signed = backend.create_signed_preview_url(sbx.id, 3000, expires_in_seconds=600)
        self.assertEqual(signed["token"], "sig-1")
        backend.expire_signed_preview_url(sbx.id, 3000, "sig-1")
        self.assertEqual(self.state["expired_tokens"], ["sig-1"])
        ssh = backend.create_ssh_access(sbx.id, 30)
        self.assertEqual(ssh["token"], "ssh-tok-1")
        backend.revoke_ssh_access(sbx.id, "ssh-tok-1")
        self.assertEqual(self.state["revoked_ssh"], ["ssh-tok-1"])

        # Snapshots & Volumes
        snap = backend.create_snapshot("dtn-snap", "python:3.12-slim")
        self.assertEqual(len(backend.list_snapshots()), 1)
        self.assertTrue(backend.delete_snapshot(snap["id"]))
        vol = backend.create_volume("dtn-vol")
        self.assertEqual(len(backend.list_volumes()), 1)
        self.assertTrue(backend.delete_volume(vol["id"]))

        # Toolbox FS / Git / Process / CodeInterpreter / LSP
        fs = backend.fs(sbx.id)
        fs.write_file("/workspace/hello.py", "print('hi')\n")
        self.assertEqual(fs.read_file("/workspace/hello.py"), "print('hi')\n")
        fs.replace_in_files(["/workspace/hello.py"], "hi", "daytona")
        self.assertIn("daytona", fs.read_file("/workspace/hello.py"))
        self.assertEqual(fs.search_files("/workspace", "daytona")[0]["file"], "/workspace/hello.py")
        fs.move_files("/workspace/hello.py", "/workspace/moved.py")
        self.assertEqual(fs.find_files("/workspace"), ["/workspace/moved.py"])

        git = backend.git(sbx.id)
        self.assertEqual(git.status()["current_branch"], "main")
        self.assertEqual(git.branches(), ["main", "dev"])

        proc = backend.process(sbx.id)
        self.assertEqual(proc.exec("pytest -q").output, "remote:pytest -q")
        proc.create_session("s1")
        proc.exec_async("s1", "tail -f log", run_async=True)
        self.assertIn("async-output", proc.logs("s1", "cmd-1"))
        proc.delete_session("s1")

        ci = backend.code_interpreter(sbx.id)
        ctx = ci.create_context()
        self.assertEqual(ci.run_code("40 + 44", context_id=ctx["id"]).stdout, "84")

        lsp = backend.lsp(sbx.id)
        lsp.start()
        lsp.did_open("/workspace/moved.py", text="def fn_remote(): pass")
        self.assertEqual(lsp.document_symbols("/workspace/moved.py")[0]["name"], "fn_remote")
        self.assertEqual(lsp.completions("/workspace/moved.py", 0, 1)["items"][0]["label"], "remote_sym")
        lsp.stop()

        self.assertTrue(backend.delete(forked.id))
        self.assertTrue(backend.delete(sbx.id))

    def test_daytona_capability_session_wiring(self):
        (self.profiles / "dtn.json").write_text(json.dumps({
            "name": "dtn",
            "extends": "lean",
            "capabilities": ["sandbox"],
            "sandbox": {"backend": "daytona", "api_key": "k1", "api_url": self.api_url, "isolate_fs": True},
        }), encoding="utf-8")
        s = self.session(profile="dtn")
        b = self.call(s, "bash", {"command": "echo cloud"})
        self.assertEqual(self.text(b), "remote:echo cloud")
        w = self.call(s, "write", {"path": "/workspace/note.txt", "content": "hello cloud"})
        self.assertFalse(w.get("isError", False))
        self.assertEqual(self.text(self.call(s, "read", {"path": "/workspace/note.txt"})), "hello cloud")
        port = Port()
        Commands(s, port).run("sandbox", "preview 3000")
        self.assertIn("3000", port.notes[-1][1])
        s.shutdown()


if __name__ == "__main__":
    unittest.main()
