---
name: xlsx
description: Read, clean, analyse and create spreadsheets (.xlsx, .xlsm, .csv, .tsv) - formulas, formatting, charts, multiple sheets, fixing messy tabular data - with openpyxl and pandas. Use whenever a spreadsheet is the input or the deliverable.
metadata: {"openclaw": {"requires": {"anyBins": ["python", "python3", "py"]}}}
---

# Spreadsheets

Tools: `pandas` for analysis and cleaning, `openpyxl` for formulas, formatting, charts and keeping an existing
workbook's layout. Install missing packages with `python -m pip install --user pandas openpyxl` (ask first if installs
are not allowed).

## Look before you touch

```python
from openpyxl import load_workbook
wb = load_workbook("in.xlsx")                    # data_only=True shows cached formula results instead of formulas
for ws in wb.worksheets:
    print(ws.title, ws.dimensions, ws.max_row, "rows")
    for row in ws.iter_rows(min_row=1, max_row=5, values_only=True):
        print(row)
```

Find the real header row (messy files often have titles or blank rows above it), merged cells, hidden sheets, and
whether values are formulas.

## Clean and analyse (pandas)

```python
import pandas as pd
df = pd.read_excel("in.xlsx", sheet_name="Data", header=2)   # header= the real header row
df.columns = [str(c).strip() for c in df.columns]
df = df.dropna(how="all")                         # empty rows
df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
df["Amount"] = pd.to_numeric(df["Amount"].astype(str).str.replace(r"[^\d.\-]", "", regex=True), errors="coerce")
summary = df.groupby("Category")["Amount"].agg(["count", "sum", "mean"])
```

Report what you changed (rows dropped, values that failed to parse) rather than silently discarding data.
For CSV, check the encoding and delimiter (`sep=None, engine="python"` sniffs it).

## Build a workbook that people can use

```python
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
wb = Workbook(); ws = wb.active; ws.title = "Summary"
ws.append(["Item", "Qty", "Price", "Total"])
for i, (item, q, p) in enumerate([("A", 2, 3.5), ("B", 1, 10)], start=2):
    ws.append([item, q, p, f"=B{i}*C{i}"])        # formulas, so the sheet stays live
ws.append(["Total", None, None, f"=SUM(D2:D{ws.max_row})"])
for c in ws[1]:
    c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="DDEBF7")
ws.freeze_panes = "A2"
for col in range(1, ws.max_column + 1):
    ws.column_dimensions[get_column_letter(col)].width = 14
ws["C2"].number_format = ws["D2"].number_format = "#,##0.00"
wb.save("out.xlsx")
```

- Use formulas for derived numbers so the user can change inputs; keep inputs and calculations visually distinct.
- Charts: `openpyxl.chart` (BarChart, LineChart) with a `Reference` to the data range.
- Editing an existing workbook: load it with openpyxl (not pandas) to keep formatting, and never save with
  `data_only=True` (that drops formulas). Files with macros: `load_workbook(..., keep_vba=True)` and save as .xlsm.

## Check

openpyxl does not calculate formulas. If LibreOffice is installed, recalculate and read back the values
(`soffice --headless --convert-to xlsx --outdir out/ out.xlsx`), and look for `#REF!`, `#DIV/0!`, `#NAME?`.
Otherwise re-check formula ranges by reading them back. Save to a new file and report its path.
