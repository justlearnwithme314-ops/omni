"""Read the system clipboard: text, an image (returned as PNG bytes), or copied files.

Windows uses the Win32 API through ctypes (no extra packages); a bitmap-only clipboard (screenshots, Snipping Tool)
is converted to PNG here. macOS / Linux use pbpaste/pngpaste, wl-paste or xclip when present.
"""
from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import time
import zlib
from typing import List, Optional, Tuple, Union

Clip = Tuple[str, Union[str, bytes, List[str]]]  # ("text", str) | ("image", png bytes) | ("files", [paths])

IMAGE_EXTS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}


def read() -> Optional[Clip]:
    """What the clipboard holds: copied files, else text, else an image (Excel/Word copies carry both; text wins). None when empty or unreadable."""
    if sys.platform == "win32":
        return _read_windows()
    if sys.platform == "darwin":
        return _read_macos()
    return _read_linux()


# --------------------------------------------------------------------------------------------- PNG encoding
def png_encode(width: int, height: int, rows: List[bytes], alpha: bool) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + r for r in rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6 if alpha else 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def dib_to_png(dib: bytes) -> Optional[bytes]:
    """CF_DIB / CF_DIBV5 (BITMAPINFOHEADER + pixels), 24 or 32 bits per pixel, to PNG."""
    if len(dib) < 40:
        return None
    hsize, width, height, _planes, bpp, comp = struct.unpack_from("<IiiHHI", dib, 0)
    if bpp not in (24, 32) or comp not in (0, 3) or width <= 0 or height == 0:
        return None
    offset = hsize + (12 if comp == 3 and hsize == 40 else 0)  # BI_BITFIELDS: three masks after a v1 header
    bottom_up = height > 0
    height = abs(height)
    stride = ((width * bpp + 31) // 32) * 4
    if len(dib) < offset + stride * height:
        return None
    step = bpp // 8
    alpha = bpp == 32 and any(dib[offset + 3:offset + stride * height:4])  # 32-bit DIBs often leave alpha at 0
    rows = []
    for y in range(height):
        start = offset + stride * ((height - 1 - y) if bottom_up else y)
        src = dib[start:start + width * step]
        if alpha:
            out = bytearray(src)
            out[0::4], out[2::4] = src[2::4], src[0::4]  # BGRA -> RGBA
        else:
            out = bytearray(width * 3)
            out[0::3], out[1::3], out[2::3] = src[2::step], src[1::step], src[0::step]  # BGR(A) -> RGB
        rows.append(bytes(out))
    return png_encode(width, height, rows, alpha)


# ------------------------------------------------------------------------------------------------- Windows
def _read_windows() -> Optional[Clip]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    shell32.DragQueryFileW.restype = wintypes.UINT

    CF_UNICODETEXT, CF_DIB, CF_HDROP, CF_DIBV5 = 13, 8, 15, 17

    def global_bytes(fmt: int) -> Optional[bytes]:
        h = user32.GetClipboardData(fmt)
        if not h:
            return None
        p = kernel32.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.string_at(p, kernel32.GlobalSize(h))
        finally:
            kernel32.GlobalUnlock(h)

    for _ in range(10):  # another program may hold the clipboard for a moment
        if user32.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        return None
    try:
        if user32.IsClipboardFormatAvailable(CF_HDROP):
            h = user32.GetClipboardData(CF_HDROP)
            if h:
                count = shell32.DragQueryFileW(h, 0xFFFFFFFF, None, 0)
                files = []
                for i in range(count):
                    size = shell32.DragQueryFileW(h, i, None, 0) + 1
                    buf = ctypes.create_unicode_buffer(size)
                    shell32.DragQueryFileW(h, i, buf, size)
                    files.append(buf.value)
                if files:
                    return ("files", files)
        if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            h = user32.GetClipboardData(CF_UNICODETEXT)
            if h:
                p = kernel32.GlobalLock(h)
                if p:
                    try:
                        text = ctypes.wstring_at(p)
                    finally:
                        kernel32.GlobalUnlock(h)
                    if text:
                        return ("text", text)
        png_fmt = user32.RegisterClipboardFormatW("PNG")
        if png_fmt and user32.IsClipboardFormatAvailable(png_fmt):
            data = global_bytes(png_fmt)
            if data and data.startswith(b"\x89PNG"):
                return ("image", data)
        for fmt in (CF_DIBV5, CF_DIB):
            if user32.IsClipboardFormatAvailable(fmt):
                data = global_bytes(fmt)
                png = dib_to_png(data) if data else None
                if png:
                    return ("image", png)
    finally:
        user32.CloseClipboard()
    return None


# ------------------------------------------------------------------------------------------- macOS / Linux
def _run(cmd: List[str]) -> Optional[bytes]:
    if not shutil.which(cmd[0]):
        return None
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=5)
    except Exception:
        return None
    return r.stdout if r.returncode == 0 and r.stdout else None


def _read_macos() -> Optional[Clip]:
    png = _run(["pngpaste", "-"])
    if png:
        return ("image", png)
    text = _run(["pbpaste"])
    return ("text", text.decode("utf-8", "replace")) if text else None


def _read_linux() -> Optional[Clip]:
    wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
    types = _run(["wl-paste", "--list-types"] if wayland else ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"])
    listed = (types or b"").decode("utf-8", "replace").split()
    if "image/png" in listed:
        png = _run(["wl-paste", "--type", "image/png"] if wayland else ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"])
        if png:
            return ("image", png)
    for cmd in (["wl-paste", "--no-newline"] if wayland else [], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "-b", "-o"]):
        text = _run(cmd) if cmd else None
        if text:
            return ("text", text.decode("utf-8", "replace"))
    return None
