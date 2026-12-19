---
name: pptx
description: Read, create and edit PowerPoint decks (.pptx, .potx) - extract slide text and speaker notes, build presentations from an outline with consistent layouts, charts and images, reuse templates - with python-pptx. Use whenever a .pptx file is read, changed or produced, or the user asks for a PowerPoint deck.
metadata: {"openclaw": {"requires": {"anyBins": ["python", "python3", "py"]}}}
---

# PowerPoint

Tool: `python-pptx` (`python -m pip install --user python-pptx`; ask first if installs are not allowed).

## Read

```python
from pptx import Presentation
prs = Presentation("in.pptx")
for i, slide in enumerate(prs.slides, 1):
    texts = [sh.text_frame.text for sh in slide.shapes if sh.has_text_frame and sh.text_frame.text.strip()]
    notes = slide.notes_slide.notes_text_frame.text if slide.has_notes_slide else ""
    print(f"--- slide {i} ({slide.slide_layout.name}): {' / '.join(texts)[:300]}")
    if notes:
        print("    notes:", notes[:200])
```

## Plan the deck first

Write the outline before any code: one message per slide, as a sentence title ("Load times fell 40% after asset
streaming"), with 3-5 supporting points or one visual. Aim for few words per slide; detail goes in speaker notes.

## Build

```python
from pptx import Presentation
from pptx.util import Inches, Pt
prs = Presentation()                       # or Presentation("template.pptx") to keep the user's branding
prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)    # 16:9 (skip when using a template)

s = prs.slides.add_slide(prs.slide_layouts[0])                      # title slide
s.shapes.title.text = "Deck title"; s.placeholders[1].text = "Subtitle"

s = prs.slides.add_slide(prs.slide_layouts[1])                      # title and content
s.shapes.title.text = "A sentence that states the point"
body = s.placeholders[1].text_frame
body.text = "First point"
for t in ["Second point", "Third point"]:
    body.add_paragraph().text = t
s.notes_slide.notes_text_frame.text = "What to say here."

s = prs.slides.add_slide(prs.slide_layouts[5])                      # title only: room for a picture
s.shapes.title.text = "Frame time before and after"
s.shapes.add_picture("chart.png", Inches(1), Inches(1.5), width=Inches(11))
prs.save("out.pptx")
```

- Use the layouts' placeholders rather than free text boxes so the theme's fonts and positions apply.
- Native charts: `from pptx.chart.data import CategoryChartData` and `slide.shapes.add_chart(...)`; or render a chart
  image (see the dataviz skill) and insert it.
- Keep one visual style throughout: the same layouts, at most two fonts, one accent colour.

## Check

Re-open the file and list slide titles. If LibreOffice is installed, render to PDF or images
(`soffice --headless --convert-to pdf out.pptx`) and look for overflowing text and overlapping shapes, then fix them.
Save as a new file and report its path.
