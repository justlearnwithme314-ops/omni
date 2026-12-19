---
name: pdf
description: Work with PDF files - extract text and tables, merge, split, rotate, watermark, fill forms, add or remove passwords, OCR scanned pages, and create new PDFs from text or HTML - using Python libraries and command-line tools. Use whenever a .pdf file is read, changed or produced.
metadata: {"openclaw": {"requires": {"anyBins": ["python", "python3", "py"]}}}
---

# PDF

Use Python through the shell. Check what is installed first and install only what is missing
(`python -m pip install --user <pkg>`; ask before installing if the user has not allowed installs).

| job | library |
|---|---|
| text and tables | `pdfplumber` (layout-aware), `pypdf` for plain text |
| merge, split, rotate, encrypt, metadata | `pypdf` |
| create from scratch | `reportlab`, or HTML -> PDF with `weasyprint` or a headless browser |
| scanned pages (images) | `pytesseract` + `pdf2image` (needs Tesseract and Poppler on PATH), or `ocrmypdf` |
| render pages to images | `pdf2image` / `pypdfium2` |

## Read

```python
import pdfplumber
with pdfplumber.open("in.pdf") as pdf:
    for i, page in enumerate(pdf.pages, 1):
        text = page.extract_text() or ""
        tables = page.extract_tables()          # list of rows (lists of cells)
        print(f"--- page {i}: {len(text)} chars, {len(tables)} tables")
```

If a page returns no text, it is probably scanned: render it and OCR it. For long documents, print a per-page summary
first and read only the pages you need.

## Change

```python
from pypdf import PdfReader, PdfWriter
w = PdfWriter()
for path in ["a.pdf", "b.pdf"]:                  # merge
    for page in PdfReader(path).pages:
        w.add_page(page)
w.pages[0].rotate(90)                            # rotate
w.write("merged.pdf")
```

- Split: write each page (or a range) of a `PdfReader` into its own `PdfWriter`.
- Watermark/stamp: `page.merge_page(stamp_page)` with a one-page PDF made by reportlab.
- Forms: `reader.get_fields()` lists field names; `writer.update_page_form_field_values(writer.pages[0], {...})`
  fills them. Check the result by re-reading the fields.
- Passwords: `writer.encrypt(user_password)` / `reader.decrypt(pw)`. Only remove protection from files the user owns.

## Create

```python
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table
from reportlab.lib.styles import getSampleStyleSheet
st = getSampleStyleSheet()
doc = SimpleDocTemplate("out.pdf", pagesize=A4)
doc.build([Paragraph("Title", st["Title"]), Spacer(1, 12), Paragraph("Body text.", st["BodyText"]),
           Table([["a", "b"], ["1", "2"]])])
```

For rich layouts, write HTML + CSS and convert it; it is easier to get right than reportlab coordinates.

## Check

Re-open the output: page count, a text sample from first and last page, and for visual work render page 1 to PNG and
look at it. Never overwrite the input file; write a new one and tell the user its path.
