---
name: dataviz
description: Make charts, plots and small dashboards that read correctly at a glance, in any library (matplotlib, plotly, Vega-Lite, Chart.js, D3, HTML/SVG) - choosing the chart type, colours, labels and layout. Use before writing any chart or visualization code, or when asked to visualise data, profile results, game metrics or benchmarks.
---

# Data visualization

## 1. Pick the form from the question

| the reader wants to... | use |
|---|---|
| compare amounts across categories | horizontal bar chart, sorted |
| see change over time | line chart (bars for few, discrete periods) |
| see a distribution | histogram, box or violin plot |
| see a relationship | scatter plot (add a trend line only if meaningful) |
| see parts of a whole | stacked bar; a pie only for 2-4 parts |
| compare before/after per item | dumbbell or slope chart |
| see a single key number | a stat tile with the number, its unit and the change |
| frame times / per-frame cost (games) | line of frame time in ms with a 16.7 ms / 33.3 ms reference line; a histogram for spikes |

One message per chart. If you need two messages, make two charts.

## 2. Colour

- One neutral colour for everything, one accent for what the reader should look at.
- Categorical data: at most ~6 distinct hues, consistent across charts (the same series keeps the same colour).
- Sequential data (low to high): one hue, light to dark. Diverging data (below/above a midpoint): two hues with a
  neutral middle.
- Do not rely on colour alone: label lines directly or use markers; check that it reads in greyscale and for red-green
  colour blindness (avoid red vs green as the only difference).
- Make sure it works on both light and dark backgrounds if it will be shown in an app.

## 3. Labels and axes

- A title that states the finding ("Load time halved after asset streaming"), plus units on axes.
- Bar charts start at zero. Line charts may zoom, but say so if it exaggerates.
- Label lines at their ends instead of a legend when there are few. Remove gridlines, borders and tick marks that
  do not help reading values.
- Format numbers for humans (1.2k, 45 ms, 3.4 MB); no more decimals than the data supports.
- Annotate the one or two points that matter (a release, a regression).

## 4. Interaction (HTML charts)

Tooltips with exact values, hover highlight of a series, and a table or CSV download for people who want the numbers.
Keep it working without interaction.

## 5. Check before handing over

Render it (save to PNG/SVG/HTML) and look at the result: overlapping labels, truncated text, unreadable colours, a
misleading axis. Fix and render again. Give the file path and one sentence on what the chart shows.
