"""Inline images in the transcript (Pi's `terminal.showImages` / `terminal.images`).

Blocks reserve rows for an image and put a zero-width APC marker `\\x1b_omniimg:<id>\\x1b\\\\` on the first row.
After a frame is painted the app finds the markers and draws the images there with the kitty graphics protocol
(kitty, Ghostty, WezTerm), iTerm2's inline images (iTerm2, WezTerm, VS Code), or Sixel (xterm, mlterm, foot,
contour, mintty). Other terminals show a text placeholder.
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import re
from typing import Any, Dict, List, Optional, Tuple

MARKER_RE = re.compile(r"\x1b_omniimg:(\d+)\x1b\\")

_CELL_DIMENSIONS: Tuple[int, int] = (9, 18)


def set_cell_dimensions(width_px: int, height_px: int) -> Tuple[int, int]:
    """Configure terminal cell pixel dimensions used to map image pixels to terminal rows/columns."""
    global _CELL_DIMENSIONS
    w = max(1, int(width_px))
    h = max(1, int(height_px))
    _CELL_DIMENSIONS = (w, h)
    return _CELL_DIMENSIONS


def get_cell_dimensions() -> Tuple[int, int]:
    """Return the configured terminal cell `(width_px, height_px)`."""
    return _CELL_DIMENSIONS


def detect_protocol(settings_getter=None) -> Optional[str]:
    def get(k, d=None):
        try:
            return settings_getter(k, d) if settings_getter else d
        except Exception:
            return d
    if get("terminal.showImages", True) is False:
        return None
    forced = os.environ.get("OMNI_IMAGES") or get("terminal.images", "auto")
    if forced in ("kitty", "iterm2", "sixel"):
        return forced
    if forced in ("none", "off", False):
        return None
    term = os.environ.get("TERM", "")
    prog = os.environ.get("TERM_PROGRAM", "")
    if os.environ.get("KITTY_WINDOW_ID") or "kitty" in term or prog.lower() in ("ghostty",) or os.environ.get("GHOSTTY_RESOURCES_DIR"):
        return "kitty"
    if prog in ("iTerm.app", "WezTerm", "vscode") or os.environ.get("LC_TERMINAL") == "iTerm2" or os.environ.get("WEZTERM_EXECUTABLE"):
        return "iterm2"
    if (
        "sixel" in term.lower()
        or term.lower() in ("vt340", "vt382", "yaft-256color")
        or prog.lower() in ("mlterm", "foot", "contour", "mintty", "yaft")
        or os.environ.get("XTERM_VERSION")
        or os.environ.get("MLTERM")
    ):
        return "sixel"
    return None


class ImageStore:
    def __init__(self) -> None:
        self.by_key: Dict[str, int] = {}
        self.items: Dict[int, Dict[str, Any]] = {}
        self.sent: set = set()                       # kitty: ids transmitted
        self.placed: Dict[int, Tuple[int, int]] = {}  # id -> (row, col) currently on screen

    def register(self, data: str, mime: str) -> int:
        key = hashlib.sha1((mime + data[:4096] + str(len(data))).encode()).hexdigest()
        if key in self.by_key:
            return self.by_key[key]
        iid = len(self.items) + 1
        self.by_key[key] = iid
        self.items[iid] = {"data": data, "mime": mime, "size": _size(data)}
        return iid

    def cells(self, iid: int, max_cols: int, max_rows: int = 18) -> Tuple[int, int]:
        w, h = self.items[iid]["size"] or (400, 300)
        cw, ch = get_cell_dimensions()
        cols = max(4, min(max_cols, w // cw or 4))
        rows = max(1, min(max_rows, round(h / w * cols * (cw / ch))))
        return cols, rows


def _size(data: str) -> Optional[Tuple[int, int]]:
    try:
        from ..images import image_size
        return image_size(base64.b64decode(data[:65536] + "=" * (-len(data[:65536]) % 4)))
    except Exception:
        return None


def block_lines(store: ImageStore, protocol: Optional[str], data: str, mime: str, cols: int, label_style: str = "") -> List[str]:
    """Rows reserved for one image (or a one-line placeholder when images are not drawn)."""
    if not protocol:
        size = _size(data)
        dims = f" {size[0]}x{size[1]}" if size else ""
        return [label_style + f"[image {mime}{dims}]" + "\x1b[0m"]
    iid = store.register(data, mime)
    c, r = store.cells(iid, cols)
    store.items[iid]["cells"] = (c, r)
    return [f"\x1b_omniimg:{iid}\x1b\\"] + [""] * (r - 1)


def _png(data: str, mime: str) -> Optional[str]:
    if mime == "image/png":
        return data
    try:
        from PIL import Image  # type: ignore
        im = Image.open(io.BytesIO(base64.b64decode(data)))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


def _decode_rgba(data: str, mime: str) -> Optional[Tuple[int, int, bytes]]:
    raw = base64.b64decode(data + "=" * (-len(data) % 4))
    if mime == "image/png":
        try:
            from ..images import _decode_png
            dec = _decode_png(raw)
            if dec is not None:
                w, h, rows = dec
                return w, h, b"".join(bytes(r) for r in rows)
        except Exception:
            pass
    try:
        from PIL import Image  # type: ignore
        im = Image.open(io.BytesIO(raw)).convert("RGBA")
        return im.width, im.height, im.tobytes()
    except Exception:
        return None


def _median_cut_palette(colors: List[Tuple[int, int, int]], max_colors: int) -> List[Tuple[int, int, int]]:
    buckets: List[List[Tuple[int, int, int]]] = [colors]
    while len(buckets) < max_colors:
        # split the largest non-uniform bucket along its widest RGB channel
        buckets.sort(key=lambda b: len(b), reverse=True)
        chosen_idx = next((i for i, b in enumerate(buckets) if len(b) > 1), None)
        if chosen_idx is None:
            break
        bucket = buckets.pop(chosen_idx)
        ranges = [max(c[ch] for c in bucket) - min(c[ch] for c in bucket) for ch in range(3)]
        axis = ranges.index(max(ranges))
        if ranges[axis] == 0:
            buckets.append(bucket)
            break
        bucket.sort(key=lambda c: c[axis])
        mid = len(bucket) // 2
        buckets.append(bucket[:mid])
        buckets.append(bucket[mid:])
    palette: List[Tuple[int, int, int]] = []
    for b in buckets:
        n = len(b)
        palette.append((sum(c[0] for c in b) // n, sum(c[1] for c in b) // n, sum(c[2] for c in b) // n))
    return palette


def _rle_sixel(values: List[int]) -> str:
    if not values:
        return ""
    out: List[str] = []
    n = len(values)
    i = 0
    while i < n:
        v = values[i]
        j = i + 1
        while j < n and values[j] == v:
            j += 1
        run = j - i
        ch = chr(63 + v)
        if run >= 4:
            out.append(f"!{run}{ch}")
        else:
            out.append(ch * run)
        i = j
    return "".join(out)


def encode_sixel(
    pixels: bytes,
    width: int,
    height: int,
    *,
    max_colors: int = 64,
    background: Tuple[int, int, int] = (0, 0, 0),
) -> str:
    """Pure-Python Sixel encoder accepting raw RGB or RGBA bytes, returning DCS `\\x1bPq...\\x1b\\\\`."""
    w, h = int(width), int(height)
    if w <= 0 or h <= 0:
        raise ValueError("width and height must be positive")
    n_px = w * h
    if len(pixels) == n_px * 3:
        stride = 3
    elif len(pixels) == n_px * 4:
        stride = 4
    else:
        raise ValueError(f"expected {n_px * 3} (RGB) or {n_px * 4} (RGBA) bytes, got {len(pixels)}")

    max_c = max(2, min(int(max_colors), 256))
    bg_r, bg_g, bg_b = background
    rgb_grid: List[Optional[Tuple[int, int, int]]] = [None] * n_px
    unique: set[Tuple[int, int, int]] = set()
    mv = memoryview(pixels)
    for idx in range(n_px):
        off = idx * stride
        r, g, b = mv[off], mv[off + 1], mv[off + 2]
        if stride == 4:
            a = mv[off + 3]
            if a == 0:
                continue
            if a < 255:
                inv = 255 - a
                r = (r * a + bg_r * inv) // 255
                g = (g * a + bg_g * inv) // 255
                b = (b * a + bg_b * inv) // 255
        c = (r, g, b)
        rgb_grid[idx] = c
        unique.add(c)

    if not unique:
        return f'\x1bPq"1;1;{w};{h}#0;2;0;0;0\x1b\\'

    if len(unique) <= max_c:
        palette = sorted(unique)
    else:
        palette = _median_cut_palette(list(unique), max_c)

    color_map: Dict[Tuple[int, int, int], int] = {c: i for i, c in enumerate(palette)}
    indexed: List[int] = [-1] * n_px
    for idx, c in enumerate(rgb_grid):
        if c is None:
            continue
        pi = color_map.get(c)
        if pi is None:
            r, g, b = c
            best_i = 0
            best_d = 1 << 30
            for i, (pr, pg, pb) in enumerate(palette):
                d = (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2
                if d < best_d:
                    best_d = d
                    best_i = i
            pi = color_map[c] = best_i
        indexed[idx] = pi

    pal_seq = "".join(
        f"#{i};2;{round(r * 100 / 255)};{round(g * 100 / 255)};{round(b * 100 / 255)}"
        for i, (r, g, b) in enumerate(palette)
    )

    bands: List[str] = []
    for y0 in range(0, h, 6):
        band_rows = min(6, h - y0)
        present: Dict[int, List[int]] = {}
        for row in range(band_rows):
            bit = 1 << row
            base = (y0 + row) * w
            for x in range(w):
                ci = indexed[base + x]
                if ci >= 0:
                    arr = present.get(ci)
                    if arr is None:
                        arr = present[ci] = [0] * w
                    arr[x] |= bit
        if not present:
            bands.append("")
            continue
        band_parts = [f"#{ci}{_rle_sixel(arr)}" for ci, arr in sorted(present.items())]
        bands.append("$".join(band_parts))

    return f'\x1bPq"1;1;{w};{h}{pal_seq}' + "-".join(bands) + "\x1b\\"


def render_inline_image(
    data: str,
    mime: str,
    *,
    protocol: Optional[str] = None,
    cols: Optional[int] = None,
    rows: Optional[int] = None,
    max_cols: int = 80,
    max_rows: int = 18,
    settings_getter=None,
) -> str:
    """Render an inline image escape sequence for `kitty`, `iterm2`, or `sixel` (or placeholder when None)."""
    proto = protocol if protocol is not None else detect_protocol(settings_getter)
    size = _size(data)
    if not proto:
        dims = f" {size[0]}x{size[1]}" if size else ""
        return f"[image {mime}{dims}]"
    cw, ch = get_cell_dimensions()
    w0, h0 = size or (400, 300)
    c = cols if cols is not None else max(4, min(max_cols, w0 // cw or 4))
    r = rows if rows is not None else max(1, min(max_rows, round(h0 / w0 * c * (cw / ch))))
    if proto == "kitty":
        png = _png(data, mime)
        if png is None:
            return f"[image {mime}]"
        seq, first = [], True
        for chunk, last in _chunks(png):
            head = f"a=T,f=100,c={c},r={r},C=1,q=2," if first else ""
            seq.append(f"\x1b_G{head}m={0 if last else 1};{chunk}\x1b\\")
            first = False
        return "".join(seq)
    if proto == "iterm2":
        raw_len = len(base64.b64decode(data + "=" * (-len(data) % 4)))
        return f"\x1b]1337;File=inline=1;size={raw_len};width={c};height={r};preserveAspectRatio=1:{data}\x07"
    if proto == "sixel":
        dec = _decode_rgba(data, mime)
        if dec is None:
            return f"[image {mime}]"
        iw, ih, rgba = dec
        return encode_sixel(rgba, iw, ih)
    return f"[image {mime}]"


def _chunks(s: str, n: int = 4096):
    for i in range(0, len(s), n):
        yield s[i:i + n], i + n >= len(s)


def paint(store: ImageStore, protocol: Optional[str], placements: Dict[int, Tuple[int, int]], dirty_rows: set,
          height: int) -> str:
    """Escape sequences that draw `placements` ({id: (row0, col0)}, 0-based screen cells)."""
    if not protocol:
        return ""
    out: List[str] = []
    if protocol == "kitty":
        if placements != store.placed:
            out.append("\x1b_Ga=d,d=a,q=2\x1b\\")  # remove placements (keeps the transmitted images)
            for iid, (row, col) in placements.items():
                it = store.items[iid]
                cols, rows = it.get("cells", (20, 8))
                if row + rows > height:
                    continue
                if iid not in store.sent:
                    png = _png(it["data"], it["mime"])
                    if png is None:
                        continue
                    first = True
                    for chunk, last in _chunks(png):
                        head = f"a=t,f=100,i={iid},q=2," if first else ""
                        out.append(f"\x1b_G{head}m={0 if last else 1};{chunk}\x1b\\")
                        first = False
                    store.sent.add(iid)
                out.append(f"\x1b7\x1b[{row + 1};{col + 1}H\x1b_Ga=p,i={iid},c={cols},r={rows},C=1,q=2\x1b\\\x1b8")
    elif protocol == "sixel":
        for iid, (row, col) in placements.items():
            it = store.items[iid]
            cols, rows = it.get("cells", (20, 8))
            if row + rows > height:
                continue
            if store.placed.get(iid) == (row, col) and not any(r in dirty_rows for r in range(row, row + rows)):
                continue
            seq = render_inline_image(it["data"], it["mime"], protocol="sixel", cols=cols, rows=rows)
            if seq.startswith("\x1bP"):
                out.append(f"\x1b7\x1b[{row + 1};{col + 1}H{seq}\x1b8")
    else:  # iterm2: redraw an image whenever it moved or one of its rows was repainted
        for iid, (row, col) in placements.items():
            it = store.items[iid]
            cols, rows = it.get("cells", (20, 8))
            if row + rows > height:
                continue
            if store.placed.get(iid) == (row, col) and not any(r in dirty_rows for r in range(row, row + rows)):
                continue
            size = len(base64.b64decode(it["data"] + "=" * (-len(it["data"]) % 4)))
            out.append(f"\x1b7\x1b[{row + 1};{col + 1}H\x1b]1337;File=inline=1;size={size};width={cols};height={rows};"
                       f"preserveAspectRatio=1:{it['data']}\x07\x1b8")
    store.placed = dict(placements)
    return "".join(out)


def extract(frame: List[str]) -> Tuple[List[str], Dict[int, Tuple[int, int]]]:
    """Strip markers from a frame; return the clean frame and {id: (row, col)}."""
    from .text import width
    placements: Dict[int, Tuple[int, int]] = {}
    out = []
    for r, line in enumerate(frame):
        m = MARKER_RE.search(line)
        if m:
            placements[int(m.group(1))] = (r, width(line[:m.start()]))
            line = MARKER_RE.sub("", line)
        out.append(line)
    return out, placements
