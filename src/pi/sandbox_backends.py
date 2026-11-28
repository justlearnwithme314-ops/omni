"""Daytona-compatible sandbox infrastructure for Omni.

Provides:
- Fluent declarative ``Image`` builder (``to_dockerfile()``, ``build()``)
- Persistent ``SnapshotRegistry`` (``<agent-dir>/sandbox_snapshots.json``)
- Managed ``VolumeService`` & ``VolumeMount`` (``<agent-dir>/sandbox_volumes.json``)
- ``NetworkPolicy`` & stdlib ``EgressProxyServer`` (domain/CIDR allowlist + secret placeholder injection)
- Container-native ``SandboxFS``, ``SandboxGit``, ``SandboxProcess`` (sessions & PTY),
  stateful ``CodeInterpreter``, and ``SandboxLSP``
- ``SandboxBackend`` ABC with three concrete implementations:
  1. ``LocalContainerBackend`` (Docker / Podman CLI)
  2. ``WorktreeBackend`` (Git worktree isolation)
  3. ``DaytonaApiBackend`` (Daytona REST + Toolbox client, with optional lazy ``daytona`` SDK)
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import ast
import base64
import collections
import contextlib
from dataclasses import asdict, dataclass, field
import difflib
import fnmatch
import http.client
import http.server
import importlib
import importlib.util
import io
import ipaddress
import json
import os
from pathlib import Path
import pickle
import posixpath
import re
import secrets
import selectors
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union
import urllib.error
import urllib.parse
import urllib.request

from .tools.shell import find_shell


# --------------------------------------------------------------------------- errors & helpers
class SandboxError(RuntimeError):
    """Raised when a sandbox backend operation fails."""


class _DictAccessMixin:
    """Allow both attribute and dict-style access on record dataclasses."""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)  # type: ignore[arg-type]

    def __getitem__(self, key: str) -> Any:
        if hasattr(self, key):
            return getattr(self, key)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and hasattr(self, key)


@dataclass
class Resources(_DictAccessMixin):
    cpu: Optional[Union[int, float, str]] = None
    memory: Optional[Union[int, float, str]] = None
    disk: Optional[Union[int, float, str]] = None
    gpu: Optional[Union[int, float, str]] = None
    pids_limit: int = 256


@dataclass
class ExecResult(_DictAccessMixin):
    exit_code: Optional[int]
    stdout: str = ""
    stderr: str = ""
    output: str = ""
    timed_out: bool = False
    artifacts: Optional[Dict[str, Any]] = None


@dataclass
class VolumeMount(_DictAccessMixin):
    volume_id: str
    mount_path: str
    subpath: Optional[str] = None
    read_only: bool = False

    def to_docker_bind(self, host_root: str) -> str:
        root = os.path.abspath(host_root)
        target = root
        if self.subpath:
            clean = self.subpath.strip("/\\")
            candidate = os.path.abspath(os.path.join(root, clean))
            if candidate != root and not candidate.startswith(root + os.sep):
                raise SandboxError(f"VolumeMount subpath escapes volume root: {self.subpath!r}")
            target = candidate
        os.makedirs(target, exist_ok=True)
        mode = "ro" if self.read_only else "rw"
        return f"{target}:{self.mount_path}:{mode}"


@dataclass
class VolumeRecord(_DictAccessMixin):
    id: str
    name: str
    host_path: str
    created_at: float
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SnapshotRecord(_DictAccessMixin):
    id: str
    name: str
    image: str
    dockerfile: Optional[str] = None
    cpu: Optional[Union[int, float, str]] = None
    memory: Optional[Union[int, float, str]] = None
    disk: Optional[Union[int, float, str]] = None
    gpu: Optional[Union[int, float, str]] = None
    state: str = "active"
    created_at: float = 0.0
    last_used_at: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SandboxInfo(_DictAccessMixin):
    id: str
    name: str
    backend: str
    image: str
    state: str = "created"
    workdir: str = "/workspace"
    cwd: Optional[str] = None
    mount: str = "rw"
    network: bool = False
    hardening: bool = True
    read_only: bool = False
    user: Optional[str] = None
    env: Dict[str, str] = field(default_factory=dict)
    ports: List[Union[str, int]] = field(default_factory=list)
    volumes: List[Dict[str, Any]] = field(default_factory=list)
    labels: Dict[str, str] = field(default_factory=dict)
    resources: Dict[str, Any] = field(default_factory=dict)
    network_policy: Optional[Dict[str, Any]] = None
    auto_stop_interval: Optional[float] = 15.0
    auto_archive_interval: Optional[float] = None
    auto_delete_interval: Optional[float] = None
    created_at: float = 0.0
    last_activity: float = 0.0
    stopped_at: Optional[float] = None
    archived_at: Optional[float] = None
    snapshot_image: Optional[str] = None
    toolbox_url: Optional[str] = None
    target: Optional[str] = None
    ephemeral: bool = False
    container_created: bool = False
    branch: Optional[str] = None
    base_commit: Optional[str] = None
    worktree_path: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


def _format_memory_flag(mem: Any) -> Optional[str]:
    if mem is None or mem == "":
        return None
    if isinstance(mem, (int, float)):
        if float(mem).is_integer():
            return f"{int(mem)}g"
        return f"{max(1, int(float(mem) * 1024))}m"
    return str(mem)


def _normalize_resources(res: Any) -> Dict[str, Any]:
    if res is None:
        return {}
    if isinstance(res, Resources):
        raw = res.to_dict()
    elif isinstance(res, dict):
        raw = dict(res)
    else:
        return {}
    out: Dict[str, Any] = {}
    for k in ("cpu", "memory", "disk", "gpu", "pids_limit"):
        if raw.get(k) is not None:
            out[k] = raw[k]
    return out


class _JsonStore:
    """Thread-safe atomic JSON file persistence."""

    def __init__(self, path: Union[str, Path]):
        self.path = Path(path)
        self._lock = threading.RLock()

    def read(self, default: Any) -> Any:
        with self._lock:
            if not self.path.exists():
                return json.loads(json.dumps(default))
            try:
                return json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return json.loads(json.dumps(default))

    def write(self, data: Any) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=self.path.stem + "-", suffix=".tmp", dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, sort_keys=True)
                os.replace(tmp, self.path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    def update(self, fn: Callable[[Any], Any], default: Any) -> Any:
        with self._lock:
            data = self.read(default)
            res = fn(data)
            self.write(data)
            return res


def _default_runtime() -> Optional[List[str]]:
    custom = os.environ.get("OMNI_SANDBOX_RUNTIME")
    if custom is not None:
        if not custom.strip():
            return None
        return [t.strip('"') for t in shlex.split(custom, posix=os.name != "nt")]
    for name in ("docker", "podman"):
        found = shutil.which(name)
        if found:
            return [found]
    return None


def _posix_resolve(path: str, workdir: str) -> str:
    p = (path or ".").replace("\\", "/").strip()
    if p.startswith("@"):
        p = p[1:]
    if not p:
        p = "."
    if posixpath.isabs(p):
        return posixpath.normpath(p)
    return posixpath.normpath(posixpath.join(workdir or "/workspace", p))


def _host_confine(path: str, root: str) -> str:
    root_abs = os.path.abspath(root)
    raw = (path or ".").strip()
    if raw.startswith("@"):
        raw = raw[1:]
    if not raw or raw == ".":
        return root_abs
    if os.path.isabs(raw):
        cand = os.path.abspath(raw)
    else:
        cand = os.path.abspath(os.path.join(root_abs, raw))
    if cand != root_abs and not cand.startswith(root_abs + os.sep):
        raise SandboxError(f"Path '{path}' escapes sandbox root '{root_abs}'")
    return cand


# --------------------------------------------------------------------------- Fluent Image Builder
class Image:
    """Immutable fluent Dockerfile builder modeled on Daytona's ``Image``."""

    def __init__(
        self,
        base_image: Optional[str] = None,
        lines: Optional[List[str]] = None,
        context_files: Optional[List[Tuple[Path, str]]] = None,
    ):
        self._base_image = base_image
        self._lines: List[str] = list(lines or ([f"FROM {base_image}"] if base_image else []))
        self._context_files: List[Tuple[Path, str]] = list(context_files or [])

    def _clone(self, extra_lines: Sequence[str] = (), extra_files: Sequence[Tuple[Path, str]] = ()) -> "Image":
        return Image(
            base_image=self._base_image,
            lines=self._lines + list(extra_lines),
            context_files=self._context_files + list(extra_files),
        )

    @classmethod
    def base(cls, image: str) -> "Image":
        if not image or not str(image).strip():
            raise ValueError("base image must not be empty")
        return cls(base_image=str(image).strip())

    @classmethod
    def debian_slim(cls, python_version: str = "3.12") -> "Image":
        return cls.base(f"python:{python_version}-slim")

    @classmethod
    def from_dockerfile(cls, path: Union[str, Path]) -> "Image":
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"Dockerfile not found: {p}")
        content = p.read_text(encoding="utf-8")
        lines = content.splitlines()
        base = None
        for ln in lines:
            stripped = ln.strip()
            if stripped.upper().startswith("FROM "):
                base = stripped.split(None, 1)[1].strip()
                break
        return cls(base_image=base, lines=lines)

    def pip_install(
        self,
        *packages: Union[str, Sequence[str]],
        find_links: Optional[Sequence[str]] = None,
        index_url: Optional[str] = None,
        extra_index_url: Optional[str] = None,
    ) -> "Image":
        pkgs: List[str] = []
        for item in packages:
            if isinstance(item, (list, tuple)):
                pkgs.extend(str(x) for x in item if str(x).strip())
            elif str(item).strip():
                pkgs.append(str(item).strip())
        if not pkgs:
            return self._clone()
        flags: List[str] = ["--no-cache-dir"]
        if index_url:
            flags += ["--index-url", shlex.quote(index_url)]
        if extra_index_url:
            flags += ["--extra-index-url", shlex.quote(extra_index_url)]
        for link in find_links or ():
            flags += ["-f", shlex.quote(str(link))]
        quoted = " ".join(shlex.quote(p) for p in pkgs)
        return self._clone([f"RUN pip install {' '.join(flags)} {quoted}"])

    def pip_install_from_requirements(self, path: Union[str, Path]) -> "Image":
        p = Path(path)
        staged = f".omni_ctx_{len(self._context_files)}_{p.name}"
        dst = f"/tmp/{staged}"
        extra_files = [(p, staged)]
        return self._clone([f"COPY {staged} {dst}", f"RUN pip install --no-cache-dir -r {dst}"], extra_files)

    def run_commands(self, *commands: str) -> "Image":
        lines = [f"RUN {cmd}" for cmd in commands if str(cmd).strip()]
        return self._clone(lines)

    def env(self, **vars_: str) -> "Image":
        if not vars_:
            return self._clone()
        pairs = " ".join(f"{k}={json.dumps(str(v))}" for k, v in vars_.items())
        return self._clone([f"ENV {pairs}"])

    def label(self, **labels: str) -> "Image":
        if not labels:
            return self._clone()
        pairs = " ".join(f"{k}={json.dumps(str(v))}" for k, v in labels.items())
        return self._clone([f"LABEL {pairs}"])

    def workdir(self, path: str) -> "Image":
        return self._clone([f"WORKDIR {path}"])

    def add_local_file(self, local_path: Union[str, Path], container_path: str) -> "Image":
        src = Path(local_path)
        staged = f".omni_ctx_{len(self._context_files)}_{src.name}"
        return self._clone([f"COPY {staged} {container_path}"], [(src, staged)])

    def entrypoint(self, *command: str) -> "Image":
        return self._clone([f"ENTRYPOINT {json.dumps(list(command))}"])

    def cmd(self, *command: str) -> "Image":
        return self._clone([f"CMD {json.dumps(list(command))}"])

    def to_dockerfile(self) -> str:
        return "\n".join(self._lines) + "\n"

    def build(self, runtime_cmd: Optional[List[str]], tag: str, timeout: float = 600) -> str:
        rt = runtime_cmd or _default_runtime()
        if rt is None:
            raise SandboxError("No container runtime available to build Image")
        with tempfile.TemporaryDirectory(prefix="omni-img-build-") as tmp:
            ctx = Path(tmp)
            for src, staged_name in self._context_files:
                if not src.exists():
                    raise FileNotFoundError(f"Context file not found: {src}")
                dst = ctx / staged_name
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            (ctx / "Dockerfile").write_text(self.to_dockerfile(), encoding="utf-8")
            proc = subprocess.run(
                rt + ["build", "-t", tag, str(ctx)],
                capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace",
            )
            if proc.returncode != 0:
                raise SandboxError(f"Image build failed ({tag}): {(proc.stderr or proc.stdout).strip()[:500]}")
        return tag


# --------------------------------------------------------------------------- SnapshotRegistry
class SnapshotRegistry:
    """Manages named sandbox snapshots persisted in ``<agent-dir>/sandbox_snapshots.json``."""

    def __init__(self, agent_dir: Union[str, Path]):
        self.agent_dir = Path(agent_dir)
        self.store = _JsonStore(self.agent_dir / "sandbox_snapshots.json")

    @staticmethod
    def _to_record(raw: Dict[str, Any]) -> SnapshotRecord:
        return SnapshotRecord(**{k: raw.get(k) for k in SnapshotRecord.__dataclass_fields__ if k in raw})

    def create(
        self,
        name: str,
        image: Union[str, Image],
        cpu: Optional[Union[int, float, str]] = None,
        memory: Optional[Union[int, float, str]] = None,
        disk: Optional[Union[int, float, str]] = None,
        gpu: Optional[Union[int, float, str]] = None,
        activate: bool = True,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SnapshotRecord:
        if not name or not name.strip():
            raise SandboxError("Snapshot name is required")
        name = name.strip()
        dockerfile: Optional[str] = None
        if isinstance(image, Image):
            dockerfile = image.to_dockerfile()
            image_ref = f"omni-snapshot-{re.sub(r'[^a-zA-Z0-9_.-]+', '-', name).lower()}:latest"
        else:
            image_ref = str(image)
        now = time.time()
        rec = SnapshotRecord(
            id=f"snap_{secrets.token_hex(4)}",
            name=name,
            image=image_ref,
            dockerfile=dockerfile,
            cpu=cpu,
            memory=memory,
            disk=disk,
            gpu=gpu,
            state="active" if activate else "inactive",
            created_at=now,
            last_used_at=now,
            metadata=dict(metadata or {}),
        )

        def _put(data: Dict[str, Any]) -> None:
            snaps = data.setdefault("snapshots", {})
            snaps[name] = rec.to_dict()

        self.store.update(_put, {"snapshots": {}})
        return rec

    def list(self, include_inactive: bool = True) -> List[SnapshotRecord]:
        data = self.store.read({"snapshots": {}})
        out = [self._to_record(v) for v in (data.get("snapshots") or {}).values()]
        if not include_inactive:
            out = [s for s in out if s.state == "active"]
        return sorted(out, key=lambda s: s.created_at)

    def get(self, name_or_id: str) -> Optional[SnapshotRecord]:
        data = self.store.read({"snapshots": {}})
        snaps = data.get("snapshots") or {}
        if name_or_id in snaps:
            return self._to_record(snaps[name_or_id])
        for raw in snaps.values():
            if raw.get("id") == name_or_id:
                return self._to_record(raw)
        return None

    def activate(self, name_or_id: str) -> SnapshotRecord:
        return self._set_state(name_or_id, "active")

    def deactivate(self, name_or_id: str) -> SnapshotRecord:
        return self._set_state(name_or_id, "inactive")

    def _set_state(self, name_or_id: str, state: str) -> SnapshotRecord:
        def _upd(data: Dict[str, Any]) -> SnapshotRecord:
            snaps = data.setdefault("snapshots", {})
            key = next((k for k, v in snaps.items() if k == name_or_id or v.get("id") == name_or_id), None)
            if key is None:
                raise SandboxError(f"Snapshot '{name_or_id}' not found")
            snaps[key]["state"] = state
            return self._to_record(snaps[key])

        return self.store.update(_upd, {"snapshots": {}})

    def delete(self, name_or_id: str) -> bool:
        def _del(data: Dict[str, Any]) -> bool:
            snaps = data.setdefault("snapshots", {})
            key = next((k for k, v in snaps.items() if k == name_or_id or v.get("id") == name_or_id), None)
            if key is None:
                return False
            del snaps[key]
            return True

        return self.store.update(_del, {"snapshots": {}})

    def touch(self, name_or_id: str) -> Optional[SnapshotRecord]:
        def _touch(data: Dict[str, Any]) -> Optional[SnapshotRecord]:
            snaps = data.setdefault("snapshots", {})
            key = next((k for k, v in snaps.items() if k == name_or_id or v.get("id") == name_or_id), None)
            if key is None:
                return None
            snaps[key]["last_used_at"] = time.time()
            return self._to_record(snaps[key])

        return self.store.update(_touch, {"snapshots": {}})


# --------------------------------------------------------------------------- VolumeService
class VolumeService:
    """Manages persistent shared volumes in ``<agent-dir>/sandbox_volumes.json``."""

    def __init__(self, agent_dir: Union[str, Path]):
        self.agent_dir = Path(agent_dir)
        self.volumes_dir = self.agent_dir / "volumes"
        self.store = _JsonStore(self.agent_dir / "sandbox_volumes.json")

    @staticmethod
    def _to_record(raw: Dict[str, Any]) -> VolumeRecord:
        return VolumeRecord(**{k: raw.get(k) for k in VolumeRecord.__dataclass_fields__ if k in raw})

    def create(
        self,
        name: str,
        host_path: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> VolumeRecord:
        if not name or not name.strip():
            raise SandboxError("Volume name is required")
        name = name.strip()
        vid = f"vol_{secrets.token_hex(4)}"
        resolved_path = os.path.abspath(host_path) if host_path else str((self.volumes_dir / vid).resolve())
        os.makedirs(resolved_path, exist_ok=True)
        rec = VolumeRecord(id=vid, name=name, host_path=resolved_path, created_at=time.time(), metadata=dict(metadata or {}))

        def _put(data: Dict[str, Any]) -> VolumeRecord:
            vols = data.setdefault("volumes", {})
            if name in vols:
                raise SandboxError(f"Volume '{name}' already exists")
            vols[name] = rec.to_dict()
            return rec

        return self.store.update(_put, {"volumes": {}})

    def get(self, name_or_id: str) -> Optional[VolumeRecord]:
        data = self.store.read({"volumes": {}})
        vols = data.get("volumes") or {}
        if name_or_id in vols:
            return self._to_record(vols[name_or_id])
        for raw in vols.values():
            if raw.get("id") == name_or_id:
                return self._to_record(raw)
        return None

    def get_or_create(self, name: str, host_path: Optional[str] = None) -> VolumeRecord:
        existing = self.get(name)
        return existing if existing is not None else self.create(name, host_path=host_path)

    def list(self) -> List[VolumeRecord]:
        data = self.store.read({"volumes": {}})
        return sorted((self._to_record(v) for v in (data.get("volumes") or {}).values()), key=lambda v: v.created_at)

    def delete(self, name_or_id: str, remove_data: bool = False) -> bool:
        def _del(data: Dict[str, Any]) -> Optional[str]:
            vols = data.setdefault("volumes", {})
            key = next((k for k, v in vols.items() if k == name_or_id or v.get("id") == name_or_id), None)
            if key is None:
                return None
            hp = vols[key].get("host_path")
            del vols[key]
            return hp

        host_path = self.store.update(_del, {"volumes": {}})
        if host_path is None:
            return False
        if remove_data and host_path and str(Path(host_path)).startswith(str(self.volumes_dir.resolve())):
            shutil.rmtree(host_path, ignore_errors=True)
        return True

    def resolve_mounts(self, mounts: Sequence[Union[VolumeMount, Dict[str, Any], str]]) -> List[str]:
        binds: List[str] = []
        for item in mounts or ():
            if isinstance(item, str):
                binds.append(item)
                continue
            vm = item if isinstance(item, VolumeMount) else VolumeMount(
                volume_id=str(item.get("volume_id") or item.get("volume") or item.get("name") or ""),
                mount_path=str(item.get("mount_path") or item.get("mountPath") or "/mnt/vol"),
                subpath=item.get("subpath"),
                read_only=bool(item.get("read_only", item.get("readOnly", False))),
            )
            rec = self.get(vm.volume_id)
            if rec is None:
                raise SandboxError(f"Volume '{vm.volume_id}' not found")
            binds.append(vm.to_docker_bind(rec.host_path))
        return binds


# --------------------------------------------------------------------------- NetworkPolicy & EgressProxyServer
class NetworkPolicy:
    """Egress allowlist policy with secret placeholder injection & log redaction."""

    def __init__(
        self,
        block_all: bool = True,
        cidr_allow_list: Sequence[str] = (),
        domain_allow_list: Sequence[str] = (),
        credential_placeholders: Optional[Dict[str, str]] = None,
    ):
        self.block_all = bool(block_all)
        self.cidr_allow_list = [str(c).strip() for c in cidr_allow_list if str(c).strip()]
        self.domain_allow_list = [str(d).strip().lower() for d in domain_allow_list if str(d).strip()]
        self.credential_placeholders: Dict[str, str] = {
            str(k): str(v) for k, v in (credential_placeholders or {}).items()
        }
        self._networks = []
        for cidr in self.cidr_allow_list:
            try:
                self._networks.append(ipaddress.ip_network(cidr, strict=False))
            except ValueError as e:
                raise SandboxError(f"Invalid CIDR in allow list: {cidr}") from e

    @classmethod
    def from_config(cls, cfg: Any) -> "NetworkPolicy":
        if isinstance(cfg, cls):
            return cfg
        if isinstance(cfg, bool):
            return cls(block_all=not cfg)
        if not isinstance(cfg, dict):
            return cls(block_all=True)
        return cls(
            block_all=bool(cfg.get("block_all", cfg.get("blockAll", True))),
            cidr_allow_list=cfg.get("cidr_allow_list") or cfg.get("cidrAllowList") or (),
            domain_allow_list=cfg.get("domain_allow_list") or cfg.get("domainAllowList") or cfg.get("allow_list") or (),
            credential_placeholders=cfg.get("credential_placeholders") or cfg.get("secrets") or {},
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "block_all": self.block_all,
            "cidr_allow_list": list(self.cidr_allow_list),
            "domain_allow_list": list(self.domain_allow_list),
            # Never persist raw secret values in metadata
            "placeholder_keys": sorted(self.credential_placeholders.keys()),
        }

    def has_allowlist(self) -> bool:
        return bool(self.domain_allow_list or self._networks)

    def _extract_host(self, url_or_host: str) -> str:
        raw = str(url_or_host or "").strip()
        if not raw:
            return ""
        if "://" in raw:
            parsed = urllib.parse.urlparse(raw)
            host = parsed.hostname or ""
        else:
            parsed = urllib.parse.urlparse("http://" + raw)
            host = parsed.hostname or raw.split(":")[0]
        return host.lower().strip(".")

    def is_allowed(self, url_or_host: str) -> Tuple[bool, str]:
        host = self._extract_host(url_or_host)
        if not host:
            return False, "Empty target host"
        if not self.block_all and not self.has_allowlist():
            return True, "Allowed (network unrestricted)"
        # Check IP CIDR allowlist
        try:
            ip = ipaddress.ip_address(host)
            for net in self._networks:
                if ip in net:
                    return True, f"Allowed by CIDR {net}"
        except ValueError:
            pass
        # Check domain allowlist
        for dom in self.domain_allow_list:
            pattern = dom[2:] if dom.startswith("*.") else dom
            if host == pattern or host.endswith("." + pattern):
                return True, f"Allowed by domain {dom}"
        return False, f"Blocked by NetworkPolicy: '{host}' is not in allowlist"

    def _placeholder_pairs(self) -> List[Tuple[str, str]]:
        pairs: List[Tuple[str, str]] = []
        for k, val in self.credential_placeholders.items():
            if k.startswith("<<OMNI_SECRET:") and k.endswith(">>"):
                pairs.append((k, val))
            else:
                pairs.append((f"<<OMNI_SECRET:{k}>>", val))
                if k.startswith("__") or k.endswith("__"):
                    pairs.append((k, val))
        return pairs

    def container_env(self) -> Dict[str, str]:
        """Environment variables exposed inside the sandbox (placeholders, never real secrets)."""
        env: Dict[str, str] = {}
        for k in self.credential_placeholders:
            if k.startswith("<<OMNI_SECRET:") and k.endswith(">>"):
                name = k[len("<<OMNI_SECRET:"):-2]
                env[name] = k
            elif not (k.startswith("__") and k.endswith("__")):
                env[k] = f"<<OMNI_SECRET:{k}>>"
        return env

    def rewrite_text(self, text: str) -> str:
        out = text
        for placeholder, real in self._placeholder_pairs():
            if placeholder in out:
                out = out.replace(placeholder, real)
        return out

    def rewrite_headers(self, headers: Dict[str, str]) -> Dict[str, str]:
        return {k: self.rewrite_text(v) for k, v in headers.items()}

    def sanitize_log(self, text: str) -> str:
        if not text:
            return ""
        out = text
        for secret in self.credential_placeholders.values():
            if secret:
                out = out.replace(secret, "[REDACTED]")
        out = re.sub(r"Bearer\s+ya29\.[A-Za-z0-9_\-]+", "Bearer ya29.[REDACTED]", out)
        out = re.sub(r"sk-[a-zA-Z0-9_\-]{12,}", "sk-[REDACTED]", out)
        out = re.sub(r"gh[opusr]_[a-zA-Z0-9]{12,}", "gh_[REDACTED]", out)
        return out


class EgressProxyServer:
    """Local HTTP/CONNECT filtering proxy enforcing a ``NetworkPolicy``."""

    _HOP_HEADERS = {"connection", "proxy-connection", "keep-alive", "proxy-authenticate",
                    "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade"}

    def __init__(self, policy: NetworkPolicy, host: str = "127.0.0.1", port: int = 0):
        self.policy = policy
        self.host = host
        self._requested_port = port
        self._server: Optional[http.server.ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._logs_lock = threading.Lock()
        self.logs: List[Dict[str, Any]] = []

    @property
    def port(self) -> int:
        if self._server is None:
            raise SandboxError("EgressProxyServer is not started")
        return int(self._server.server_address[1])

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _record(self, method: str, target: str, allowed: bool, status: int, reason: str) -> None:
        with self._logs_lock:
            self.logs.append({
                "timestamp": time.time(),
                "method": method,
                "target": self.policy.sanitize_log(target),
                "allowed": allowed,
                "status": status,
                "reason": self.policy.sanitize_log(reason),
            })

    def start(self) -> "EgressProxyServer":
        if self._server is not None:
            return self
        proxy = self

        class _ProxyHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _handle_http(self) -> None:
                target = self.path
                if target.startswith("/"):
                    host_hdr = self.headers.get("Host", "")
                    target = f"http://{host_hdr}{target}"
                allowed, reason = proxy.policy.is_allowed(target)
                if not allowed:
                    proxy._record(self.command, target, False, 403, reason)
                    body = reason.encode("utf-8")
                    self.send_response(403)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                parsed = urllib.parse.urlparse(target)
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(length) if length > 0 else b""
                if raw_body:
                    try:
                        decoded = raw_body.decode("utf-8")
                        replaced = proxy.policy.rewrite_text(decoded)
                        if replaced != decoded:
                            raw_body = replaced.encode("utf-8")
                    except UnicodeDecodeError:
                        pass

                in_headers = {
                    k: v for k, v in self.headers.items()
                    if k.lower() not in proxy._HOP_HEADERS and k.lower() != "content-length"
                }
                fwd_headers = proxy.policy.rewrite_headers(in_headers)
                if raw_body:
                    fwd_headers["Content-Length"] = str(len(raw_body))

                path_q = parsed.path or "/"
                if parsed.query:
                    path_q += f"?{parsed.query}"
                # Use http.client directly so host proxy env vars never create a forwarding loop.
                conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
                port_num = parsed.port or (443 if parsed.scheme == "https" else 80)
                conn = conn_cls(parsed.hostname or "", port_num, timeout=30)
                try:
                    conn.request(self.command, path_q, body=raw_body or None, headers=fwd_headers)
                    resp = conn.getresponse()
                    resp_body = resp.read()
                    proxy._record(self.command, target, True, resp.status, reason)
                    self.send_response(resp.status, resp.reason)
                    for k, v in resp.getheaders():
                        if k.lower() not in proxy._HOP_HEADERS and k.lower() != "content-length":
                            self.send_header(k, v)
                    self.send_header("Content-Length", str(len(resp_body)))
                    self.end_headers()
                    if resp_body:
                        self.wfile.write(resp_body)
                except Exception as exc:
                    msg = proxy.policy.sanitize_log(f"Upstream request failed: {exc}")
                    proxy._record(self.command, target, True, 502, msg)
                    err_b = msg.encode("utf-8")
                    self.send_response(502)
                    self.send_header("Content-Length", str(len(err_b)))
                    self.end_headers()
                    self.wfile.write(err_b)
                finally:
                    conn.close()

            def do_CONNECT(self) -> None:  # noqa: N802
                self.close_connection = True
                host_port = self.path
                host, _, port_str = host_port.partition(":")
                port_num = int(port_str or 443)
                allowed, reason = proxy.policy.is_allowed(f"https://{host}:{port_num}")
                if not allowed:
                    proxy._record("CONNECT", host_port, False, 403, reason)
                    body = reason.encode("utf-8")
                    self.send_response(403)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    return
                try:
                    upstream = socket.create_connection((host, port_num), timeout=15)
                except OSError as exc:
                    msg = f"Upstream connect failed: {exc}"
                    proxy._record("CONNECT", host_port, True, 502, msg)
                    self.send_error(502, msg)
                    return
                proxy._record("CONNECT", host_port, True, 200, reason)
                self.send_response(200, "Connection Established")
                self.end_headers()
                self.wfile.flush()
                sel = selectors.DefaultSelector()
                sel.register(self.connection, selectors.EVENT_READ, upstream)
                sel.register(upstream, selectors.EVENT_READ, self.connection)
                try:
                    while True:
                        events = sel.select(timeout=30)
                        if not events:
                            break
                        closed = False
                        for key, _ in events:
                            src = key.fileobj
                            dst = key.data
                            data = src.recv(65536)
                            if not data:
                                closed = True
                                break
                            dst.sendall(data)
                        if closed:
                            break
                except OSError:
                    pass
                finally:
                    sel.close()
                    upstream.close()

            def do_GET(self) -> None:  # noqa: N802
                self._handle_http()

            def do_POST(self) -> None:  # noqa: N802
                self._handle_http()

            def do_PUT(self) -> None:  # noqa: N802
                self._handle_http()

            def do_DELETE(self) -> None:  # noqa: N802
                self._handle_http()

            def do_PATCH(self) -> None:  # noqa: N802
                self._handle_http()

            def do_HEAD(self) -> None:  # noqa: N802
                self._handle_http()

            def do_OPTIONS(self) -> None:  # noqa: N802
                self._handle_http()

        class _Server(http.server.ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server((self.host, self._requested_port), _ProxyHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="omni-egress-proxy")
        self._thread.start()
        return self

    def stop(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def __enter__(self) -> "EgressProxyServer":
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.stop()


# --------------------------------------------------------------------------- Container-Native Service Interfaces
class SandboxFS(ABC):
    @abstractmethod
    def read_file(self, path: str, encoding: str = "utf-8") -> str: ...

    @abstractmethod
    def write_file(self, path: str, content: Union[str, bytes]) -> None: ...

    @abstractmethod
    def upload_file(self, src: Union[str, Path, bytes], remote_path: str) -> None: ...

    @abstractmethod
    def download_file(self, remote_path: str, local_path: Optional[Union[str, Path]] = None) -> bytes: ...

    @abstractmethod
    def list_files(self, path: str = ".") -> List[Dict[str, Any]]: ...

    @abstractmethod
    def delete_file(self, path: str, recursive: bool = False) -> None: ...

    @abstractmethod
    def move_files(self, source: str, destination: str) -> None: ...

    @abstractmethod
    def find_files(self, path: str = ".", pattern: str = "*") -> List[str]: ...

    @abstractmethod
    def search_files(
        self,
        path: str = ".",
        pattern: str = "",
        glob: Optional[str] = None,
        ignore_case: bool = False,
        literal: bool = False,
    ) -> List[Dict[str, Any]]: ...

    @abstractmethod
    def replace_in_files(self, files: Sequence[str], pattern: str, new_value: str) -> List[Dict[str, Any]]: ...

    @abstractmethod
    def set_permissions(
        self,
        path: str,
        mode: Optional[str] = None,
        owner: Optional[str] = None,
        group: Optional[str] = None,
    ) -> None: ...


class SandboxGit(ABC):
    @abstractmethod
    def clone(
        self,
        url: str,
        path: Optional[str] = None,
        branch: Optional[str] = None,
        commit_id: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    @abstractmethod
    def status(self, path: str = ".") -> Dict[str, Any]: ...

    @abstractmethod
    def add(self, path: str = ".", files: Sequence[str] = (".",)) -> None: ...

    @abstractmethod
    def commit(
        self,
        path: str = ".",
        message: str = "",
        author: str = "omni",
        email: str = "omni@localhost",
        allow_empty: bool = False,
    ) -> Dict[str, Any]: ...

    @abstractmethod
    def push(
        self,
        path: str = ".",
        username: Optional[str] = None,
        password: Optional[str] = None,
        remote: str = "origin",
        branch: Optional[str] = None,
    ) -> None: ...

    @abstractmethod
    def pull(
        self,
        path: str = ".",
        username: Optional[str] = None,
        password: Optional[str] = None,
        remote: str = "origin",
        branch: Optional[str] = None,
    ) -> None: ...

    @abstractmethod
    def branches(self, path: str = ".") -> List[str]: ...

    @abstractmethod
    def create_branch(self, path: str = ".", name: str = "", checkout: bool = True) -> None: ...

    @abstractmethod
    def checkout_branch(self, path: str = ".", name: str = "") -> None: ...

    @abstractmethod
    def diff(self, path: str = ".", base: Optional[str] = None) -> str: ...


class SandboxProcess(ABC):
    @abstractmethod
    def exec(
        self,
        command: str,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = 120,
    ) -> ExecResult: ...

    @abstractmethod
    def create_session(self, session_id: str) -> Dict[str, Any]: ...

    @abstractmethod
    def exec_async(
        self,
        session_id: str,
        command: str,
        run_async: bool = False,
        cwd: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    @abstractmethod
    def logs(self, session_id: str, cmd_id: Optional[str] = None) -> str: ...

    @abstractmethod
    def send_input(self, session_id: str, cmd_id: str, data: str) -> None: ...

    @abstractmethod
    def list_sessions(self) -> List[Dict[str, Any]]: ...

    @abstractmethod
    def get_session(self, session_id: str) -> Dict[str, Any]: ...

    @abstractmethod
    def delete_session(self, session_id: str) -> bool: ...

    @abstractmethod
    def exec_pty(
        self,
        command: str,
        cols: int = 80,
        rows: int = 24,
        timeout: Optional[float] = 30,
    ) -> ExecResult: ...


class CodeInterpreter(ABC):
    @abstractmethod
    def create_context(self, cwd: Optional[str] = None, language: str = "python") -> Dict[str, Any]: ...

    @abstractmethod
    def list_contexts(self) -> List[Dict[str, Any]]: ...

    @abstractmethod
    def delete_context(self, context_id: str) -> bool: ...

    @abstractmethod
    def run_code(
        self,
        code: str,
        language: str = "python",
        context_id: Optional[str] = None,
        timeout: float = 30,
        env: Optional[Dict[str, str]] = None,
    ) -> ExecResult: ...


# --------------------------------------------------------------------------- Shared FS/Git/CI Implementations
_CI_RUNNER_SCRIPT = r'''
import ast, base64, contextlib, io, json, os, pickle, sys, traceback

state_path = sys.argv[1]
payload = json.loads(sys.stdin.read())
code = payload["code"]
extra_env = payload.get("env") or {}
for k, v in extra_env.items():
    os.environ[str(k)] = str(v)

state = {"defs": [], "vars": {}}
if os.path.exists(state_path):
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        state = {"defs": [], "vars": {}}

ns = {"__name__": "__main__"}
for src in state.get("defs") or []:
    try:
        exec(compile(src, "<omni-ci-state>", "exec"), ns)
    except Exception:
        pass
raw_vars = state.get("pickled")
if raw_vars:
    try:
        loaded = pickle.loads(base64.b64decode(raw_vars.encode("ascii")))
        if isinstance(loaded, dict):
            ns.update(loaded)
    except Exception:
        pass

out_buf, err_buf = io.StringIO(), io.StringIO()
result_val = None
error_text = None
ok = True
new_defs = list(state.get("defs") or [])

try:
    tree = ast.parse(code, mode="exec")
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            seg = ast.get_source_segment(code, node)
            if seg and seg not in new_defs:
                new_defs.append(seg)
    last_expr = None
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last_expr = ast.Expression(tree.body.pop().value)
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        if tree.body:
            exec(compile(tree, "<omni-ci>", "exec"), ns)
        if last_expr is not None:
            result_val = eval(compile(last_expr, "<omni-ci>", "eval"), ns)
except Exception:
    ok = False
    error_text = traceback.format_exc()

picklable = {}
for k, v in ns.items():
    if k.startswith("__"):
        continue
    try:
        pickle.dumps(v)
        picklable[k] = v
    except Exception:
        pass

try:
    encoded = base64.b64encode(pickle.dumps(picklable)).decode("ascii")
except Exception:
    encoded = ""

os.makedirs(os.path.dirname(state_path) or ".", exist_ok=True)
with open(state_path, "w", encoding="utf-8") as f:
    json.dump({"defs": new_defs, "pickled": encoded}, f)

stdout = out_buf.getvalue()
stderr = err_buf.getvalue()
if error_text:
    stderr = (stderr + "\n" + error_text).strip() if stderr else error_text
res_str = repr(result_val) if result_val is not None else ""
if res_str and not stdout:
    combined = res_str
elif res_str:
    combined = stdout.rstrip("\n") + "\n" + res_str
else:
    combined = stdout
if stderr:
    combined = (combined + ("\n" if combined else "") + stderr)
print("__OMNI_CI_RESULT__:" + json.dumps({
    "ok": ok,
    "stdout": stdout,
    "stderr": stderr,
    "result": res_str,
    "output": combined,
}))
'''


def _parse_ci_output(proc_out: str, proc_err: str, exit_code: Optional[int], timed_out: bool = False) -> ExecResult:
    marker = "__OMNI_CI_RESULT__:"
    for line in reversed((proc_out or "").splitlines()):
        if line.startswith(marker):
            data = json.loads(line[len(marker):])
            return ExecResult(
                exit_code=0 if data.get("ok", True) else 1,
                stdout=data.get("stdout", ""),
                stderr=data.get("stderr", ""),
                output=data.get("output", ""),
                timed_out=timed_out,
                artifacts={"result": data.get("result", "")} if data.get("result") else None,
            )
    combined = (proc_out or "") + (proc_err or "")
    return ExecResult(exit_code=exit_code, stdout=proc_out or "", stderr=proc_err or "", output=combined, timed_out=timed_out)


class _ContainerSandboxFS(SandboxFS):
    def __init__(self, backend: "LocalContainerBackend", sandbox_id: str):
        self.backend = backend
        self.sandbox_id = sandbox_id

    def _workdir(self) -> str:
        info = self.backend._require(self.sandbox_id)
        return info.workdir or "/workspace"

    def _resolve(self, path: str) -> str:
        return _posix_resolve(path, self._workdir())

    def _run_py(self, script: str, args: Sequence[str] = (), stdin_bytes: Optional[bytes] = None) -> bytes:
        argv = ["python3", "-c", script, *args]
        res = self.backend._exec_argv(self.sandbox_id, argv, stdin_bytes=stdin_bytes)
        if res.exit_code != 0:
            msg = (res.stderr or res.stdout or "sandbox fs error").strip()
            raise SandboxError(msg)
        return res.stdout.encode("utf-8") if isinstance(res.stdout, str) else res.stdout

    def download_file(self, remote_path: str, local_path: Optional[Union[str, Path]] = None) -> bytes:
        target = self._resolve(remote_path)
        script = (
            'import os, sys, base64\n'
            'p = sys.argv[1]\n'
            'if not os.path.exists(p): sys.stderr.write(f"ENOENT: {p}\\n"); sys.exit(2)\n'
            'if os.path.isdir(p): sys.stderr.write(f"EISDIR: {p}\\n"); sys.exit(21)\n'
            'with open(p, "rb") as f: sys.stdout.write(base64.b64encode(f.read()).decode("ascii"))\n'
        )
        res = self.backend._exec_argv(self.sandbox_id, ["python3", "-c", script, target])
        if res.exit_code != 0:
            # POSIX fallback when python3 is not installed inside image
            if "not found" in (res.stderr or "").lower():
                raw = self.backend._exec_argv_bytes(
                    self.sandbox_id,
                    ["sh", "-lc", 'if [ -d "$1" ]; then echo "EISDIR: $1" >&2; exit 21; elif [ ! -e "$1" ]; then echo "ENOENT: $1" >&2; exit 2; fi; cat "$1"', "_", target],
                )
                if raw[0] != 0:
                    raise SandboxError(raw[2].decode("utf-8", "replace").strip())
                data = raw[1]
            else:
                raise SandboxError((res.stderr or res.stdout).strip())
        else:
            data = base64.b64decode(res.stdout.strip().encode("ascii")) if res.stdout.strip() else b""
        if local_path is not None:
            lp = Path(local_path)
            lp.parent.mkdir(parents=True, exist_ok=True)
            lp.write_bytes(data)
        return data

    def read_file(self, path: str, encoding: str = "utf-8") -> str:
        return self.download_file(path).decode(encoding, "replace")

    def upload_file(self, src: Union[str, Path, bytes], remote_path: str) -> None:
        data = src if isinstance(src, (bytes, bytearray)) else Path(src).read_bytes()
        target = self._resolve(remote_path)
        rc, _out, err = self.backend._exec_argv_bytes(
            self.sandbox_id,
            ["sh", "-lc", 'mkdir -p "$(dirname "$1")" && cat > "$1"', "_", target],
            stdin_bytes=bytes(data),
        )
        if rc != 0:
            raise SandboxError((err.decode("utf-8", "replace") or "upload failed").strip())

    def write_file(self, path: str, content: Union[str, bytes]) -> None:
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        self.upload_file(data, path)

    def list_files(self, path: str = ".") -> List[Dict[str, Any]]:
        target = self._resolve(path)
        script = (
            'import json, os, sys\n'
            'p = sys.argv[1]\n'
            'if not os.path.exists(p): sys.stderr.write(f"Path not found: {p}\\n"); sys.exit(2)\n'
            'if not os.path.isdir(p): sys.stderr.write(f"Not a directory: {p}\\n"); sys.exit(20)\n'
            'out = []\n'
            'for n in sorted(os.listdir(p), key=lambda s: s.lower()):\n'
            '    fp = os.path.join(p, n)\n'
            '    st = os.lstat(fp)\n'
            '    out.append({"name": n, "path": fp, "is_dir": os.path.isdir(fp), "size": st.st_size, "mode": oct(st.st_mode & 0o777)})\n'
            'print(json.dumps(out))\n'
        )
        return json.loads(self._run_py(script, [target]).decode("utf-8"))

    def delete_file(self, path: str, recursive: bool = False) -> None:
        target = self._resolve(path)
        cmd = ["rm", "-rf" if recursive else "-f", target]
        res = self.backend._exec_argv(self.sandbox_id, cmd)
        if res.exit_code != 0:
            raise SandboxError((res.stderr or res.stdout).strip())

    def move_files(self, source: str, destination: str) -> None:
        src = self._resolve(source)
        dst = self._resolve(destination)
        res = self.backend._exec_argv(
            self.sandbox_id,
            ["sh", "-lc", 'mkdir -p "$(dirname "$2")" && mv "$1" "$2"', "_", src, dst],
        )
        if res.exit_code != 0:
            raise SandboxError((res.stderr or res.stdout).strip())

    def find_files(self, path: str = ".", pattern: str = "*") -> List[str]:
        target = self._resolve(path)
        script = (
            'import fnmatch, json, os, sys\n'
            'root, pat = sys.argv[1], sys.argv[2]\n'
            'if not os.path.exists(root): sys.stderr.write(f"Path not found: {root}\\n"); sys.exit(2)\n'
            'pat = pat.lstrip("./")\n'
            'full = "/" in pat\n'
            'out = []\n'
            'for dp, dns, fns in os.walk(root):\n'
            '    dns[:] = sorted(d for d in dns if d not in {".git", "node_modules", "__pycache__", ".venv"})\n'
            '    rel_d = os.path.relpath(dp, root).replace("\\\\", "/")\n'
            '    for fn in sorted(fns):\n'
            '        rel = fn if rel_d == "." else f"{rel_d}/{fn}"\n'
            '        if fnmatch.fnmatch(rel if full else fn, pat):\n'
            '            out.append(rel)\n'
            'print(json.dumps(sorted(out)))\n'
        )
        return json.loads(self._run_py(script, [target, pattern]).decode("utf-8"))

    def search_files(
        self,
        path: str = ".",
        pattern: str = "",
        glob: Optional[str] = None,
        ignore_case: bool = False,
        literal: bool = False,
    ) -> List[Dict[str, Any]]:
        target = self._resolve(path)
        script = (
            'import fnmatch, json, os, re, sys\n'
            'root = sys.argv[1]\n'
            'cfg = json.loads(sys.stdin.read())\n'
            'if not os.path.exists(root): sys.stderr.write(f"Path not found: {root}\\n"); sys.exit(2)\n'
            'flags = re.IGNORECASE if cfg["ignore_case"] else 0\n'
            'pat = re.escape(cfg["pattern"]) if cfg["literal"] else cfg["pattern"]\n'
            'rx = re.compile(pat, flags)\n'
            'g = (cfg.get("glob") or "").lstrip("./")\n'
            'is_dir = os.path.isdir(root)\n'
            'files = [(os.path.dirname(root), os.path.basename(root))] if not is_dir else []\n'
            'if is_dir:\n'
            '    for dp, dns, fns in os.walk(root):\n'
            '        dns[:] = sorted(d for d in dns if d not in {".git", "node_modules", "__pycache__", ".venv"})\n'
            '        for fn in sorted(fns):\n'
            '            rel = os.path.relpath(os.path.join(dp, fn), root).replace("\\\\", "/")\n'
            '            if g and not (fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(fn, g)): continue\n'
            '            files.append((root, rel))\n'
            'hits = []\n'
            'for base, rel in files:\n'
            '    fp = os.path.join(base, rel)\n'
            '    try:\n'
            '        with open(fp, "r", encoding="utf-8") as f:\n'
            '            for idx, line in enumerate(f, 1):\n'
            '                if rx.search(line):\n'
            '                    hits.append({"file": rel, "line": idx, "content": line.rstrip("\\r\\n")})\n'
            '    except (OSError, UnicodeDecodeError): continue\n'
            'print(json.dumps(hits))\n'
        )
        req = json.dumps({
            "pattern": pattern, "glob": glob,
            "ignore_case": ignore_case, "literal": literal,
        }).encode("utf-8")
        return json.loads(self._run_py(script, [target], stdin_bytes=req).decode("utf-8"))

    def replace_in_files(self, files: Sequence[str], pattern: str, new_value: str) -> List[Dict[str, Any]]:
        resolved = [self._resolve(f) for f in files]
        script = (
            'import json, sys\n'
            'cfg = json.loads(sys.stdin.read())\n'
            'pat, new = cfg["pattern"], cfg["new_value"]\n'
            'out = []\n'
            'for fp in sys.argv[1:]:\n'
            '    try:\n'
            '        with open(fp, "r", encoding="utf-8") as f: txt = f.read()\n'
            '        count = txt.count(pat)\n'
            '        if count:\n'
            '            with open(fp, "w", encoding="utf-8", newline="") as f: f.write(txt.replace(pat, new))\n'
            '        out.append({"file": fp, "success": True, "replacements": count})\n'
            '    except Exception as e:\n'
            '        out.append({"file": fp, "success": False, "replacements": 0, "error": str(e)})\n'
            'print(json.dumps(out))\n'
        )
        req = json.dumps({"pattern": pattern, "new_value": new_value}).encode("utf-8")
        return json.loads(self._run_py(script, resolved, stdin_bytes=req).decode("utf-8"))

    def set_permissions(
        self,
        path: str,
        mode: Optional[str] = None,
        owner: Optional[str] = None,
        group: Optional[str] = None,
    ) -> None:
        target = self._resolve(path)
        if mode:
            res = self.backend._exec_argv(self.sandbox_id, ["chmod", str(mode), target])
            if res.exit_code != 0:
                raise SandboxError((res.stderr or res.stdout).strip())
        if owner or group:
            spec = f"{owner or ''}:{group}" if group else str(owner)
            res = self.backend._exec_argv(self.sandbox_id, ["chown", spec, target])
            if res.exit_code != 0:
                raise SandboxError((res.stderr or res.stdout).strip())


class _HostSandboxFS(SandboxFS):
    """Host-confined filesystem API used by ``WorktreeBackend``."""

    def __init__(self, root: str):
        self.root = os.path.abspath(root)

    def _resolve(self, path: str) -> str:
        return _host_confine(path, self.root)

    def download_file(self, remote_path: str, local_path: Optional[Union[str, Path]] = None) -> bytes:
        p = self._resolve(remote_path)
        if not os.path.exists(p):
            raise SandboxError(f"ENOENT: no such file '{remote_path}'")
        if os.path.isdir(p):
            raise SandboxError(f"EISDIR: '{remote_path}' is a directory")
        data = Path(p).read_bytes()
        if local_path is not None:
            lp = Path(local_path)
            lp.parent.mkdir(parents=True, exist_ok=True)
            lp.write_bytes(data)
        return data

    def read_file(self, path: str, encoding: str = "utf-8") -> str:
        return self.download_file(path).decode(encoding, "replace")

    def upload_file(self, src: Union[str, Path, bytes], remote_path: str) -> None:
        data = src if isinstance(src, (bytes, bytearray)) else Path(src).read_bytes()
        dst = Path(self._resolve(remote_path))
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(bytes(data))

    def write_file(self, path: str, content: Union[str, bytes]) -> None:
        self.upload_file(content.encode("utf-8") if isinstance(content, str) else bytes(content), path)

    def list_files(self, path: str = ".") -> List[Dict[str, Any]]:
        p = self._resolve(path)
        if not os.path.exists(p):
            raise SandboxError(f"Path not found: {path}")
        if not os.path.isdir(p):
            raise SandboxError(f"Not a directory: {path}")
        out = []
        for n in sorted(os.listdir(p), key=lambda s: s.lower()):
            fp = os.path.join(p, n)
            st = os.lstat(fp)
            out.append({
                "name": n,
                "path": os.path.relpath(fp, self.root).replace(os.sep, "/"),
                "is_dir": os.path.isdir(fp),
                "size": st.st_size,
                "mode": oct(st.st_mode & 0o777),
            })
        return out

    def delete_file(self, path: str, recursive: bool = False) -> None:
        p = self._resolve(path)
        if not os.path.exists(p):
            return
        if os.path.isdir(p):
            if not recursive:
                os.rmdir(p)
            else:
                shutil.rmtree(p)
        else:
            os.unlink(p)

    def move_files(self, source: str, destination: str) -> None:
        src = self._resolve(source)
        dst = self._resolve(destination)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)

    def find_files(self, path: str = ".", pattern: str = "*") -> List[str]:
        root = self._resolve(path)
        if not os.path.exists(root):
            raise SandboxError(f"Path not found: {path}")
        pat = pattern.replace("\\", "/").lstrip("./")
        full = "/" in pat
        out: List[str] = []
        for dp, dns, fns in os.walk(root):
            dns[:] = sorted(d for d in dns if d not in {".git", "node_modules", "__pycache__", ".venv"})
            rel_d = os.path.relpath(dp, root).replace(os.sep, "/")
            for fn in sorted(fns):
                rel = fn if rel_d == "." else f"{rel_d}/{fn}"
                if fnmatch.fnmatch(rel if full else fn, pat):
                    out.append(rel)
        return sorted(out)

    def search_files(
        self,
        path: str = ".",
        pattern: str = "",
        glob: Optional[str] = None,
        ignore_case: bool = False,
        literal: bool = False,
    ) -> List[Dict[str, Any]]:
        target = self._resolve(path)
        if not os.path.exists(target):
            raise SandboxError(f"Path not found: {path}")
        flags = re.IGNORECASE if ignore_case else 0
        rx = re.compile(re.escape(pattern) if literal else pattern, flags)
        g = (glob or "").replace("\\", "/").lstrip("./")
        is_dir = os.path.isdir(target)
        files = [(os.path.dirname(target), os.path.basename(target))] if not is_dir else [
            (target, rel) for rel in self.find_files(path, "*")
            if not g or fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(os.path.basename(rel), g)
        ]
        hits: List[Dict[str, Any]] = []
        for base, rel in files:
            try:
                with open(os.path.join(base, rel), "r", encoding="utf-8") as f:
                    for idx, line in enumerate(f, 1):
                        if rx.search(line):
                            hits.append({"file": rel, "line": idx, "content": line.rstrip("\r\n")})
            except (OSError, UnicodeDecodeError):
                continue
        return hits

    def replace_in_files(self, files: Sequence[str], pattern: str, new_value: str) -> List[Dict[str, Any]]:
        out = []
        for fp in files:
            abs_p = self._resolve(fp)
            try:
                txt = Path(abs_p).read_text(encoding="utf-8")
                count = txt.count(pattern)
                if count:
                    Path(abs_p).write_text(txt.replace(pattern, new_value), encoding="utf-8")
                out.append({"file": fp, "success": True, "replacements": count})
            except Exception as exc:
                out.append({"file": fp, "success": False, "replacements": 0, "error": str(exc)})
        return out

    def set_permissions(
        self,
        path: str,
        mode: Optional[str] = None,
        owner: Optional[str] = None,
        group: Optional[str] = None,
    ) -> None:
        p = self._resolve(path)
        if mode:
            os.chmod(p, int(str(mode), 8))


class _ExecSandboxGit(SandboxGit):
    """Git operations executed via a backend's ``exec`` in a target workdir."""

    def __init__(self, backend: "SandboxBackend", sandbox_id: str):
        self.backend = backend
        self.sandbox_id = sandbox_id

    @staticmethod
    def _auth_url(url: str, username: Optional[str], password: Optional[str]) -> str:
        if not (username or password) or "://" not in url:
            return url
        parsed = urllib.parse.urlparse(url)
        user = urllib.parse.quote(username or "", safe="")
        pw = urllib.parse.quote(password or "", safe="")
        auth = f"{user}:{pw}@" if pw else f"{user}@"
        return urllib.parse.urlunparse(parsed._replace(netloc=f"{auth}{parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")))

    def _run_git(self, path: str, args: Sequence[str], secret: Optional[str] = None) -> str:
        info = self.backend._require(self.sandbox_id)
        base = info.worktree_path or info.workdir or "/workspace"
        if self.backend.name == "worktree" and hasattr(self.backend, "_git_cmd"):
            target = _host_confine(path, base)
            proc = self.backend._git_cmd(["-C", target, *args], cwd=base, check=False)  # type: ignore[attr-defined]
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", "replace") or proc.stdout.decode("utf-8", "replace") or "git command failed"
                if secret:
                    err = err.replace(secret, "[REDACTED]")
                raise SandboxError(err.strip())
            return proc.stdout.decode("utf-8", "replace")
        target = _posix_resolve(path, base)
        cmd = " ".join(["git", "-C", shlex.quote(target), *(shlex.quote(a) for a in args)])
        res = self.backend.exec(self.sandbox_id, cmd, workdir=base)
        if res.exit_code != 0:
            err = res.output or res.stderr or "git command failed"
            if secret:
                err = err.replace(secret, "[REDACTED]")
            raise SandboxError(err.strip())
        return res.stdout or res.output

    def clone(
        self,
        url: str,
        path: Optional[str] = None,
        branch: Optional[str] = None,
        commit_id: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> Dict[str, Any]:
        info = self.backend._require(self.sandbox_id)
        base = info.worktree_path or info.workdir or "/workspace"
        target_dir = path or "."
        auth_url = self._auth_url(url, username, password)
        if self.backend.name == "worktree" and hasattr(self.backend, "_git_cmd"):
            resolved = _host_confine(target_dir, base)
            gargs = ["clone"] + (["-b", branch] if branch else []) + [auth_url, resolved]
            proc = self.backend._git_cmd(gargs, cwd=base, check=False)  # type: ignore[attr-defined]
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", "replace")
                if password:
                    err = err.replace(password, "[REDACTED]")
                raise SandboxError(err.strip())
        else:
            resolved = _posix_resolve(target_dir, base)
            args = ["git", "clone"]
            if branch:
                args += ["-b", branch]
            args += [auth_url, resolved]
            res = self.backend.exec(self.sandbox_id, " ".join(shlex.quote(a) for a in args), workdir=base)
            if res.exit_code != 0:
                err = (res.output or res.stderr).replace(password, "[REDACTED]") if password else (res.output or res.stderr)
                raise SandboxError(err.strip())
        if commit_id:
            self._run_git(resolved, ["checkout", commit_id])
        return {"path": resolved, "branch": branch}

    def status(self, path: str = ".") -> Dict[str, Any]:
        raw = self._run_git(path, ["status", "--porcelain=v1", "-b"])
        lines = raw.splitlines()
        branch = ""
        files: List[Dict[str, str]] = []
        for idx, ln in enumerate(lines):
            if idx == 0 and ln.startswith("## "):
                branch = ln[3:].split("...")[0].strip()
            elif len(ln) >= 4:
                files.append({"staging": ln[0], "worktree": ln[1], "name": ln[3:]})
        return {"current_branch": branch, "file_status": files, "raw": raw}

    def add(self, path: str = ".", files: Sequence[str] = (".",)) -> None:
        self._run_git(path, ["add", *list(files or (".",))])

    def commit(
        self,
        path: str = ".",
        message: str = "",
        author: str = "omni",
        email: str = "omni@localhost",
        allow_empty: bool = False,
    ) -> Dict[str, Any]:
        args = ["-c", f"user.name={author}", "-c", f"user.email={email}", "commit", "-m", message or "omni commit"]
        if allow_empty:
            args.append("--allow-empty")
        self._run_git(path, args)
        sha = self._run_git(path, ["rev-parse", "HEAD"]).strip()
        return {"sha": sha, "message": message}

    def push(
        self,
        path: str = ".",
        username: Optional[str] = None,
        password: Optional[str] = None,
        remote: str = "origin",
        branch: Optional[str] = None,
    ) -> None:
        target_remote = remote
        if username or password:
            url = self._run_git(path, ["remote", "get-url", remote]).strip()
            target_remote = self._auth_url(url, username, password)
        args = ["push", target_remote] + ([branch] if branch else [])
        self._run_git(path, args, secret=password)

    def pull(
        self,
        path: str = ".",
        username: Optional[str] = None,
        password: Optional[str] = None,
        remote: str = "origin",
        branch: Optional[str] = None,
    ) -> None:
        target_remote = remote
        if username or password:
            url = self._run_git(path, ["remote", "get-url", remote]).strip()
            target_remote = self._auth_url(url, username, password)
        args = ["pull", target_remote] + ([branch] if branch else [])
        self._run_git(path, args, secret=password)

    def branches(self, path: str = ".") -> List[str]:
        out = self._run_git(path, ["branch", "--format=%(refname:short)"])
        return [ln.strip() for ln in out.splitlines() if ln.strip()]

    def create_branch(self, path: str = ".", name: str = "", checkout: bool = True) -> None:
        if not name:
            raise SandboxError("Branch name is required")
        args = ["checkout", "-b", name] if checkout else ["branch", name]
        self._run_git(path, args)

    def checkout_branch(self, path: str = ".", name: str = "") -> None:
        if not name:
            raise SandboxError("Branch name is required")
        self._run_git(path, ["checkout", name])

    def diff(self, path: str = ".", base: Optional[str] = None) -> str:
        args = ["diff", base] if base else ["diff", "HEAD"]
        return self._run_git(path, args)


class _ExecSandboxProcess(SandboxProcess):
    """Process, named background session, and PTY executor backed by ``SandboxBackend``."""

    def __init__(self, backend: "SandboxBackend", sandbox_id: str):
        self.backend = backend
        self.sandbox_id = sandbox_id
        self._lock = threading.RLock()
        self._sessions: Dict[str, Dict[str, Any]] = {}

    def exec(
        self,
        command: str,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = 120,
    ) -> ExecResult:
        return self.backend.exec(self.sandbox_id, command, timeout=timeout, workdir=cwd, env=env)

    def create_session(self, session_id: str) -> Dict[str, Any]:
        with self._lock:
            if session_id in self._sessions:
                raise SandboxError(f"Session '{session_id}' already exists")
            sess = {"session_id": session_id, "created_at": time.time(), "commands": {}}
            self._sessions[session_id] = sess
            return {"session_id": session_id, "created_at": sess["created_at"]}

    def _spawn_async_proc(self, command: str, cwd: Optional[str]) -> subprocess.Popen:
        return self.backend._popen_interactive(self.sandbox_id, command, cwd=cwd)

    def exec_async(
        self,
        session_id: str,
        command: str,
        run_async: bool = False,
        cwd: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                sess = {"session_id": session_id, "created_at": time.time(), "commands": {}}
                self._sessions[session_id] = sess
            cmd_id = f"cmd_{secrets.token_hex(4)}"

        if not run_async:
            res = self.exec(command, cwd=cwd)
            rec = {
                "cmd_id": cmd_id,
                "command": command,
                "running": False,
                "exit_code": res.exit_code,
                "lines": [res.output],
                "popen": None,
                "cond": threading.Condition(),
            }
            with self._lock:
                sess["commands"][cmd_id] = rec
            return {
                "cmd_id": cmd_id,
                "exit_code": res.exit_code,
                "stdout": res.stdout,
                "stderr": res.stderr,
                "output": res.output,
            }

        popen = self._spawn_async_proc(command, cwd)
        cond = threading.Condition()
        rec = {
            "cmd_id": cmd_id,
            "command": command,
            "running": True,
            "exit_code": None,
            "lines": [],
            "popen": popen,
            "cond": cond,
        }
        with self._lock:
            sess["commands"][cmd_id] = rec

        def _pump() -> None:
            try:
                assert popen.stdout is not None
                for chunk in iter(lambda: popen.stdout.readline(), ""):
                    with cond:
                        rec["lines"].append(chunk)
                        cond.notify_all()
            finally:
                try:
                    if popen.stdout:
                        popen.stdout.close()
                except Exception:
                    pass
                code = popen.wait()
                with cond:
                    rec["exit_code"] = code
                    rec["running"] = False
                    cond.notify_all()

        threading.Thread(target=_pump, daemon=True, name=f"omni-sbx-proc-{cmd_id}").start()
        return {"cmd_id": cmd_id, "running": True, "exit_code": None}

    def logs(self, session_id: str, cmd_id: Optional[str] = None) -> str:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                raise SandboxError(f"Session '{session_id}' not found")
            if cmd_id is not None:
                rec = sess["commands"].get(cmd_id)
                if rec is None:
                    raise SandboxError(f"Command '{cmd_id}' not found in session '{session_id}'")
                with rec["cond"]:
                    return "".join(rec["lines"])
            parts: List[str] = []
            for rec in sess["commands"].values():
                with rec["cond"]:
                    parts.append("".join(rec["lines"]))
            return "\n".join(parts)

    def send_input(self, session_id: str, cmd_id: str, data: str) -> None:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                raise SandboxError(f"Session '{session_id}' not found")
            rec = sess["commands"].get(cmd_id)
            if rec is None:
                raise SandboxError(f"Command '{cmd_id}' not found")
            popen = rec.get("popen")
        if popen is None or popen.stdin is None:
            raise SandboxError(f"Command '{cmd_id}' is not accepting interactive input")
        popen.stdin.write(data)
        popen.stdin.flush()

    def list_sessions(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [self.get_session(sid) for sid in self._sessions]

    def get_session(self, session_id: str) -> Dict[str, Any]:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                raise SandboxError(f"Session '{session_id}' not found")
            cmds = [
                {
                    "cmd_id": cid,
                    "command": rec["command"],
                    "running": rec["running"],
                    "exit_code": rec["exit_code"],
                }
                for cid, rec in sess["commands"].items()
            ]
            return {"session_id": session_id, "created_at": sess["created_at"], "commands": cmds}

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            sess = self._sessions.pop(session_id, None)
        if sess is None:
            return False
        for rec in sess["commands"].values():
            popen = rec.get("popen")
            if popen is None:
                continue
            try:
                if popen.stdin:
                    popen.stdin.close()
            except Exception:
                pass
            if popen.poll() is None:
                try:
                    popen.kill()
                    popen.wait(timeout=2)
                except Exception:
                    pass
            try:
                if popen.stdout:
                    popen.stdout.close()
            except Exception:
                pass
        return True

    def exec_pty(
        self,
        command: str,
        cols: int = 80,
        rows: int = 24,
        timeout: Optional[float] = 30,
    ) -> ExecResult:
        env = {"COLUMNS": str(int(cols)), "LINES": str(int(rows))}
        if os.name == "nt" and self.backend.name == "worktree":
            return self.exec(command, env=env, timeout=timeout)
        pty_script = (
            "import os, pty, select, subprocess, sys\n"
            "master, slave = pty.openpty()\n"
            "p = subprocess.Popen(['sh', '-lc', sys.argv[1]], stdin=slave, stdout=slave, stderr=slave, close_fds=True)\n"
            "os.close(slave)\n"
            "out = bytearray()\n"
            "while True:\n"
            "    r, _, _ = select.select([master], [], [], 0.1)\n"
            "    if master in r:\n"
            "        try: data = os.read(master, 4096)\n"
            "        except OSError: break\n"
            "        if not data: break\n"
            "        out.extend(data)\n"
            "    elif p.poll() is not None:\n"
            "        break\n"
            "os.close(master)\n"
            "sys.stdout.write(out.decode('utf-8', 'replace'))\n"
            "sys.exit(p.wait())\n"
        )
        cmd = f"python3 -c {shlex.quote(pty_script)} {shlex.quote(command)}"
        return self.exec(cmd, env=env, timeout=timeout)


class _ExecCodeInterpreter(CodeInterpreter):
    """Stateful Python CodeInterpreter persisting globals and definitions per context."""

    def __init__(self, backend: "SandboxBackend", sandbox_id: str):
        self.backend = backend
        self.sandbox_id = sandbox_id
        self._contexts: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.RLock()

    def _state_path(self, context_id: str) -> str:
        if self.backend.name == "worktree":
            info = self.backend._require(self.sandbox_id)
            return os.path.join(info.worktree_path or ".", f".omni_ci_{context_id}.json")
        return f"/tmp/.omni_ci_{self.sandbox_id}_{context_id}.json"

    def create_context(self, cwd: Optional[str] = None, language: str = "python") -> Dict[str, Any]:
        cid = f"ctx_{secrets.token_hex(4)}"
        ctx = {"id": cid, "cwd": cwd, "language": language, "created_at": time.time()}
        with self._lock:
            self._contexts[cid] = ctx
        return dict(ctx)

    def list_contexts(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._contexts.values()]

    def delete_context(self, context_id: str) -> bool:
        with self._lock:
            existed = self._contexts.pop(context_id, None) is not None
        sp = self._state_path(context_id)
        if self.backend.name == "worktree":
            try:
                os.unlink(sp)
            except OSError:
                pass
        else:
            try:
                self.backend.fs(self.sandbox_id).delete_file(sp)
            except Exception:
                pass
        return existed

    def run_code(
        self,
        code: str,
        language: str = "python",
        context_id: Optional[str] = None,
        timeout: float = 30,
        env: Optional[Dict[str, str]] = None,
    ) -> ExecResult:
        if language != "python":
            return self.backend.exec(self.sandbox_id, code, timeout=timeout, env=env)
        cid = context_id or "default"
        with self._lock:
            if cid not in self._contexts:
                self._contexts[cid] = {"id": cid, "cwd": None, "language": "python", "created_at": time.time()}
        state_file = self._state_path(cid)
        payload = json.dumps({"code": code, "env": env or {}}).encode("utf-8")
        res = self.backend._exec_python_stdin(self.sandbox_id, _CI_RUNNER_SCRIPT, [state_file], payload, timeout=timeout)
        return _parse_ci_output(res.stdout, res.stderr, res.exit_code, res.timed_out)


class SandboxLSP:
    """JSON-RPC 2.0 LSP client running over container ``exec -i`` or local stdio."""

    def __init__(
        self,
        cmd_factory: Callable[[], List[str]],
        workdir: str = "/workspace",
        language_id: str = "python",
        cwd: Optional[str] = None,
    ):
        self._cmd_factory = cmd_factory
        self.workdir = workdir
        self.language_id = language_id
        self.cwd = cwd
        self._proc: Optional[subprocess.Popen] = None
        self._reader: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._next_id = 0
        self._pending: Dict[int, Dict[str, Any]] = {}
        self.notifications: List[Dict[str, Any]] = []
        self._initialized = False

    def start(self, initialize: bool = True) -> "SandboxLSP":
        if self._proc is not None and self._proc.poll() is None:
            return self
        argv = self._cmd_factory()
        self._proc = subprocess.Popen(
            argv,
            cwd=self.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="omni-sbx-lsp")
        self._reader.start()
        if initialize:
            root_uri = Path(self.workdir).resolve().as_uri() if self.cwd else f"file://{self.workdir}"
            self.request("initialize", {"processId": None, "rootUri": root_uri, "capabilities": {}}, auto_start=False)
            self.notify("initialized", {})
            self._initialized = True
        return self

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        stream = proc.stdout
        while True:
            headers: Dict[str, str] = {}
            while True:
                line = stream.readline()
                if not line:
                    return
                text = line.decode("ascii", "replace").strip()
                if not text:
                    break
                k, _, v = text.partition(":")
                headers[k.strip().lower()] = v.strip()
            length = int(headers.get("content-length") or 0)
            if length <= 0:
                continue
            body = stream.read(length)
            if len(body) < length:
                return
            try:
                msg = json.loads(body.decode("utf-8"))
            except ValueError:
                continue
            if "id" in msg and ("result" in msg or "error" in msg):
                with self._lock:
                    waiter = self._pending.pop(msg["id"], None)
                if waiter is not None:
                    waiter["msg"] = msg
                    waiter["ev"].set()
            else:
                with self._lock:
                    self.notifications.append(msg)

    def _send(self, payload: Dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise SandboxError("LSP server is not running")
        raw = json.dumps(payload).encode("utf-8")
        frame = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw
        with self._lock:
            self._proc.stdin.write(frame)
            self._proc.stdin.flush()

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        if self._proc is None:
            self.start()
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 20.0,
        auto_start: bool = True,
    ) -> Any:
        if auto_start and self._proc is None:
            self.start()
        with self._lock:
            self._next_id += 1
            req_id = self._next_id
            ev = threading.Event()
            waiter = {"ev": ev, "msg": None}
            self._pending[req_id] = waiter
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
        if not ev.wait(timeout=timeout):
            with self._lock:
                self._pending.pop(req_id, None)
            raise SandboxError(f"LSP request '{method}' timed out after {timeout}s")
        msg = waiter["msg"] or {}
        if "error" in msg and msg["error"] is not None:
            raise SandboxError(f"LSP error ({method}): {msg['error']}")
        return msg.get("result")

    def _uri(self, path: str) -> str:
        if path.startswith("file://"):
            return path
        if self.cwd:
            return Path(_host_confine(path, self.cwd)).resolve().as_uri()
        return f"file://{_posix_resolve(path, self.workdir)}"

    def did_open(self, path: str, language_id: Optional[str] = None, text: str = "") -> None:
        self.notify("textDocument/didOpen", {
            "textDocument": {
                "uri": self._uri(path),
                "languageId": language_id or self.language_id,
                "version": 1,
                "text": text,
            }
        })

    def did_close(self, path: str) -> None:
        self.notify("textDocument/didClose", {"textDocument": {"uri": self._uri(path)}})

    def document_symbols(self, path: str) -> Any:
        return self.request("textDocument/documentSymbol", {"textDocument": {"uri": self._uri(path)}})

    def workspace_symbols(self, query: str) -> Any:
        return self.request("workspace/symbol", {"query": query})

    def completions(self, path: str, line: int, character: int) -> Any:
        return self.request("textDocument/completion", {
            "textDocument": {"uri": self._uri(path)},
            "position": {"line": line, "character": character},
        })

    def definition(self, path: str, line: int, character: int) -> Any:
        return self.request("textDocument/definition", {
            "textDocument": {"uri": self._uri(path)},
            "position": {"line": line, "character": character},
        })

    def hover(self, path: str, line: int, character: int) -> Any:
        return self.request("textDocument/hover", {
            "textDocument": {"uri": self._uri(path)},
            "position": {"line": line, "character": character},
        })

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        if proc is not None:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


# --------------------------------------------------------------------------- Abstract SandboxBackend
class SandboxBackend(ABC):
    name: str = "base"

    @abstractmethod
    def create(self, config: Optional[Dict[str, Any]] = None) -> SandboxInfo: ...

    @abstractmethod
    def get(self, sandbox_id: str) -> Optional[SandboxInfo]: ...

    @abstractmethod
    def start(self, sandbox_id: str) -> SandboxInfo: ...

    @abstractmethod
    def stop(self, sandbox_id: str) -> SandboxInfo: ...

    @abstractmethod
    def pause(self, sandbox_id: str) -> SandboxInfo: ...

    @abstractmethod
    def unpause(self, sandbox_id: str) -> SandboxInfo: ...

    @abstractmethod
    def archive(self, sandbox_id: str) -> SandboxInfo: ...

    @abstractmethod
    def recover(self, sandbox_id: str) -> SandboxInfo: ...

    @abstractmethod
    def fork(
        self,
        sandbox_id: str,
        new_name: Optional[str] = None,
        labels: Optional[Dict[str, str]] = None,
    ) -> SandboxInfo: ...

    @abstractmethod
    def delete(self, sandbox_id: str, force: bool = True) -> bool: ...

    @abstractmethod
    def list(
        self,
        states: Optional[Sequence[str]] = None,
        labels: Optional[Dict[str, str]] = None,
    ) -> List[SandboxInfo]: ...

    @abstractmethod
    def resize(self, sandbox_id: str, resources: Dict[str, Any]) -> SandboxInfo: ...

    @abstractmethod
    def exec(
        self,
        sandbox_id: str,
        command: str,
        timeout: Optional[float] = 120,
        workdir: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> ExecResult: ...

    @abstractmethod
    def refresh_activity(self, sandbox_id: str) -> Optional[SandboxInfo]: ...

    @abstractmethod
    def enforce_auto_policies(self, now: Optional[float] = None) -> List[Dict[str, Any]]: ...

    @abstractmethod
    def get_preview_link(self, sandbox_id: str, port: int) -> Dict[str, Any]: ...

    @abstractmethod
    def fs(self, sandbox_id: str) -> SandboxFS: ...

    @abstractmethod
    def git(self, sandbox_id: str) -> SandboxGit: ...

    @abstractmethod
    def process(self, sandbox_id: str) -> SandboxProcess: ...

    @abstractmethod
    def code_interpreter(self, sandbox_id: str) -> CodeInterpreter: ...

    @abstractmethod
    def lsp(
        self,
        sandbox_id: str,
        language_id: str = "python",
        path_to_project: Optional[str] = None,
        command: Optional[List[str]] = None,
    ) -> SandboxLSP: ...

    def _require(self, sandbox_id: str) -> SandboxInfo:
        info = self.get(sandbox_id)
        if info is None:
            raise SandboxError(f"Sandbox '{sandbox_id}' not found")
        return info

    def _popen_interactive(self, sandbox_id: str, command: str, cwd: Optional[str] = None) -> subprocess.Popen:
        raise SandboxError(f"Interactive process sessions not supported on backend '{self.name}'")

    def _exec_python_stdin(
        self,
        sandbox_id: str,
        script: str,
        args: Sequence[str],
        stdin_bytes: bytes,
        timeout: Optional[float] = 30,
    ) -> ExecResult:
        raise SandboxError(f"Python runner not supported on backend '{self.name}'")


# --------------------------------------------------------------------------- LocalContainerBackend
class LocalContainerBackend(SandboxBackend):
    """Docker / Podman CLI sandbox backend with full lifecycle, hardening, and egress proxy."""

    name = "local"

    def __init__(
        self,
        agent_dir: Union[str, Path],
        runtime_getter: Optional[Callable[[], Optional[List[str]]]] = None,
    ):
        self.agent_dir = Path(agent_dir)
        self.store = _JsonStore(self.agent_dir / "sandboxes.json")
        self.snapshots = SnapshotRegistry(self.agent_dir)
        self.volumes = VolumeService(self.agent_dir)
        self._runtime_getter = runtime_getter or _default_runtime
        self._proxies: Dict[str, EgressProxyServer] = {}
        self._fs_cache: Dict[str, _ContainerSandboxFS] = {}
        self._git_cache: Dict[str, _ExecSandboxGit] = {}
        self._proc_cache: Dict[str, _ExecSandboxProcess] = {}
        self._ci_cache: Dict[str, _ExecCodeInterpreter] = {}
        self._policies: Dict[str, NetworkPolicy] = {}

    def _runtime(self) -> List[str]:
        rt = self._runtime_getter()
        if rt is None:
            raise SandboxError("no container runtime found (install Docker or Podman, or set OMNI_SANDBOX_RUNTIME)")
        return rt

    def _run_cli(
        self,
        args: List[str],
        timeout: float = 120,
        stdin_bytes: Optional[bytes] = None,
        text: bool = True,
    ) -> subprocess.CompletedProcess:
        rt = self._runtime()
        if text:
            stdin_str = stdin_bytes.decode("utf-8", "replace") if isinstance(stdin_bytes, (bytes, bytearray)) else stdin_bytes
            return subprocess.run(
                rt + args, capture_output=True, text=True, timeout=timeout, input=stdin_str,
                encoding="utf-8", errors="replace",
            )
        return subprocess.run(rt + args, capture_output=True, text=False, timeout=timeout, input=stdin_bytes)

    @staticmethod
    def _to_info(raw: Dict[str, Any]) -> SandboxInfo:
        fields = SandboxInfo.__dataclass_fields__
        return SandboxInfo(**{k: raw[k] for k in fields if k in raw})

    def _save(self, info: SandboxInfo) -> SandboxInfo:
        def _put(data: Dict[str, Any]) -> None:
            data.setdefault("sandboxes", {})[info.id] = info.to_dict()

        self.store.update(_put, {"sandboxes": {}})
        return info

    def _resolve_id(self, sandbox_id: str) -> Optional[SandboxInfo]:
        data = self.store.read({"sandboxes": {}})
        items = data.get("sandboxes") or {}
        if sandbox_id in items:
            return self._to_info(items[sandbox_id])
        for raw in items.values():
            if raw.get("name") == sandbox_id:
                return self._to_info(raw)
        return None

    def get(self, sandbox_id: str) -> Optional[SandboxInfo]:
        return self._resolve_id(sandbox_id)

    def _start_proxy_if_needed(self, info: SandboxInfo, policy: Optional[NetworkPolicy]) -> Optional[EgressProxyServer]:
        if policy is None or (not policy.has_allowlist() and not policy.credential_placeholders):
            return None
        existing = self._proxies.get(info.id)
        if existing is not None:
            return existing
        srv = EgressProxyServer(policy).start()
        self._proxies[info.id] = srv
        return srv

    def _stop_proxy(self, sandbox_id: str) -> None:
        srv = self._proxies.pop(sandbox_id, None)
        if srv is not None:
            srv.stop()

    def _build_run_args(self, info: SandboxInfo, image_override: Optional[str] = None) -> List[str]:
        args = ["run", "-d"]
        if info.ephemeral:
            args.append("--rm")
        args += ["--name", info.name]
        # Workspace mount MUST stay first `-v` for backwards compatibility with existing CLI consumers.
        if info.cwd:
            args += ["-v", f"{info.cwd}:{info.workdir}:{info.mount}"]
        for bind in self.volumes.resolve_mounts(info.volumes):
            args += ["-v", bind]
        args += ["-w", info.workdir]

        policy = self._policies.get(info.id) or (
            NetworkPolicy.from_config(info.network_policy) if info.network_policy is not None else None
        )
        proxy = self._start_proxy_if_needed(info, policy) if info.network or (policy and policy.has_allowlist()) else None

        if not info.network and proxy is None:
            args += ["--network", "none"]
        elif proxy is not None and policy and policy.block_all and not policy.has_allowlist():
            args += ["--network", "none"]

        res = info.resources or {}
        mem_flag = _format_memory_flag(res.get("memory"))
        if mem_flag:
            args += ["--memory", mem_flag]
        if res.get("cpu") is not None:
            args += ["--cpus", str(res["cpu"])]
        if res.get("gpu") is not None:
            args += ["--gpus", str(res["gpu"])]
        if info.user:
            args += ["--user", str(info.user)]

        # Hardening flags ALWAYS come before [image, "sleep", "infinity"]
        if info.hardening:
            pids = int(res.get("pids_limit") or 256)
            args += ["--cap-drop=ALL", "--security-opt=no-new-privileges", f"--pids-limit={pids}"]
        if info.read_only:
            args += ["--read-only", "--tmpfs", "/tmp:rw,size=64m"]

        env = dict(info.env or {})
        if policy is not None:
            env.update(policy.container_env())
        if proxy is not None:
            proxy_url = f"http://host.docker.internal:{proxy.port}"
            env.setdefault("HTTP_PROXY", proxy_url)
            env.setdefault("HTTPS_PROXY", proxy_url)
            env.setdefault("http_proxy", proxy_url)
            env.setdefault("https_proxy", proxy_url)
        for k, v in env.items():
            args += ["-e", f"{k}={v}"]

        for p in info.ports or ():
            spec = str(p)
            args += ["-p", spec if ":" in spec else f"{spec}:{spec}"]

        for lk, lv in (info.labels or {}).items():
            args += ["--label", f"{lk}={lv}"]

        image = image_override or info.snapshot_image or info.image
        args += [image, "sleep", "infinity"]
        return args

    def create(self, config: Optional[Dict[str, Any]] = None) -> SandboxInfo:
        cfg = dict(config or {})
        raw_img = cfg.get("image") or "python:3.12-slim"
        resources = _normalize_resources(cfg.get("resources") or {
            k: cfg.get(k) for k in ("cpu", "cpus", "memory", "disk", "gpu", "pids_limit") if cfg.get(k) is not None
        })
        if "cpus" in resources and "cpu" not in resources:
            resources["cpu"] = resources.pop("cpus")
        elif "cpus" in cfg and "cpu" not in resources:
            resources["cpu"] = cfg["cpus"]

        snapshot_name = cfg.get("snapshot")
        if snapshot_name:
            snap = self.snapshots.get(str(snapshot_name))
            if snap is None:
                raise SandboxError(f"Snapshot '{snapshot_name}' not found")
            self.snapshots.touch(snap.name)
            raw_img = snap.image
            for k in ("cpu", "memory", "disk", "gpu"):
                if resources.get(k) is None and getattr(snap, k) is not None:
                    resources[k] = getattr(snap, k)

        if isinstance(raw_img, Image):
            tag = cfg.get("image_tag") or f"omni-img-{secrets.token_hex(4)}:latest"
            image_str = raw_img.build(self._runtime(), tag)
        else:
            image_str = str(raw_img)

        sbx_id = str(cfg.get("id") or f"sbx_{secrets.token_hex(6)}")
        raw_name = str(cfg.get("name") or f"omni-{sbx_id[-10:]}")
        clean_name = re.sub(r"[^a-zA-Z0-9_.-]+", "-", raw_name).lower()
        if not clean_name.startswith("omni-"):
            clean_name = f"omni-{clean_name}"

        raw_net = cfg.get("network_policy") if cfg.get("network_policy") is not None else cfg.get("network")
        policy: Optional[NetworkPolicy] = None
        if isinstance(raw_net, (NetworkPolicy, dict)):
            policy = NetworkPolicy.from_config(raw_net)
            network_on = not policy.block_all or policy.has_allowlist()
        else:
            network_on = bool(cfg.get("network", False))

        now = time.time()
        info = SandboxInfo(
            id=sbx_id,
            name=clean_name,
            backend=self.name,
            image=image_str,
            state="created",
            workdir=str(cfg.get("workdir") or "/workspace"),
            cwd=os.path.abspath(cfg["cwd"]) if cfg.get("cwd") else None,
            mount="ro" if cfg.get("mount") == "ro" else "rw",
            network=network_on,
            hardening=bool(cfg.get("hardening", True)),
            read_only=bool(cfg.get("read_only", False)),
            user=cfg.get("user"),
            env={str(k): str(v) for k, v in (cfg.get("env") or {}).items()},
            ports=list(cfg.get("ports") or ()),
            volumes=[v.to_dict() if isinstance(v, VolumeMount) else v for v in (cfg.get("volumes") or ())],
            labels={str(k): str(v) for k, v in (cfg.get("labels") or {}).items()},
            resources=resources,
            network_policy=policy.to_dict() if policy is not None else None,
            auto_stop_interval=cfg.get("auto_stop_interval", 15.0),
            auto_archive_interval=cfg.get("auto_archive_interval"),
            auto_delete_interval=cfg.get("auto_delete_interval"),
            created_at=now,
            last_activity=now,
            ephemeral=bool(cfg.get("ephemeral", False)),
            metadata=dict(cfg.get("metadata") or {}),
        )
        if policy is not None:
            self._policies[info.id] = policy

        self._save(info)
        if cfg.get("auto_start", True):
            return self.start(info.id)
        return info

    def start(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        if info.state == "running" and info.container_created:
            return info
        if info.state == "archived":
            return self.recover(info.id)
        if info.state == "paused":
            return self.unpause(info.id)
        if info.state == "stopped" and info.container_created and not info.ephemeral:
            p = self._run_cli(["start", info.name], timeout=120)
            if p.returncode != 0:
                raise SandboxError(f"could not start container '{info.name}': {(p.stderr or p.stdout).strip()[:500]}")
        else:
            args = self._build_run_args(info)
            p = self._run_cli(args, timeout=300)
            if p.returncode != 0:
                self._stop_proxy(info.id)
                raise SandboxError(
                    f"could not start the sandbox container ({info.image}): {(p.stderr or p.stdout).strip()[:500]}"
                )
            info.container_created = True
        info.state = "running"
        info.stopped_at = None
        info.last_activity = time.time()
        return self._save(info)

    def stop(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        if info.container_created and info.state in ("running", "started", "paused"):
            p = self._run_cli(["stop", info.name], timeout=60)
            if p.returncode != 0:
                raise SandboxError(f"could not stop container '{info.name}': {(p.stderr or p.stdout).strip()[:500]}")
        self._stop_proxy(info.id)
        info.state = "stopped"
        info.stopped_at = time.time()
        if info.ephemeral:
            info.container_created = False
        return self._save(info)

    def pause(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        if not info.container_created:
            raise SandboxError(f"Sandbox '{info.name}' is not running")
        p = self._run_cli(["pause", info.name], timeout=30)
        if p.returncode != 0:
            raise SandboxError(f"could not pause container '{info.name}': {(p.stderr or p.stdout).strip()[:500]}")
        info.state = "paused"
        return self._save(info)

    def unpause(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        if info.state != "paused":
            return info
        p = self._run_cli(["unpause", info.name], timeout=30)
        if p.returncode != 0:
            raise SandboxError(f"could not unpause container '{info.name}': {(p.stderr or p.stdout).strip()[:500]}")
        info.state = "running"
        info.last_activity = time.time()
        return self._save(info)

    def archive(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        tag = f"omni-archive-{info.id.lower()}:{int(time.time())}"
        if info.container_created:
            p = self._run_cli(["commit", info.name, tag], timeout=300)
            if p.returncode != 0:
                raise SandboxError(f"archive commit failed for '{info.name}': {(p.stderr or p.stdout).strip()[:500]}")
            self._run_cli(["rm", "-f", info.name], timeout=30)
        else:
            tag = info.snapshot_image or info.image
        self._stop_proxy(info.id)
        info.snapshot_image = tag
        info.container_created = False
        info.state = "archived"
        info.archived_at = time.time()
        return self._save(info)

    def recover(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        if info.state == "running" and info.container_created:
            return info
        img = info.snapshot_image or info.image
        args = self._build_run_args(info, image_override=img)
        p = self._run_cli(args, timeout=300)
        if p.returncode != 0:
            self._stop_proxy(info.id)
            raise SandboxError(f"could not recover container '{info.name}': {(p.stderr or p.stdout).strip()[:500]}")
        info.state = "running"
        info.container_created = True
        info.stopped_at = None
        info.archived_at = None
        info.last_activity = time.time()
        return self._save(info)

    def fork(
        self,
        sandbox_id: str,
        new_name: Optional[str] = None,
        labels: Optional[Dict[str, str]] = None,
    ) -> SandboxInfo:
        src = self._require(sandbox_id)
        if src.container_created:
            fork_img = f"omni-fork-{src.id.lower()}-{secrets.token_hex(4)}:latest"
            p = self._run_cli(["commit", src.name, fork_img], timeout=300)
            if p.returncode != 0:
                raise SandboxError(f"fork commit failed for '{src.name}': {(p.stderr or p.stdout).strip()[:500]}")
        else:
            fork_img = src.snapshot_image or src.image
        merged_labels = dict(src.labels)
        if labels:
            merged_labels.update({str(k): str(v) for k, v in labels.items()})
        merged_labels["omni.forked_from"] = src.id
        return self.create({
            "name": new_name or f"{src.name}-fork-{secrets.token_hex(2)}",
            "image": fork_img,
            "workdir": src.workdir,
            "cwd": src.cwd,
            "mount": src.mount,
            "network": src.network,
            "network_policy": self._policies.get(src.id) or src.network_policy,
            "hardening": src.hardening,
            "read_only": src.read_only,
            "user": src.user,
            "env": src.env,
            "ports": src.ports,
            "volumes": src.volumes,
            "labels": merged_labels,
            "resources": src.resources,
            "auto_stop_interval": src.auto_stop_interval,
            "auto_archive_interval": src.auto_archive_interval,
            "auto_delete_interval": src.auto_delete_interval,
            "ephemeral": src.ephemeral,
        })

    def delete(self, sandbox_id: str, force: bool = True) -> bool:
        info = self.get(sandbox_id)
        if info is None:
            return False
        if info.container_created or force:
            try:
                self._run_cli(["rm", "-f", info.name], timeout=30)
            except Exception:
                pass
        self._stop_proxy(info.id)
        self._policies.pop(info.id, None)
        self._fs_cache.pop(info.id, None)
        self._git_cache.pop(info.id, None)
        proc = self._proc_cache.pop(info.id, None)
        if proc is not None:
            for s in list(proc._sessions):
                proc.delete_session(s)
        self._ci_cache.pop(info.id, None)

        def _remove(data: Dict[str, Any]) -> bool:
            return (data.get("sandboxes") or {}).pop(info.id, None) is not None

        return self.store.update(_remove, {"sandboxes": {}})

    def list(
        self,
        states: Optional[Sequence[str]] = None,
        labels: Optional[Dict[str, str]] = None,
    ) -> List[SandboxInfo]:
        data = self.store.read({"sandboxes": {}})
        wanted_states = {s.lower() for s in states} if states else None
        if wanted_states and "started" in wanted_states:
            wanted_states.add("running")
        if wanted_states and "running" in wanted_states:
            wanted_states.add("started")
        out: List[SandboxInfo] = []
        for raw in (data.get("sandboxes") or {}).values():
            if raw.get("backend") not in (None, self.name):
                continue
            info = self._to_info(raw)
            if wanted_states and info.state.lower() not in wanted_states:
                continue
            if labels and any(info.labels.get(k) != v for k, v in labels.items()):
                continue
            out.append(info)
        return sorted(out, key=lambda s: s.created_at)

    def resize(self, sandbox_id: str, resources: Dict[str, Any]) -> SandboxInfo:
        info = self._require(sandbox_id)
        norm = _normalize_resources(resources)
        if "cpus" in resources and "cpu" not in norm:
            norm["cpu"] = resources["cpus"]
        updated = dict(info.resources)
        updated.update(norm)
        if info.container_created and info.state in ("running", "started"):
            cmd = ["update"]
            if norm.get("cpu") is not None:
                cmd += ["--cpus", str(norm["cpu"])]
            mem_flag = _format_memory_flag(norm.get("memory"))
            if mem_flag:
                cmd += ["--memory", mem_flag]
            if len(cmd) > 1:
                p = self._run_cli(cmd + [info.name], timeout=30)
                if p.returncode != 0:
                    raise SandboxError(f"resize failed: {(p.stderr or p.stdout).strip()[:500]}")
        info.resources = updated
        return self._save(info)

    def _exec_argv(
        self,
        sandbox_id: str,
        argv: List[str],
        timeout: Optional[float] = 120,
        workdir: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        stdin_bytes: Optional[bytes] = None,
    ) -> ExecResult:
        info = self._require(sandbox_id)
        if info.state != "running" or not info.container_created:
            info = self.start(info.id)
        wd = workdir or info.workdir or "/workspace"
        cmd = ["exec"]
        if stdin_bytes is not None:
            cmd.append("-i")
        cmd += ["-w", wd]
        for k, v in (env or {}).items():
            cmd += ["-e", f"{k}={v}"]
        cmd += [info.name] + argv
        try:
            p = self._run_cli(cmd, timeout=float(timeout or 120), stdin_bytes=stdin_bytes, text=True)
        except subprocess.TimeoutExpired:
            self.refresh_activity(info.id)
            return ExecResult(exit_code=None, output=f"Command timed out after {float(timeout or 120):.0f} seconds", timed_out=True)
        self.refresh_activity(info.id)
        out = (p.stdout or "") + (p.stderr or "")
        return ExecResult(exit_code=p.returncode, stdout=p.stdout or "", stderr=p.stderr or "", output=out)

    def _exec_argv_bytes(
        self,
        sandbox_id: str,
        argv: List[str],
        timeout: Optional[float] = 120,
        workdir: Optional[str] = None,
        stdin_bytes: Optional[bytes] = None,
    ) -> Tuple[int, bytes, bytes]:
        info = self._require(sandbox_id)
        if info.state != "running" or not info.container_created:
            info = self.start(info.id)
        wd = workdir or info.workdir or "/workspace"
        cmd = ["exec"]
        if stdin_bytes is not None:
            cmd.append("-i")
        cmd += ["-w", wd, info.name] + argv
        p = self._run_cli(cmd, timeout=float(timeout or 120), stdin_bytes=stdin_bytes, text=False)
        self.refresh_activity(info.id)
        return p.returncode, p.stdout or b"", p.stderr or b""

    def exec(
        self,
        sandbox_id: str,
        command: str,
        timeout: Optional[float] = 120,
        workdir: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> ExecResult:
        return self._exec_argv(sandbox_id, ["sh", "-lc", command], timeout=timeout, workdir=workdir, env=env)

    def _popen_interactive(self, sandbox_id: str, command: str, cwd: Optional[str] = None) -> subprocess.Popen:
        info = self._require(sandbox_id)
        if info.state != "running" or not info.container_created:
            info = self.start(info.id)
        wd = cwd or info.workdir or "/workspace"
        rt = self._runtime()
        return subprocess.Popen(
            rt + ["exec", "-i", "-w", wd, info.name, "sh", "-lc", command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _exec_python_stdin(
        self,
        sandbox_id: str,
        script: str,
        args: Sequence[str],
        stdin_bytes: bytes,
        timeout: Optional[float] = 30,
    ) -> ExecResult:
        b64_payload = base64.b64encode(stdin_bytes).decode("ascii")
        b64_script = base64.b64encode(script.encode("utf-8")).decode("ascii")
        wrapper = (
            "import base64, io, sys\n"
            f"sys.argv = ['omni_ci'] + {list(args)!r}\n"
            f"sys.stdin = io.StringIO(base64.b64decode({b64_payload!r}).decode('utf-8'))\n"
            f"exec(compile(base64.b64decode({b64_script!r}).decode('utf-8'), '<omni-ci-runner>', 'exec'), {{'__name__': '__main__'}})\n"
        )
        return self._exec_argv(sandbox_id, ["python3", "-c", wrapper], timeout=timeout)

    def refresh_activity(self, sandbox_id: str) -> Optional[SandboxInfo]:
        def _touch(data: Dict[str, Any]) -> Optional[SandboxInfo]:
            raw = (data.get("sandboxes") or {}).get(sandbox_id)
            if raw is None:
                return None
            raw["last_activity"] = time.time()
            return self._to_info(raw)

        return self.store.update(_touch, {"sandboxes": {}})

    def enforce_auto_policies(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        actions: List[Dict[str, Any]] = []
        for info in self.list():
            if info.state in ("running", "started") and info.auto_stop_interval and info.auto_stop_interval > 0:
                if (ts - info.last_activity) >= float(info.auto_stop_interval) * 60.0:
                    self.stop(info.id)
                    actions.append({"id": info.id, "action": "stopped"})
                    info = self._require(info.id)
            if info.state == "stopped" and info.auto_archive_interval and info.auto_archive_interval > 0:
                ref = info.stopped_at or info.last_activity
                if (ts - ref) >= float(info.auto_archive_interval) * 60.0:
                    self.archive(info.id)
                    actions.append({"id": info.id, "action": "archived"})
                    info = self._require(info.id)
            if info.state in ("stopped", "archived") and info.auto_delete_interval and info.auto_delete_interval > 0:
                ref = info.archived_at or info.stopped_at or info.last_activity
                if (ts - ref) >= float(info.auto_delete_interval) * 60.0:
                    self.delete(info.id)
                    actions.append({"id": info.id, "action": "deleted"})
        return actions

    def get_preview_link(self, sandbox_id: str, port: int) -> Dict[str, Any]:
        info = self._require(sandbox_id)
        host_port = int(port)
        for p in info.ports or ():
            s = str(p)
            if ":" in s:
                hp, cp = s.rsplit(":", 1)
                if cp.split("/")[0] == str(port):
                    host_port = int(hp.split(":")[-1])
                    break
        return {"url": f"http://127.0.0.1:{host_port}", "port": int(port), "host_port": host_port, "token": None}

    def snapshot_commit(self, sandbox_id: str, name: str) -> SnapshotRecord:
        info = self._require(sandbox_id)
        if not info.container_created:
            raise SandboxError("Nothing to snapshot yet: the sandbox starts with the first command.")
        p = self._run_cli(["commit", info.name, name], timeout=300)
        if p.returncode != 0:
            raise SandboxError(f"Snapshot failed: {(p.stderr or p.stdout).strip()[:300]}")
        res = info.resources or {}
        return self.snapshots.create(
            name=name, image=name,
            cpu=res.get("cpu"), memory=res.get("memory"), disk=res.get("disk"), gpu=res.get("gpu"),
        )

    def fs(self, sandbox_id: str) -> SandboxFS:
        self._require(sandbox_id)
        return self._fs_cache.setdefault(sandbox_id, _ContainerSandboxFS(self, sandbox_id))

    def git(self, sandbox_id: str) -> SandboxGit:
        self._require(sandbox_id)
        return self._git_cache.setdefault(sandbox_id, _ExecSandboxGit(self, sandbox_id))

    def process(self, sandbox_id: str) -> SandboxProcess:
        self._require(sandbox_id)
        return self._proc_cache.setdefault(sandbox_id, _ExecSandboxProcess(self, sandbox_id))

    def code_interpreter(self, sandbox_id: str) -> CodeInterpreter:
        self._require(sandbox_id)
        return self._ci_cache.setdefault(sandbox_id, _ExecCodeInterpreter(self, sandbox_id))

    def lsp(
        self,
        sandbox_id: str,
        language_id: str = "python",
        path_to_project: Optional[str] = None,
        command: Optional[List[str]] = None,
    ) -> SandboxLSP:
        info = self._require(sandbox_id)
        wd = path_to_project or info.workdir or "/workspace"
        default_cmds = {
            "python": ["pyright-langserver", "--stdio"],
            "typescript": ["typescript-language-server", "--stdio"],
            "javascript": ["typescript-language-server", "--stdio"],
            "go": ["gopls"],
            "rust": ["rust-analyzer"],
        }
        lsp_cmd = list(command or default_cmds.get(language_id, ["pyright-langserver", "--stdio"]))

        def _factory() -> List[str]:
            if info.state != "running" or not info.container_created:
                self.start(info.id)
            return self._runtime() + ["exec", "-i", "-w", wd, info.name] + lsp_cmd

        return SandboxLSP(_factory, workdir=wd, language_id=language_id)


# --------------------------------------------------------------------------- WorktreeBackend
class WorktreeBackend(SandboxBackend):
    """Lightweight Git worktree isolation backend (runs commands & tools in linked branches)."""

    name = "worktree"

    def __init__(self, agent_dir: Union[str, Path], repo_dir: Optional[str] = None):
        self.agent_dir = Path(agent_dir)
        self.repo_dir = os.path.abspath(repo_dir or os.getcwd())
        self.worktrees_dir = self.agent_dir / "worktrees"
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        self.store = _JsonStore(self.agent_dir / "sandboxes.json")
        self._fs_cache: Dict[str, _HostSandboxFS] = {}
        self._git_cache: Dict[str, _ExecSandboxGit] = {}
        self._proc_cache: Dict[str, _ExecSandboxProcess] = {}
        self._ci_cache: Dict[str, _ExecCodeInterpreter] = {}

    @staticmethod
    def _to_info(raw: Dict[str, Any]) -> SandboxInfo:
        fields = SandboxInfo.__dataclass_fields__
        return SandboxInfo(**{k: raw[k] for k in fields if k in raw})

    def _save(self, info: SandboxInfo) -> SandboxInfo:
        def _put(data: Dict[str, Any]) -> None:
            data.setdefault("sandboxes", {})[info.id] = info.to_dict()

        self.store.update(_put, {"sandboxes": {}})
        return info

    def _git_cmd(
        self,
        args: List[str],
        cwd: Optional[str] = None,
        check: bool = True,
        input_bytes: Optional[bytes] = None,
    ) -> subprocess.CompletedProcess:
        proc = subprocess.run(["git", *args], cwd=cwd or self.repo_dir, capture_output=True, input=input_bytes)
        if check and proc.returncode != 0:
            raise SandboxError(f"git {' '.join(args[:2])} failed: {proc.stderr.decode(errors='replace').strip()}")
        return proc

    def _require_repo(self, repo_dir: str) -> None:
        if not shutil.which("git"):
            raise SandboxError("git is not installed")
        probe = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=repo_dir, capture_output=True)
        if probe.returncode != 0:
            raise SandboxError(f"{repo_dir} is not a git repository")

    def create(self, config: Optional[Dict[str, Any]] = None) -> SandboxInfo:
        cfg = dict(config or {})
        repo = os.path.abspath(cfg.get("cwd") or self.repo_dir)
        self._require_repo(repo)
        wt_id = str(cfg.get("id") or f"wt_{secrets.token_hex(4)}")
        name = str(cfg.get("name") or wt_id)
        branch = str(cfg.get("branch") or f"omni/{wt_id}")
        wt_path = str((self.worktrees_dir / f"{os.path.basename(repo)}-{wt_id}").resolve())
        base = self._git_cmd(["rev-parse", "HEAD"], cwd=repo).stdout.decode().strip()
        start_ref = str(cfg.get("from_ref") or "HEAD")
        self._git_cmd(["worktree", "add", "-b", branch, wt_path, start_ref], cwd=repo)

        patch = self._git_cmd(["diff", "HEAD", "--binary"], cwd=repo).stdout
        if patch.strip():
            self._git_cmd(["apply", "--whitespace=nowarn", "-"], cwd=wt_path, check=False, input_bytes=patch)

        now = time.time()
        info = SandboxInfo(
            id=wt_id,
            name=name,
            backend=self.name,
            image="worktree",
            state="running",
            workdir=wt_path,
            cwd=repo,
            labels={str(k): str(v) for k, v in (cfg.get("labels") or {}).items()},
            auto_stop_interval=cfg.get("auto_stop_interval", 15.0),
            auto_archive_interval=cfg.get("auto_archive_interval"),
            auto_delete_interval=cfg.get("auto_delete_interval"),
            created_at=now,
            last_activity=now,
            branch=branch,
            base_commit=base,
            worktree_path=wt_path,
            metadata=dict(cfg.get("metadata") or {}),
        )
        return self._save(info)

    def get(self, sandbox_id: str) -> Optional[SandboxInfo]:
        data = self.store.read({"sandboxes": {}})
        items = data.get("sandboxes") or {}
        if sandbox_id in items and items[sandbox_id].get("backend") == self.name:
            return self._to_info(items[sandbox_id])
        for raw in items.values():
            if raw.get("backend") == self.name and raw.get("name") == sandbox_id:
                return self._to_info(raw)
        return None

    def start(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        if info.state == "archived":
            return self.recover(info.id)
        info.state = "running"
        info.stopped_at = None
        info.last_activity = time.time()
        return self._save(info)

    def stop(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        info.state = "stopped"
        info.stopped_at = time.time()
        return self._save(info)

    def pause(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        info.state = "paused"
        return self._save(info)

    def unpause(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        info.state = "running"
        info.last_activity = time.time()
        return self._save(info)

    def archive(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        if info.worktree_path and os.path.isdir(info.worktree_path):
            self.commit(info.id, message="omni: archive worktree snapshot")
            self._git_cmd(["worktree", "remove", "--force", info.worktree_path], cwd=info.cwd or self.repo_dir, check=False)
            shutil.rmtree(info.worktree_path, ignore_errors=True)
        info.state = "archived"
        info.archived_at = time.time()
        return self._save(info)

    def recover(self, sandbox_id: str) -> SandboxInfo:
        info = self._require(sandbox_id)
        if info.worktree_path and not os.path.isdir(info.worktree_path):
            self._git_cmd(["worktree", "add", info.worktree_path, info.branch or "HEAD"], cwd=info.cwd or self.repo_dir)
        info.state = "running"
        info.archived_at = None
        info.stopped_at = None
        info.last_activity = time.time()
        return self._save(info)

    def fork(
        self,
        sandbox_id: str,
        new_name: Optional[str] = None,
        labels: Optional[Dict[str, str]] = None,
    ) -> SandboxInfo:
        src = self._require(sandbox_id)
        self.commit(src.id, message="omni: snapshot before fork")
        merged = dict(src.labels)
        if labels:
            merged.update({str(k): str(v) for k, v in labels.items()})
        merged["omni.forked_from"] = src.id
        return self.create({
            "name": new_name or f"{src.name}-fork-{secrets.token_hex(2)}",
            "cwd": src.cwd or self.repo_dir,
            "from_ref": src.branch or "HEAD",
            "labels": merged,
        })

    def delete(self, sandbox_id: str, force: bool = True) -> bool:
        return self.discard(sandbox_id)

    def discard(self, sandbox_id: str) -> bool:
        info = self.get(sandbox_id)
        if info is None:
            return False
        repo = info.cwd or self.repo_dir
        if info.worktree_path:
            self._git_cmd(["worktree", "remove", "--force", info.worktree_path], cwd=repo, check=False)
            shutil.rmtree(info.worktree_path, ignore_errors=True)
        if info.branch:
            self._git_cmd(["branch", "-D", info.branch], cwd=repo, check=False)
        self._fs_cache.pop(info.id, None)
        self._git_cache.pop(info.id, None)
        self._proc_cache.pop(info.id, None)
        self._ci_cache.pop(info.id, None)

        def _rm(data: Dict[str, Any]) -> bool:
            return (data.get("sandboxes") or {}).pop(info.id, None) is not None

        return self.store.update(_rm, {"sandboxes": {}})

    def list(
        self,
        states: Optional[Sequence[str]] = None,
        labels: Optional[Dict[str, str]] = None,
    ) -> List[SandboxInfo]:
        data = self.store.read({"sandboxes": {}})
        wanted = {s.lower() for s in states} if states else None
        out: List[SandboxInfo] = []
        for raw in (data.get("sandboxes") or {}).values():
            if raw.get("backend") != self.name:
                continue
            info = self._to_info(raw)
            if wanted and info.state.lower() not in wanted:
                continue
            if labels and any(info.labels.get(k) != v for k, v in labels.items()):
                continue
            out.append(info)
        return sorted(out, key=lambda s: s.created_at)

    def resize(self, sandbox_id: str, resources: Dict[str, Any]) -> SandboxInfo:
        info = self._require(sandbox_id)
        info.resources.update(_normalize_resources(resources))
        return self._save(info)

    def exec(
        self,
        sandbox_id: str,
        command: str,
        timeout: Optional[float] = 120,
        workdir: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> ExecResult:
        info = self._require(sandbox_id)
        if info.state == "archived":
            info = self.recover(info.id)
        wt_path = info.worktree_path or self.repo_dir
        cwd = _host_confine(workdir, wt_path) if workdir else wt_path
        prefix, _ = find_shell()
        full_env = dict(os.environ)
        full_env.update(info.env or {})
        full_env.update(env or {})
        try:
            proc = subprocess.run(
                prefix + [command], cwd=cwd, capture_output=True, text=True,
                timeout=timeout, env=full_env, encoding="utf-8", errors="replace",
            )
            self.refresh_activity(info.id)
            out = (proc.stdout or "") + (proc.stderr or "")
            return ExecResult(exit_code=proc.returncode, stdout=proc.stdout or "", stderr=proc.stderr or "", output=out)
        except subprocess.TimeoutExpired:
            return ExecResult(exit_code=None, output=f"Command timed out after {float(timeout or 120):.0f} seconds", timed_out=True)

    def _popen_interactive(self, sandbox_id: str, command: str, cwd: Optional[str] = None) -> subprocess.Popen:
        info = self._require(sandbox_id)
        wt_path = info.worktree_path or self.repo_dir
        run_cwd = _host_confine(cwd, wt_path) if cwd else wt_path
        prefix, _ = find_shell()
        return subprocess.Popen(
            prefix + [command], cwd=run_cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        )

    def _exec_python_stdin(
        self,
        sandbox_id: str,
        script: str,
        args: Sequence[str],
        stdin_bytes: bytes,
        timeout: Optional[float] = 30,
    ) -> ExecResult:
        import sys
        info = self._require(sandbox_id)
        wt_path = info.worktree_path or self.repo_dir
        try:
            proc = subprocess.run(
                [sys.executable, "-c", script, *args],
                cwd=wt_path, input=stdin_bytes.decode("utf-8"), capture_output=True, text=True,
                timeout=timeout, encoding="utf-8", errors="replace",
            )
            return ExecResult(exit_code=proc.returncode, stdout=proc.stdout or "", stderr=proc.stderr or "",
                              output=(proc.stdout or "") + (proc.stderr or ""))
        except subprocess.TimeoutExpired:
            return ExecResult(exit_code=None, output=f"Command timed out after {float(timeout or 30):.0f} seconds", timed_out=True)

    def diff(self, sandbox_id: str, base: Optional[str] = None) -> str:
        info = self._require(sandbox_id)
        wt_path = info.worktree_path or self.repo_dir
        ref = base or info.base_commit or "HEAD"
        return self._git_cmd(["diff", ref], cwd=wt_path).stdout.decode("utf-8", "replace")

    def commit(self, sandbox_id: str, message: str = "omni: worktree sandbox changes") -> bool:
        info = self._require(sandbox_id)
        wt_path = info.worktree_path or self.repo_dir
        self._git_cmd(["add", "-A"], cwd=wt_path)
        if not self._git_cmd(["status", "--porcelain"], cwd=wt_path).stdout.strip():
            return False
        self._git_cmd(["-c", "user.name=omni", "-c", "user.email=omni@localhost", "commit", "-m", message], cwd=wt_path)
        return True

    def merge(self, sandbox_id: str) -> Tuple[bool, str]:
        info = self._require(sandbox_id)
        repo = info.cwd or self.repo_dir
        self.commit(info.id)
        merged = self._git_cmd(["merge", "--ff-only", info.branch or "HEAD"], cwd=repo, check=False)
        if merged.returncode != 0:
            return False, (
                "Fast-forward merge refused (main moved or has conflicting local changes): "
                + merged.stderr.decode(errors="replace").strip()
            )
        branch = info.branch
        self.discard(info.id)
        return True, f"Merged '{branch}' into current branch"

    def refresh_activity(self, sandbox_id: str) -> Optional[SandboxInfo]:
        def _touch(data: Dict[str, Any]) -> Optional[SandboxInfo]:
            raw = (data.get("sandboxes") or {}).get(sandbox_id)
            if raw is None or raw.get("backend") != self.name:
                return None
            raw["last_activity"] = time.time()
            return self._to_info(raw)

        return self.store.update(_touch, {"sandboxes": {}})

    def enforce_auto_policies(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        actions: List[Dict[str, Any]] = []
        for info in self.list():
            if info.state == "running" and info.auto_stop_interval and info.auto_stop_interval > 0:
                if (ts - info.last_activity) >= float(info.auto_stop_interval) * 60.0:
                    self.stop(info.id)
                    actions.append({"id": info.id, "action": "stopped"})
                    info = self._require(info.id)
            if info.state == "stopped" and info.auto_archive_interval and info.auto_archive_interval > 0:
                ref = info.stopped_at or info.last_activity
                if (ts - ref) >= float(info.auto_archive_interval) * 60.0:
                    self.archive(info.id)
                    actions.append({"id": info.id, "action": "archived"})
                    info = self._require(info.id)
            if info.state in ("stopped", "archived") and info.auto_delete_interval and info.auto_delete_interval > 0:
                ref = info.archived_at or info.stopped_at or info.last_activity
                if (ts - ref) >= float(info.auto_delete_interval) * 60.0:
                    self.delete(info.id)
                    actions.append({"id": info.id, "action": "deleted"})
        return actions

    def get_preview_link(self, sandbox_id: str, port: int) -> Dict[str, Any]:
        self._require(sandbox_id)
        return {"url": f"http://127.0.0.1:{int(port)}", "port": int(port), "token": None}

    def fs(self, sandbox_id: str) -> SandboxFS:
        info = self._require(sandbox_id)
        return self._fs_cache.setdefault(sandbox_id, _HostSandboxFS(info.worktree_path or self.repo_dir))

    def git(self, sandbox_id: str) -> SandboxGit:
        self._require(sandbox_id)
        return self._git_cache.setdefault(sandbox_id, _ExecSandboxGit(self, sandbox_id))

    def process(self, sandbox_id: str) -> SandboxProcess:
        self._require(sandbox_id)
        return self._proc_cache.setdefault(sandbox_id, _ExecSandboxProcess(self, sandbox_id))

    def code_interpreter(self, sandbox_id: str) -> CodeInterpreter:
        self._require(sandbox_id)
        return self._ci_cache.setdefault(sandbox_id, _ExecCodeInterpreter(self, sandbox_id))

    def lsp(
        self,
        sandbox_id: str,
        language_id: str = "python",
        path_to_project: Optional[str] = None,
        command: Optional[List[str]] = None,
    ) -> SandboxLSP:
        info = self._require(sandbox_id)
        wt_path = info.worktree_path or self.repo_dir
        lsp_cmd = list(command or ["pyright-langserver", "--stdio"])
        return SandboxLSP(lambda: lsp_cmd, workdir=wt_path, language_id=language_id, cwd=wt_path)


# --------------------------------------------------------------------------- Daytona REST + Toolbox Backend
class DaytonaHttpClient:
    """Pure-stdlib REST + Toolbox client for Daytona."""

    def __init__(
        self,
        api_url: str,
        api_key: Optional[str] = None,
        organization_id: Optional[str] = None,
        timeout: float = 30.0,
    ):
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key or ""
        self.organization_id = organization_id
        self.timeout = timeout

    def _headers(self, extra: Optional[Dict[str, str]] = None, content_type: Optional[str] = "application/json") -> Dict[str, str]:
        hdrs: Dict[str, str] = {}
        if self.api_key:
            hdrs["Authorization"] = f"Bearer {self.api_key}"
        if self.organization_id:
            hdrs["X-Daytona-Organization-ID"] = self.organization_id
        if content_type:
            hdrs["Content-Type"] = content_type
        if extra:
            hdrs.update(extra)
        return hdrs

    def request_raw(
        self,
        method: str,
        url: str,
        body: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> bytes:
        req = urllib.request.Request(url, data=body, headers=headers or {}, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            msg = raw.decode("utf-8", "replace")
            try:
                parsed = json.loads(msg)
                msg = parsed.get("message") or parsed.get("error") or msg
            except ValueError:
                pass
            raise SandboxError(f"Daytona API {method} {url} failed ({exc.code}): {msg}") from None
        except urllib.error.URLError as exc:
            raise SandboxError(f"Daytona API {method} {url} unreachable: {exc.reason}") from None

    def request_json(
        self,
        method: str,
        path_or_url: str,
        payload: Any = None,
        query: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        url = path_or_url if path_or_url.startswith(("http://", "https://")) else f"{self.api_url}{path_or_url}"
        if query:
            qs = urllib.parse.urlencode([(k, v) for k, v in query.items() if v is not None], doseq=True)
            if qs:
                url += ("&" if "?" in url else "?") + qs
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        raw = self.request_raw(method, url, body=body, headers=self._headers(), timeout=timeout)
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            return {"raw": raw.decode("utf-8", "replace")}


class _DaytonaSandboxFS(SandboxFS):
    def __init__(self, backend: "DaytonaApiBackend", sandbox_id: str):
        self.backend = backend
        self.sandbox_id = sandbox_id

    def _tb(self, path: str) -> str:
        return self.backend._toolbox_url(self.sandbox_id, path)

    def download_file(self, remote_path: str, local_path: Optional[Union[str, Path]] = None) -> bytes:
        q = urllib.parse.urlencode({"path": remote_path})
        data = self.backend.client.request_raw(
            "GET", self._tb(f"/files/download?{q}"), headers=self.backend.client._headers(content_type=None)
        )
        if local_path is not None:
            lp = Path(local_path)
            lp.parent.mkdir(parents=True, exist_ok=True)
            lp.write_bytes(data)
        return data

    def read_file(self, path: str, encoding: str = "utf-8") -> str:
        return self.download_file(path).decode(encoding, "replace")

    def upload_file(self, src: Union[str, Path, bytes], remote_path: str) -> None:
        data = src if isinstance(src, (bytes, bytearray)) else Path(src).read_bytes()
        q = urllib.parse.urlencode({"path": remote_path})
        self.backend.client.request_raw(
            "POST",
            self._tb(f"/files/upload?{q}"),
            body=bytes(data),
            headers=self.backend.client._headers(content_type="application/octet-stream"),
        )

    def write_file(self, path: str, content: Union[str, bytes]) -> None:
        self.upload_file(content.encode("utf-8") if isinstance(content, str) else bytes(content), path)

    def list_files(self, path: str = ".") -> List[Dict[str, Any]]:
        res = self.backend.client.request_json("GET", self._tb("/files"), query={"path": path})
        return res if isinstance(res, list) else list(res.get("files") or [])

    def delete_file(self, path: str, recursive: bool = False) -> None:
        self.backend.client.request_json(
            "DELETE", self._tb("/files"), query={"path": path, "recursive": str(recursive).lower()}
        )

    def move_files(self, source: str, destination: str) -> None:
        self.backend.client.request_json(
            "POST", self._tb("/files/move"), query={"source": source, "destination": destination}
        )

    def find_files(self, path: str = ".", pattern: str = "*") -> List[str]:
        res = self.backend.client.request_json("GET", self._tb("/files/find"), query={"path": path, "pattern": pattern})
        if isinstance(res, list):
            return [str(x) for x in res]
        return [str(x) for x in (res.get("files") or [])]

    def search_files(
        self,
        path: str = ".",
        pattern: str = "",
        glob: Optional[str] = None,
        ignore_case: bool = False,
        literal: bool = False,
    ) -> List[Dict[str, Any]]:
        res = self.backend.client.request_json(
            "GET",
            self._tb("/files/search"),
            query={"path": path, "pattern": pattern, "glob": glob,
                   "ignoreCase": str(ignore_case).lower(), "literal": str(literal).lower()},
        )
        return res if isinstance(res, list) else list(res.get("matches") or [])

    def replace_in_files(self, files: Sequence[str], pattern: str, new_value: str) -> List[Dict[str, Any]]:
        res = self.backend.client.request_json(
            "POST", self._tb("/files/replace"), payload={"files": list(files), "pattern": pattern, "newValue": new_value}
        )
        return res if isinstance(res, list) else list(res.get("results") or [])

    def set_permissions(
        self,
        path: str,
        mode: Optional[str] = None,
        owner: Optional[str] = None,
        group: Optional[str] = None,
    ) -> None:
        self.backend.client.request_json(
            "POST", self._tb("/files/permissions"),
            payload={"path": path, "mode": mode, "owner": owner, "group": group},
        )


class _DaytonaSandboxGit(SandboxGit):
    def __init__(self, backend: "DaytonaApiBackend", sandbox_id: str):
        self.backend = backend
        self.sandbox_id = sandbox_id

    def _tb(self, path: str) -> str:
        return self.backend._toolbox_url(self.sandbox_id, path)

    def clone(
        self,
        url: str,
        path: Optional[str] = None,
        branch: Optional[str] = None,
        commit_id: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.backend.client.request_json(
            "POST", self._tb("/git/clone"),
            payload={"url": url, "path": path, "branch": branch, "commitId": commit_id,
                     "username": username, "password": password},
        )

    def status(self, path: str = ".") -> Dict[str, Any]:
        return self.backend.client.request_json("GET", self._tb("/git/status"), query={"path": path})

    def add(self, path: str = ".", files: Sequence[str] = (".",)) -> None:
        self.backend.client.request_json("POST", self._tb("/git/add"), payload={"path": path, "files": list(files)})

    def commit(
        self,
        path: str = ".",
        message: str = "",
        author: str = "omni",
        email: str = "omni@localhost",
        allow_empty: bool = False,
    ) -> Dict[str, Any]:
        return self.backend.client.request_json(
            "POST", self._tb("/git/commit"),
            payload={"path": path, "message": message, "author": author, "email": email, "allowEmpty": allow_empty},
        )

    def push(
        self,
        path: str = ".",
        username: Optional[str] = None,
        password: Optional[str] = None,
        remote: str = "origin",
        branch: Optional[str] = None,
    ) -> None:
        self.backend.client.request_json(
            "POST", self._tb("/git/push"),
            payload={"path": path, "username": username, "password": password, "remote": remote, "branch": branch},
        )

    def pull(
        self,
        path: str = ".",
        username: Optional[str] = None,
        password: Optional[str] = None,
        remote: str = "origin",
        branch: Optional[str] = None,
    ) -> None:
        self.backend.client.request_json(
            "POST", self._tb("/git/pull"),
            payload={"path": path, "username": username, "password": password, "remote": remote, "branch": branch},
        )

    def branches(self, path: str = ".") -> List[str]:
        res = self.backend.client.request_json("GET", self._tb("/git/branches"), query={"path": path})
        return res if isinstance(res, list) else list(res.get("branches") or [])

    def create_branch(self, path: str = ".", name: str = "", checkout: bool = True) -> None:
        self.backend.client.request_json(
            "POST", self._tb("/git/branches"), payload={"path": path, "name": name, "checkout": checkout}
        )

    def checkout_branch(self, path: str = ".", name: str = "") -> None:
        self.backend.client.request_json("POST", self._tb("/git/checkout"), payload={"path": path, "branch": name})

    def diff(self, path: str = ".", base: Optional[str] = None) -> str:
        res = self.backend.client.request_json("GET", self._tb("/git/diff"), query={"path": path, "base": base})
        return res.get("diff", "") if isinstance(res, dict) else str(res)


class _DaytonaSandboxProcess(SandboxProcess):
    def __init__(self, backend: "DaytonaApiBackend", sandbox_id: str):
        self.backend = backend
        self.sandbox_id = sandbox_id

    def _tb(self, path: str) -> str:
        return self.backend._toolbox_url(self.sandbox_id, path)

    def exec(
        self,
        command: str,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = 120,
    ) -> ExecResult:
        return self.backend.exec(self.sandbox_id, command, timeout=timeout, workdir=cwd, env=env)

    def create_session(self, session_id: str) -> Dict[str, Any]:
        return self.backend.client.request_json("POST", self._tb("/process/session"), payload={"sessionId": session_id})

    def exec_async(
        self,
        session_id: str,
        command: str,
        run_async: bool = False,
        cwd: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.backend.client.request_json(
            "POST", self._tb(f"/process/session/{session_id}/exec"),
            payload={"command": command, "runAsync": run_async, "cwd": cwd},
        )

    def logs(self, session_id: str, cmd_id: Optional[str] = None) -> str:
        path = f"/process/session/{session_id}/command/{cmd_id}/logs" if cmd_id else f"/process/session/{session_id}/logs"
        res = self.backend.client.request_json("GET", self._tb(path))
        return res.get("logs", res.get("output", "")) if isinstance(res, dict) else str(res)

    def send_input(self, session_id: str, cmd_id: str, data: str) -> None:
        self.backend.client.request_json(
            "POST", self._tb(f"/process/session/{session_id}/command/{cmd_id}/input"), payload={"data": data}
        )

    def list_sessions(self) -> List[Dict[str, Any]]:
        res = self.backend.client.request_json("GET", self._tb("/process/session"))
        return res if isinstance(res, list) else list(res.get("sessions") or [])

    def get_session(self, session_id: str) -> Dict[str, Any]:
        return self.backend.client.request_json("GET", self._tb(f"/process/session/{session_id}"))

    def delete_session(self, session_id: str) -> bool:
        self.backend.client.request_json("DELETE", self._tb(f"/process/session/{session_id}"))
        return True

    def exec_pty(
        self,
        command: str,
        cols: int = 80,
        rows: int = 24,
        timeout: Optional[float] = 30,
    ) -> ExecResult:
        res = self.backend.client.request_json(
            "POST", self._tb("/process/execute"),
            payload={"command": command, "pty": True, "cols": cols, "rows": rows, "timeout": timeout},
            timeout=(timeout or 30) + 10,
        )
        out = res.get("result") or res.get("output") or res.get("stdout") or ""
        return ExecResult(exit_code=res.get("exitCode", 0), stdout=out, output=out)


class _DaytonaCodeInterpreter(CodeInterpreter):
    def __init__(self, backend: "DaytonaApiBackend", sandbox_id: str):
        self.backend = backend
        self.sandbox_id = sandbox_id

    def _tb(self, path: str) -> str:
        return self.backend._toolbox_url(self.sandbox_id, path)

    def create_context(self, cwd: Optional[str] = None, language: str = "python") -> Dict[str, Any]:
        return self.backend.client.request_json(
            "POST", self._tb("/process/interpreter/context"), payload={"cwd": cwd, "language": language}
        )

    def list_contexts(self) -> List[Dict[str, Any]]:
        res = self.backend.client.request_json("GET", self._tb("/process/interpreter/context"))
        return res if isinstance(res, list) else list(res.get("contexts") or [])

    def delete_context(self, context_id: str) -> bool:
        self.backend.client.request_json("DELETE", self._tb(f"/process/interpreter/context/{context_id}"))
        return True

    def run_code(
        self,
        code: str,
        language: str = "python",
        context_id: Optional[str] = None,
        timeout: float = 30,
        env: Optional[Dict[str, str]] = None,
    ) -> ExecResult:
        res = self.backend.client.request_json(
            "POST", self._tb("/process/code-run"),
            payload={"code": code, "language": language, "contextId": context_id, "timeout": timeout, "env": env or {}},
            timeout=timeout + 10,
        )
        stdout = res.get("stdout", "")
        stderr = res.get("stderr", "")
        out = res.get("result") or res.get("output") or (stdout + stderr)
        return ExecResult(
            exit_code=res.get("exitCode", 0),
            stdout=stdout,
            stderr=stderr,
            output=out,
            artifacts=res.get("artifacts"),
        )


class _DaytonaLSP(SandboxLSP):
    """Remote Daytona Toolbox LSP proxy."""

    def __init__(self, backend: "DaytonaApiBackend", sandbox_id: str, language_id: str, path_to_project: str):
        self.backend = backend
        self.sandbox_id = sandbox_id
        self.language_id = language_id
        self.workdir = path_to_project
        self.notifications = []
        self._initialized = False

    def _tb(self, path: str) -> str:
        return self.backend._toolbox_url(self.sandbox_id, path)

    def start(self, initialize: bool = True) -> "_DaytonaLSP":
        self.backend.client.request_json(
            "POST", self._tb("/lsp/start"),
            payload={"languageId": self.language_id, "pathToProject": self.workdir},
        )
        self._initialized = True
        return self

    def stop(self) -> None:
        self.backend.client.request_json(
            "POST", self._tb("/lsp/stop"),
            payload={"languageId": self.language_id, "pathToProject": self.workdir},
        )
        self._initialized = False

    def did_open(self, path: str, language_id: Optional[str] = None, text: str = "") -> None:
        self.backend.client.request_json(
            "POST", self._tb("/lsp/did-open"),
            payload={"languageId": language_id or self.language_id, "pathToProject": self.workdir, "uri": path, "text": text},
        )

    def did_close(self, path: str) -> None:
        self.backend.client.request_json(
            "POST", self._tb("/lsp/did-close"),
            payload={"languageId": self.language_id, "pathToProject": self.workdir, "uri": path},
        )

    def document_symbols(self, path: str) -> Any:
        return self.backend.client.request_json(
            "GET", self._tb("/lsp/document-symbols"),
            query={"languageId": self.language_id, "pathToProject": self.workdir, "uri": path},
        )

    def workspace_symbols(self, query: str) -> Any:
        return self.backend.client.request_json(
            "GET", self._tb("/lsp/workspace-symbols"),
            query={"languageId": self.language_id, "pathToProject": self.workdir, "query": query},
        )

    def completions(self, path: str, line: int, character: int) -> Any:
        return self.backend.client.request_json(
            "POST", self._tb("/lsp/completions"),
            payload={"languageId": self.language_id, "pathToProject": self.workdir, "uri": path,
                     "position": {"line": line, "character": character}},
        )


class DaytonaApiBackend(SandboxBackend):
    """Daytona REST + Toolbox backend (optional lazy ``daytona`` SDK, pure-stdlib urllib fallback)."""

    name = "daytona"

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_url: Optional[str] = None,
        target: Optional[str] = None,
        organization_id: Optional[str] = None,
        use_sdk: Optional[bool] = None,
    ):
        self.api_key = api_key or os.environ.get("DAYTONA_API_KEY") or os.environ.get("DAYTONA_JWT_TOKEN") or ""
        self.api_url = (api_url or os.environ.get("DAYTONA_API_URL") or "https://app.daytona.io/api").rstrip("/")
        self.target = target or os.environ.get("DAYTONA_TARGET")
        self.organization_id = organization_id or os.environ.get("DAYTONA_ORGANIZATION_ID")
        self.client = DaytonaHttpClient(self.api_url, self.api_key, self.organization_id)
        self._toolbox_urls: Dict[str, str] = {}
        self._sdk = None
        if use_sdk is True or (use_sdk is None and importlib.util.find_spec("daytona") is not None):
            try:
                daytona_mod = importlib.import_module("daytona")
                cfg_cls = getattr(daytona_mod, "DaytonaConfig", None)
                client_cls = getattr(daytona_mod, "Daytona", None)
                if client_cls is not None:
                    cfg = cfg_cls(api_key=self.api_key, api_url=self.api_url, target=self.target) if cfg_cls else None
                    self._sdk = client_cls(cfg) if cfg is not None else client_cls()
            except Exception:
                self._sdk = None

    def _toolbox_url(self, sandbox_id: str, suffix: str) -> str:
        base = self._toolbox_urls.get(sandbox_id)
        if not base:
            info = self.get(sandbox_id)
            base = info.toolbox_url if info and info.toolbox_url else f"{self.api_url}/toolbox/{sandbox_id}"
            self._toolbox_urls[sandbox_id] = base.rstrip("/")
        return f"{base.rstrip('/')}{suffix}"

    def _to_info(self, raw: Dict[str, Any]) -> SandboxInfo:
        sid = str(raw.get("id") or "")
        tb = raw.get("toolboxUrl") or raw.get("daemonUrl")
        if sid and tb:
            self._toolbox_urls[sid] = str(tb).rstrip("/")
        res = {}
        for k in ("cpu", "memory", "disk", "gpu"):
            if raw.get(k) is not None:
                res[k] = raw[k]
        if isinstance(raw.get("resources"), dict):
            res.update(raw["resources"])
        return SandboxInfo(
            id=sid,
            name=str(raw.get("name") or sid),
            backend=self.name,
            image=str(raw.get("image") or raw.get("snapshot") or ""),
            state=str(raw.get("state") or "unknown").lower(),
            workdir=str(raw.get("workdir") or "/workspace"),
            labels=dict(raw.get("labels") or {}),
            env=dict(raw.get("env") or {}),
            resources=res,
            auto_stop_interval=raw.get("autoStopInterval"),
            auto_archive_interval=raw.get("autoArchiveInterval"),
            auto_delete_interval=raw.get("autoDeleteInterval"),
            toolbox_url=tb,
            target=raw.get("target") or self.target,
            metadata=dict(raw),
        )

    def create(self, config: Optional[Dict[str, Any]] = None) -> SandboxInfo:
        cfg = dict(config or {})
        img = cfg.get("image")
        payload: Dict[str, Any] = {
            "name": cfg.get("name"),
            "target": cfg.get("target") or self.target,
            "env": cfg.get("env") or {},
            "labels": cfg.get("labels") or {},
            "autoStopInterval": cfg.get("auto_stop_interval"),
            "autoArchiveInterval": cfg.get("auto_archive_interval"),
            "autoDeleteInterval": cfg.get("auto_delete_interval"),
            "public": bool(cfg.get("public", False)),
        }
        if isinstance(img, Image):
            payload["buildInfo"] = {"dockerfileContent": img.to_dockerfile()}
        elif img:
            payload["image"] = str(img)
        if cfg.get("snapshot"):
            payload["snapshot"] = str(cfg["snapshot"])
        res = _normalize_resources(cfg.get("resources") or cfg)
        for k in ("cpu", "memory", "disk", "gpu"):
            if res.get(k) is not None:
                payload[k] = res[k]
        if cfg.get("volumes"):
            payload["volumes"] = [v.to_dict() if isinstance(v, VolumeMount) else v for v in cfg["volumes"]]
        net = cfg.get("network_policy") or cfg.get("network")
        if isinstance(net, NetworkPolicy):
            payload["networkBlockAll"] = net.block_all
            if net.domain_allow_list or net.cidr_allow_list:
                payload["networkAllowList"] = ",".join(net.cidr_allow_list + net.domain_allow_list)
        elif isinstance(net, dict):
            payload["networkBlockAll"] = bool(net.get("block_all", True))
        raw = self.client.request_json("POST", "/sandbox", payload={k: v for k, v in payload.items() if v is not None})
        return self._to_info(raw)

    def get(self, sandbox_id: str) -> Optional[SandboxInfo]:
        try:
            raw = self.client.request_json("GET", f"/sandbox/{sandbox_id}")
        except SandboxError as exc:
            if "(404)" in str(exc):
                return None
            raise
        return self._to_info(raw) if raw and raw.get("id") else None

    def start(self, sandbox_id: str) -> SandboxInfo:
        raw = self.client.request_json("POST", f"/sandbox/{sandbox_id}/start")
        return self._to_info(raw) if raw.get("id") else self._require(sandbox_id)

    def stop(self, sandbox_id: str) -> SandboxInfo:
        raw = self.client.request_json("POST", f"/sandbox/{sandbox_id}/stop")
        return self._to_info(raw) if raw.get("id") else self._require(sandbox_id)

    def pause(self, sandbox_id: str) -> SandboxInfo:
        raw = self.client.request_json("POST", f"/sandbox/{sandbox_id}/pause")
        return self._to_info(raw) if raw.get("id") else self._require(sandbox_id)

    def unpause(self, sandbox_id: str) -> SandboxInfo:
        raw = self.client.request_json("POST", f"/sandbox/{sandbox_id}/unpause")
        return self._to_info(raw) if raw.get("id") else self._require(sandbox_id)

    def archive(self, sandbox_id: str) -> SandboxInfo:
        raw = self.client.request_json("POST", f"/sandbox/{sandbox_id}/archive")
        return self._to_info(raw) if raw.get("id") else self._require(sandbox_id)

    def recover(self, sandbox_id: str) -> SandboxInfo:
        raw = self.client.request_json("POST", f"/sandbox/{sandbox_id}/recover")
        return self._to_info(raw) if raw.get("id") else self._require(sandbox_id)

    def fork(
        self,
        sandbox_id: str,
        new_name: Optional[str] = None,
        labels: Optional[Dict[str, str]] = None,
    ) -> SandboxInfo:
        raw = self.client.request_json(
            "POST", f"/sandbox/{sandbox_id}/fork", payload={"name": new_name, "labels": labels or {}}
        )
        return self._to_info(raw)

    def delete(self, sandbox_id: str, force: bool = True) -> bool:
        self.client.request_json("DELETE", f"/sandbox/{sandbox_id}", query={"force": str(force).lower()})
        self._toolbox_urls.pop(sandbox_id, None)
        return True

    def list(
        self,
        states: Optional[Sequence[str]] = None,
        labels: Optional[Dict[str, str]] = None,
    ) -> List[SandboxInfo]:
        query: Dict[str, Any] = {}
        if states:
            query["states"] = ",".join(states)
        if labels:
            query["labels"] = json.dumps(labels)
        raw = self.client.request_json("GET", "/sandbox", query=query)
        items = raw if isinstance(raw, list) else (raw.get("items") or raw.get("sandboxes") or [])
        return [self._to_info(it) for it in items]

    def resize(self, sandbox_id: str, resources: Dict[str, Any]) -> SandboxInfo:
        norm = _normalize_resources(resources)
        raw = self.client.request_json("POST", f"/sandbox/{sandbox_id}/resize", payload=norm)
        return self._to_info(raw) if raw.get("id") else self._require(sandbox_id)

    def exec(
        self,
        sandbox_id: str,
        command: str,
        timeout: Optional[float] = 120,
        workdir: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> ExecResult:
        res = self.client.request_json(
            "POST",
            self._toolbox_url(sandbox_id, "/process/execute"),
            payload={"command": command, "cwd": workdir, "timeout": timeout, "env": env or {}},
            timeout=(timeout or 120) + 10,
        )
        out = res.get("result") if res.get("result") is not None else (res.get("output") or res.get("stdout") or "")
        return ExecResult(
            exit_code=res.get("exitCode", res.get("exit_code", 0)),
            stdout=res.get("stdout", out),
            stderr=res.get("stderr", ""),
            output=str(out),
        )

    def refresh_activity(self, sandbox_id: str) -> Optional[SandboxInfo]:
        self.client.request_json("POST", f"/sandbox/{sandbox_id}/refresh-activity")
        return self.get(sandbox_id)

    def enforce_auto_policies(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        # Daytona control plane enforces auto-stop/archive/delete server-side.
        return []

    def get_preview_link(self, sandbox_id: str, port: int) -> Dict[str, Any]:
        return self.client.request_json("GET", f"/sandbox/{sandbox_id}/ports/{int(port)}/preview-url")

    def create_signed_preview_url(self, sandbox_id: str, port: int, expires_in_seconds: int = 3600) -> Dict[str, Any]:
        return self.client.request_json(
            "GET",
            f"/sandbox/{sandbox_id}/ports/{int(port)}/signed-preview-url",
            query={"expiresInSeconds": int(expires_in_seconds)},
        )

    def expire_signed_preview_url(self, sandbox_id: str, port: int, token: str) -> Dict[str, Any]:
        return self.client.request_json(
            "POST", f"/sandbox/{sandbox_id}/ports/{int(port)}/signed-preview-url/{token}/expire"
        )

    def create_ssh_access(self, sandbox_id: str, expires_in_minutes: int = 60) -> Dict[str, Any]:
        return self.client.request_json(
            "POST", f"/sandbox/{sandbox_id}/ssh-access", payload={"expiresInMinutes": int(expires_in_minutes)}
        )

    def revoke_ssh_access(self, sandbox_id: str, token: Optional[str] = None) -> Dict[str, Any]:
        return self.client.request_json(
            "DELETE", f"/sandbox/{sandbox_id}/ssh-access", query={"token": token} if token else None
        )

    def list_snapshots(self) -> List[Dict[str, Any]]:
        res = self.client.request_json("GET", "/snapshots")
        return res if isinstance(res, list) else list(res.get("items") or res.get("snapshots") or [])

    def create_snapshot(self, name: str, image: Union[str, Image], **resources: Any) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"name": name, **{k: v for k, v in resources.items() if v is not None}}
        if isinstance(image, Image):
            payload["buildInfo"] = {"dockerfileContent": image.to_dockerfile()}
        else:
            payload["imageName"] = str(image)
        return self.client.request_json("POST", "/snapshots", payload=payload)

    def delete_snapshot(self, snapshot_id: str) -> bool:
        self.client.request_json("DELETE", f"/snapshots/{snapshot_id}")
        return True

    def list_volumes(self) -> List[Dict[str, Any]]:
        res = self.client.request_json("GET", "/volumes")
        return res if isinstance(res, list) else list(res.get("items") or res.get("volumes") or [])

    def create_volume(self, name: str) -> Dict[str, Any]:
        return self.client.request_json("POST", "/volumes", payload={"name": name})

    def delete_volume(self, volume_id: str) -> bool:
        self.client.request_json("DELETE", f"/volumes/{volume_id}")
        return True

    def fs(self, sandbox_id: str) -> SandboxFS:
        return _DaytonaSandboxFS(self, sandbox_id)

    def git(self, sandbox_id: str) -> SandboxGit:
        return _DaytonaSandboxGit(self, sandbox_id)

    def process(self, sandbox_id: str) -> SandboxProcess:
        return _DaytonaSandboxProcess(self, sandbox_id)

    def code_interpreter(self, sandbox_id: str) -> CodeInterpreter:
        return _DaytonaCodeInterpreter(self, sandbox_id)

    def lsp(
        self,
        sandbox_id: str,
        language_id: str = "python",
        path_to_project: Optional[str] = None,
        command: Optional[List[str]] = None,
    ) -> SandboxLSP:
        return _DaytonaLSP(self, sandbox_id, language_id, path_to_project or "/workspace")  # type: ignore[return-value]


def create_backend(
    backend_name: str,
    agent_dir: Union[str, Path],
    cwd: Optional[str] = None,
    opt: Optional[Dict[str, Any]] = None,
    runtime_getter: Optional[Callable[[], Optional[List[str]]]] = None,
) -> SandboxBackend:
    kind = (backend_name or "local").strip().lower()
    cfg = opt or {}
    if kind == "local":
        return LocalContainerBackend(agent_dir=agent_dir, runtime_getter=runtime_getter)
    if kind == "worktree":
        return WorktreeBackend(agent_dir=agent_dir, repo_dir=cwd)
    if kind == "daytona":
        return DaytonaApiBackend(
            api_key=cfg.get("api_key"),
            api_url=cfg.get("api_url"),
            target=cfg.get("target"),
            organization_id=cfg.get("organization_id"),
            use_sdk=cfg.get("use_sdk"),
        )
    raise SandboxError(f"Unknown sandbox backend: {backend_name!r}")
