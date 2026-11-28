"""Tests for Oh My Pi syntax-block (`N*`) operations in `src/pi/caps/hashline.py`."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402
from src.pi.caps import hashline as hl  # noqa: E402


class TestHashlineBlocks(CapCase):
    def edit(self, s, patch):
        return self.call(s, "edit", {"input": patch})

    def write_src(self, relpath: str, content: str) -> str:
        p = self.dir / relpath
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return hl.tag_of(content)

    # ---------------------------------------------------------------- Python / indentation
    def test_python_function_replace(self):
        src = (
            "def a():\n"
            "    x = 1\n"
            "\n"
            "    return x\n"
            "\n"
            "def b():\n"
            "    return 2\n"
        )
        tag = self.write_src("app.py", src)
        s = self.session(capabilities=["hashline"])
        r = self.edit(s, f"[app.py#{tag}]\nPUT 1*:\n+def a():\n+    return 42")
        self.assertFalse(r.get("isError"), self.text(r))
        expected = (
            "def a():\n"
            "    return 42\n"
            "\n"
            "def b():\n"
            "    return 2\n"
        )
        self.assertEqual((self.dir / "app.py").read_text(encoding="utf-8"), expected)

    def test_python_multiline_signature_docstring_and_if_else(self):
        src = (
            "def fetch(\n"
            "    table: str,\n"
            "    limit: int = 10,\n"
            ") -> str:\n"
            '    """Query:\n'
            "SELECT *\n"
            "FROM items\n"
            '    """\n'
            "    if limit > 0:\n"
            "        return table\n"
            "    else:\n"
            '        return ""\n'
            "\n"
            "def keep():\n"
            "    return True\n"
        )
        tag = self.write_src("query.py", src)
        s = self.session(capabilities=["hashline"])

        # Replace inner `if ... else` block at line 9 (lines 9..12)
        r = self.edit(s, f"[query.py#{tag}]\nPUT 9*:\n+    return table if limit > 0 else ''")
        self.assertFalse(r.get("isError"), self.text(r))
        mid = (self.dir / "query.py").read_text(encoding="utf-8")
        self.assertIn("    return table if limit > 0 else ''\n\ndef keep():", mid)

        # Replace whole `fetch` function including column-0 triple-quoted lines
        tag2 = hl.tag_of(mid)
        r2 = self.edit(s, f"[query.py#{tag2}]\nPUT 1*:\n+def fetch(table: str) -> str:\n+    return table")
        self.assertFalse(r2.get("isError"), self.text(r2))
        self.assertEqual(
            (self.dir / "query.py").read_text(encoding="utf-8"),
            "def fetch(table: str) -> str:\n    return table\n\ndef keep():\n    return True\n",
        )

    # ---------------------------------------------------------------- JS / brace languages
    def test_js_function_replace_with_braces_in_strings_comments_and_templates(self):
        src = (
            "function format(name) {\n"
            '  const a = "}";\n'
            "  const b = '{{{ not a brace';\n"
            "  const c = `template } with ${ { x: 1 }.x } and {`;\n"
            "  // } comment brace\n"
            "  /* }\n"
            "     { block comment brace\n"
            "  */\n"
            "  const re = /\\}/;\n"
            "  return `${a}${b}${c}${name}`;\n"
            "}\n"
            "\n"
            "function next() {\n"
            "  return 42;\n"
            "}\n"
        )
        tag = self.write_src("fmt.js", src)
        s = self.session(capabilities=["hashline"])
        r = self.edit(s, f"[fmt.js#{tag}]\nPUT 1*:\n+function format(name) {{\n+  return name;\n+}}")
        self.assertFalse(r.get("isError"), self.text(r))
        expected = (
            "function format(name) {\n"
            "  return name;\n"
            "}\n"
            "\n"
            "function next() {\n"
            "  return 42;\n"
            "}\n"
        )
        self.assertEqual((self.dir / "fmt.js").read_text(encoding="utf-8"), expected)

    def test_js_if_else_chain_and_allman_c_function(self):
        js = (
            "function check(x) {\n"
            "  if (x > 0) {\n"
            "    return 1;\n"
            "  } else {\n"
            "    return 0;\n"
            "  }\n"
            "  return -1;\n"
            "}\n"
        )
        tag = self.write_src("check.js", js)
        s = self.session(capabilities=["hashline"])
        r = self.edit(s, f"[check.js#{tag}]\nPUT 2*:\n+  return x > 0 ? 1 : 0;")
        self.assertFalse(r.get("isError"), self.text(r))
        self.assertEqual(
            (self.dir / "check.js").read_text(encoding="utf-8"),
            "function check(x) {\n  return x > 0 ? 1 : 0;\n  return -1;\n}\n",
        )

        c_src = (
            "int add(int a, int b)\n"
            "{\n"
            "    return a + b;\n"
            "}\n"
            "\n"
            "int sub(int a, int b)\n"
            "{\n"
            "    return a - b;\n"
            "}\n"
        )
        ctag = self.write_src("math.c", c_src)
        rc = self.edit(s, f"[math.c#{ctag}]\nPUT 1*:\n+int add(int a, int b) {{ return a + b; }}")
        self.assertFalse(rc.get("isError"), self.text(rc))
        self.assertEqual(
            (self.dir / "math.c").read_text(encoding="utf-8"),
            "int add(int a, int b) { return a + b; }\n\nint sub(int a, int b)\n{\n    return a - b;\n}\n",
        )

    # ---------------------------------------------------------------- Insert after block
    def test_insert_after_block_python_and_js(self):
        py_src = (
            "class Calc:\n"
            "    def add(self, a, b):\n"
            "        return a + b\n"
            "\n"
            "    def mul(self, a, b):\n"
            "        return a * b\n"
        )
        ptag = self.write_src("calc.py", py_src)
        s = self.session(capabilities=["hashline"])
        r = self.edit(s, f"[calc.py#{ptag}]\nPUT >2*:\n+\n+    def sub(self, a, b):\n+        return a - b")
        self.assertFalse(r.get("isError"), self.text(r))
        self.assertEqual(
            (self.dir / "calc.py").read_text(encoding="utf-8"),
            (
                "class Calc:\n"
                "    def add(self, a, b):\n"
                "        return a + b\n"
                "\n"
                "    def sub(self, a, b):\n"
                "        return a - b\n"
                "\n"
                "    def mul(self, a, b):\n"
                "        return a * b\n"
            ),
        )

        js_src = (
            "function run(x) {\n"
            "  if (x) {\n"
            "    log(x);\n"
            "  }\n"
            "  done();\n"
            "}\n"
        )
        jtag = self.write_src("run.js", js_src)
        r2 = self.edit(s, f"[run.js#{jtag}]\nPUT >2*:\n+  afterIf();")
        self.assertFalse(r2.get("isError"), self.text(r2))
        self.assertEqual(
            (self.dir / "run.js").read_text(encoding="utf-8"),
            "function run(x) {\n  if (x) {\n    log(x);\n  }\n  afterIf();\n  done();\n}\n",
        )

    # ---------------------------------------------------------------- CUT & PUT registers
    def test_cut_block_into_register_then_put_over_and_after_block(self):
        src = (
            "def first():\n"
            "    return 1\n"
            "\n"
            "def second():\n"
            "    return 2\n"
            "\n"
            "def third():\n"
            "    return 3\n"
        )
        tag = self.write_src("mods.py", src)
        s = self.session(capabilities=["hashline"])

        # CUT block 1 into @fn, paste over block 7 (`PUT 7* @fn`)
        r = self.edit(s, f"[mods.py#{tag}]\nCUT 1* @fn\nPUT 7* @fn")
        self.assertFalse(r.get("isError"), self.text(r))
        expected = (
            "\n"
            "def second():\n"
            "    return 2\n"
            "\n"
            "def first():\n"
            "    return 1\n"
        )
        self.assertEqual((self.dir / "mods.py").read_text(encoding="utf-8"), expected)

        # Cross-file move: CUT block from a.py into @moved, paste after block in b.py
        a_src = "def helper():\n    return 'ok'\n\ndef keep():\n    return 0\n"
        b_src = "def main():\n    return 1\n"
        atag = self.write_src("a.py", a_src)
        btag = self.write_src("b.py", b_src)
        r2 = self.edit(s, f"[a.py#{atag}]\nCUT 1* @moved\n[b.py#{btag}]\nPUT >1* @moved")
        self.assertFalse(r2.get("isError"), self.text(r2))
        self.assertEqual((self.dir / "a.py").read_text(encoding="utf-8"), "\ndef keep():\n    return 0\n")
        self.assertEqual((self.dir / "b.py").read_text(encoding="utf-8"), "def main():\n    return 1\ndef helper():\n    return 'ok'\n")

        # Anonymous CUT then anonymous gap paste after block (`PUT >1* @`), but block paste `PUT 1* @` rejected
        c_src = "def one():\n    return 1\n\ndef two():\n    return 2\n"
        ctag = self.write_src("c.py", c_src)
        bad = self.edit(s, f"[c.py#{ctag}]\nCUT 1*\nPUT 4* @")
        self.assertTrue(bad.get("isError"))
        self.assertIn("named register", self.text(bad))
        self.assertEqual((self.dir / "c.py").read_text(encoding="utf-8"), c_src)

    # ---------------------------------------------------------------- Decorators / attrs / doc comments
    def test_decorator_attribute_and_doc_comment_handling(self):
        s = self.session(capabilities=["hashline"])

        # Python: stacked + multi-line decorators
        py_src = (
            "# standalone comment\n"
            "@cache\n"
            "@route(\n"
            '    "/items",\n'
            ")\n"
            "def get_items():\n"
            "    return []\n"
            "\n"
            "def other():\n"
            "    return 1\n"
        )
        ptag = self.write_src("views.py", py_src)

        # Standalone `#` comment is NOT part of the block
        r_comment = self.edit(s, f"[views.py#{ptag}]\nPUT 1*:\n+pass")
        self.assertTrue(r_comment.get("isError"))
        self.assertIn(".=", self.text(r_comment))

        # Second decorator (line 3) is NOT the first decorator -> error
        r_second = self.edit(s, f"[views.py#{ptag}]\nPUT 3*:\n+pass")
        self.assertTrue(r_second.get("isError"))
        self.assertIn("first decorator", self.text(r_second))
        self.assertIn(".=", self.text(r_second))

        # First decorator (line 2) replaces both decorators + def, preserving standalone comment & `other`
        r_ok = self.edit(s, f"[views.py#{ptag}]\nPUT 2*:\n+def get_items():\n+    return [1]")
        self.assertFalse(r_ok.get("isError"), self.text(r_ok))
        self.assertEqual(
            (self.dir / "views.py").read_text(encoding="utf-8"),
            "# standalone comment\ndef get_items():\n    return [1]\n\ndef other():\n    return 1\n",
        )

        # TypeScript: JSDoc + decorator directly above function
        ts_src = (
            "/**\n"
            " * Greets user.\n"
            " */\n"
            "@logged\n"
            "export function greet(name: string) {\n"
            "  return `hi ${name}`;\n"
            "}\n"
            "\n"
            "export const x = 1;\n"
        )
        tstag = self.write_src("greet.ts", ts_src)
        # Line 4 (@logged) is preceded directly by JSDoc -> not first prefix
        r_mid = self.edit(s, f"[greet.ts#{tstag}]\nCUT 4*")
        self.assertTrue(r_mid.get("isError"))
        self.assertIn(".=", self.text(r_mid))
        # Line 1 (/**) cuts JSDoc + @logged + function
        r_ts = self.edit(s, f"[greet.ts#{tstag}]\nCUT 1*")
        self.assertFalse(r_ts.get("isError"), self.text(r_ts))
        self.assertEqual((self.dir / "greet.ts").read_text(encoding="utf-8"), "\nexport const x = 1;\n")

        # Rust: doc comment + #[derive] + lifetime + raw string
        rs_src = (
            "/// A named item.\n"
            "#[derive(Debug)]\n"
            "pub struct Item<'a> {\n"
            '    pub name: &\'a str, // r#"} not closer"#\n'
            "}\n"
            "\n"
            "pub fn ok() {}\n"
        )
        rstag = self.write_src("lib.rs", rs_src)
        r_rs = self.edit(s, f"[lib.rs#{rstag}]\nPUT 1*:\n+pub struct Item;\n")
        self.assertFalse(r_rs.get("isError"), self.text(r_rs))
        self.assertEqual((self.dir / "lib.rs").read_text(encoding="utf-8"), "pub struct Item;\n\npub fn ok() {}\n")

    # ---------------------------------------------------------------- Other extensions & fallback
    def test_yaml_json_css_and_unknown_extension_fallback(self):
        s = self.session(capabilities=["hashline"])

        yaml_src = (
            "services:\n"
            "  web:\n"
            "    image: nginx\n"
            "    ports:\n"
            '      - "80:80"\n'
            "  db:\n"
            "    image: postgres\n"
        )
        ytag = self.write_src("compose.yaml", yaml_src)
        ry = self.edit(s, f"[compose.yaml#{ytag}]\nPUT 2*:\n+  web:\n+    image: caddy")
        self.assertFalse(ry.get("isError"), self.text(ry))
        self.assertEqual(
            (self.dir / "compose.yaml").read_text(encoding="utf-8"),
            "services:\n  web:\n    image: caddy\n  db:\n    image: postgres\n",
        )

        json_src = '{\n  "a": {\n    "x": 1,\n    "y": 2\n  },\n  "b": 3\n}\n'
        jtag = self.write_src("cfg.json", json_src)
        rj = self.edit(s, f'[cfg.json#{jtag}]\nPUT 2*:\n+  "a": {{}},')
        self.assertFalse(rj.get("isError"), self.text(rj))
        self.assertEqual((self.dir / "cfg.json").read_text(encoding="utf-8"), '{\n  "a": {},\n  "b": 3\n}\n')

        css_src = (
            ".card {\n"
            "  background: url(https://example.com/a.png);\n"
            "  color: red;\n"
            "}\n"
            ".btn {\n"
            "  color: blue;\n"
            "}\n"
        )
        csstag = self.write_src("style.css", css_src)
        rcss = self.edit(s, f"[style.css#{csstag}]\nCUT 1*")
        self.assertFalse(rcss.get("isError"), self.text(rcss))
        self.assertEqual((self.dir / "style.css").read_text(encoding="utf-8"), ".btn {\n  color: blue;\n}\n")

        # Unknown extension: bracket matching when line N ends with `{`, else indentation
        unk_brace = "block a {\n  x = 1\n}\nblock b {\n  y = 2\n}\n"
        ubtag = self.write_src("rules.dsl", unk_brace)
        rub = self.edit(s, f"[rules.dsl#{ubtag}]\nCUT 1*")
        self.assertFalse(rub.get("isError"), self.text(rub))
        self.assertEqual((self.dir / "rules.dsl").read_text(encoding="utf-8"), "block b {\n  y = 2\n}\n")

        unk_indent = "section a:\n  x = 1\n  y = 2\nsection b:\n  z = 3\n"
        uitag = self.write_src("rules.conf", unk_indent)
        rui = self.edit(s, f"[rules.conf#{uitag}]\nPUT 1*:\n+section a:\n+  x = 9")
        self.assertFalse(rui.get("isError"), self.text(rui))
        self.assertEqual((self.dir / "rules.conf").read_text(encoding="utf-8"), "section a:\n  x = 9\nsection b:\n  z = 3\n")

    # ---------------------------------------------------------------- Non-opener error cases
    def test_errors_when_target_is_not_a_block_opener(self):
        s = self.session(capabilities=["hashline"])

        js_src = (
            "// heading comment\n"
            "function foo() {\n"
            "  const x = 1;\n"
            "  return x;\n"
            "}\n"
            "\n"
            "function oneLine() { return 1; }\n"
        )
        jtag = self.write_src("err.js", js_src)
        bad_js = [
            f"[err.js#{jtag}]\nPUT 1*:\n+x",      # standalone line comment
            f"[err.js#{jtag}]\nPUT 3*:\n+x",      # inner single-line statement
            f"[err.js#{jtag}]\nPUT 5*:\n+x",      # closing brace `}`
            f"[err.js#{jtag}]\nPUT 6*:\n+x",      # blank line
            f"[err.js#{jtag}]\nPUT 7*:\n+x",      # single-line function
            f"[err.js#{jtag}]\nCUT 5*",           # CUT on closer
            f"[err.js#{jtag}]\nPUT >5*:\n+x",     # PUT >N* on closer
        ]
        for patch in bad_js:
            r = self.edit(s, patch)
            self.assertTrue(r.get("isError"), patch)
            msg = self.text(r)
            self.assertIn("N.=M", msg, patch)
            self.assertIn("opener", msg, patch)
        self.assertEqual((self.dir / "err.js").read_text(encoding="utf-8"), js_src)

        py_src = (
            "def f():\n"
            "    return 1\n"
            "\n"
            "def g(): pass\n"
        )
        ptag = self.write_src("err.py", py_src)
        bad_py = [
            f"[err.py#{ptag}]\nPUT 2*:\n+    return 2",   # inner line
            f"[err.py#{ptag}]\nPUT 3*:\n+x",              # blank line
            f"[err.py#{ptag}]\nPUT 4*:\n+def g(): ...",   # single-line def
        ]
        for patch in bad_py:
            r = self.edit(s, patch)
            self.assertTrue(r.get("isError"), patch)
            self.assertIn("N.=M", self.text(r), patch)
        self.assertEqual((self.dir / "err.py").read_text(encoding="utf-8"), py_src)

        # Overlapping block ops rejected cleanly
        nested = (
            "function outer() {\n"
            "  if (true) {\n"
            "    return 1;\n"
            "  }\n"
            "}\n"
        )
        ntag = self.write_src("nest.js", nested)
        ov = self.edit(s, f"[nest.js#{ntag}]\nPUT 1*:\n+a\nPUT 2*:\n+b")
        self.assertTrue(ov.get("isError"))
        self.assertIn("overlap", self.text(ov))
        self.assertEqual((self.dir / "nest.js").read_text(encoding="utf-8"), nested)


if __name__ == "__main__":
    unittest.main()
