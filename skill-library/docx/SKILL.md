---
name: docx
description: Read, create and edit Microsoft Word documents (.docx) - extract text and tables, generate formatted reports, letters and specs, fill templates, find and replace while keeping formatting - with python-docx or pandoc. Use whenever a .docx file is read, changed or produced, or the user asks for a Word document.
metadata: {"openclaw": {"requires": {"anyBins": ["python", "python3", "py"]}}}
---

# Word documents

Tools: `python-docx` for reading and building documents; `pandoc` (if installed) for Markdown <-> .docx conversion.
Install missing packages with `python -m pip install --user python-docx` (ask first if installs are not allowed).

## Read

```python
from docx import Document
d = Document("in.docx")
for p in d.paragraphs:
    if p.text.strip():
        print(f"[{p.style.name}] {p.text}")
for t in d.tables:
    for row in t.rows:
        print(" | ".join(c.text for c in row.cells))
```

`pandoc in.docx -t markdown` gives a quick readable version with headings and lists. Comments, tracked changes and
footnotes are not in `paragraphs`; if they matter, unzip the file and read `word/comments.xml` /
`word/document.xml` (look for `w:ins` and `w:del`).

## Create

```python
from docx import Document
from docx.shared import Pt, Cm
d = Document()                                   # or Document("template.docx") to inherit its styles
d.add_heading("Report title", level=0)
d.add_paragraph("Intro text.")
d.add_heading("Section", level=1)
d.add_paragraph("A point", style="List Bullet")
t = d.add_table(rows=1, cols=3); t.style = "Light Grid Accent 1"
for cell, h in zip(t.rows[0].cells, ["Item", "Qty", "Price"]):
    cell.text = h
row = t.add_row().cells; row[0].text, row[1].text, row[2].text = "Widget", "2", "9.50"
d.add_picture("chart.png", width=Cm(15))
d.save("out.docx")
```

Use the document's styles (Heading 1..3, List Bullet, List Number, Title) rather than manual fonts, so the result has a
working outline and table of contents. For long documents from Markdown, `pandoc in.md -o out.docx
--reference-doc=template.docx` is often faster and cleaner.

## Edit and fill templates

Text is split into runs; a placeholder like `{{name}}` may span several runs. Replace at paragraph level while
keeping the first run's formatting:

```python
def replace(p, old, new):
    if old in p.text:
        text = p.text.replace(old, new)
        for r in p.runs[1:]:
            r.text = ""
        p.runs[0].text = text
```

Apply it to body paragraphs, table cells (`cell.paragraphs`), and headers/footers (`section.header.paragraphs`).

## Check

Re-open the saved file and print its headings and a sample of text. Never overwrite the user's file unless asked:
save as a new name and report the path.
