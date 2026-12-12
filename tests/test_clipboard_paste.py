"""Clipboard paste in the Pi TUI: Ctrl+V / /paste for text, images (incl. screenshot bitmaps) and copied files."""
import base64
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.pi.tui import clipboard
from src.pi.tui.app import InteractiveApp
from src.pi.tui.editor import Editor
from src.pi.tui.term import parse_keys


def _pixels(png):
    w, h, _, ct = struct.unpack(">IIBB", png[16:26])
    i, idat = 8, b""
    while i < len(png):
        ln = struct.unpack(">I", png[i:i + 4])[0]
        if png[i + 4:i + 8] == b"IDAT":
            idat += png[i + 8:i + 8 + ln]
        i += 12 + ln
    raw, stride = zlib.decompress(idat), w * (4 if ct == 6 else 3) + 1
    return [raw[y * stride + 1:(y + 1) * stride] for y in range(h)]


class ClipboardTests(unittest.TestCase):
    def test_dib_24bit_bottom_up_to_png(self):
        stride = 12
        hdr = struct.pack("<IiiHHIIiiII", 40, 3, 2, 1, 24, 0, 0, 0, 0, 0, 0)
        png = clipboard.dib_to_png(hdr + (b"\xff\x00\x00" * 3).ljust(stride, b"\0") + (b"\x00\x00\xff" * 3).ljust(stride, b"\0"))
        assert png.startswith(b"\x89PNG")
        assert _pixels(png) == [b"\xff\x00\x00" * 3, b"\x00\x00\xff" * 3]  # top row red, bottom row blue


    def test_dib_32bit_bitfields_zero_alpha_is_opaque_rgb(self):
        hdr = struct.pack("<IiiHHIIiiII", 40, 2, -1, 1, 32, 3, 0, 0, 0, 0, 0) + struct.pack("<III", 0xFF0000, 0xFF00, 0xFF)
        assert _pixels(clipboard.dib_to_png(hdr + b"\x10\x20\x30\x00" * 2)) == [b"\x30\x20\x10" * 2]


    def test_dib_unsupported_returns_none(self):
        assert clipboard.dib_to_png(b"") is None
        assert clipboard.dib_to_png(struct.pack("<IiiHHIIiiII", 40, 1, 1, 1, 8, 0, 0, 0, 0, 0, 0) + b"\0" * 8) is None


    def test_multiline_burst_without_bracketed_paste_is_one_paste(self):
        keys = parse_keys("first\r\nsecond\r\n")
        assert [k.name for k in keys] == ["paste"] and keys[0].text == "first\nsecond\n"
        assert [k.name for k in parse_keys("x\r")] == ["x", "enter"]
        assert [k.name for k in parse_keys("\x1b[200~a\r\nb\x1b[201~")] == ["paste"]


class _App:
    paste_clipboard = InteractiveApp.paste_clipboard
    _apply_clip = InteractiveApp._apply_clip
    _add_clip_image = InteractiveApp._add_clip_image
    take_clip_images = InteractiveApp.take_clip_images

    def __init__(self):
        self.editor, self.notes, self.dirty = Editor(), [], False

    def notify(self, text, level="info"):
        self.notes.append((level, text))

    def update_completions(self):
        pass


class PasteIntoEditorTests(unittest.TestCase):
    def test_apply_text_image_and_files(self):
        tmp_path = Path(tempfile.mkdtemp())
        app = _App()
        app._apply_clip(("text", "a\r\nb"))
        assert app.editor.text == "a\nb"
        app.editor.set_text("")
        app._apply_clip(("image", b"\x89PNGfake"))
        pic = tmp_path / "shot.jpg"
        pic.write_bytes(b"jpegbytes")
        app._apply_clip(("files", [str(pic), "C:/some dir/notes.txt"]))
        assert app.editor.text == '[image #1] [image #2] "C:/some dir/notes.txt" '
        imgs = app.take_clip_images("look at [image #2] only")
        assert imgs == [{"type": "image", "data": base64.b64encode(b"jpegbytes").decode(), "mimeType": "image/jpeg"}]
        assert app.take_clip_images("[image #1]") == []  # pending pastes are cleared after a send

    def test_apply_empty_clipboard_warns(self):
        app = _App()
        app._apply_clip(None)
        assert app.notes and app.notes[0][0] == "warning"


if __name__ == "__main__":
    unittest.main()
