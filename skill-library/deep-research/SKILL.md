---
name: deep-research
description: Research a question across many sources - comparing options, analysing a market, technology or history, or reviewing studies - and write a sourced, narrative report. Use when the user wants a thorough investigation rather than a quick answer. Works with or without a subagent tool and with any web search or fetch tool.
---

# Deep research

## 0. What you need

- A way to search (a web search tool, an MCP search server, or `curl` against a search API the user has set up) and a
  way to read pages (a fetch tool, a browser tool, or `curl`). If you have neither, say so and research only from
  files and documents the user provides.
- A subagent tool (Omni's `task`, Claude Code's `Agent`) is optional. With one, research sub-questions in parallel.
  Without one, work through them yourself, one at a time, keeping notes in a file.

## 1. Frame the question

Restate the question, the decision it supports, and the scope (time range, region, depth). If a key choice is
ambiguous and changes the whole report, ask once; otherwise pick the sensible reading and state it.

Split it into 3-7 sub-questions that together answer it, for example: background, the main options, evidence for and
against each, costs, risks, what experts disagree on.

## 2. Gather

For each sub-question:

- Search with several phrasings; prefer primary sources (official docs, papers, filings, datasets, changelogs) over
  summaries and SEO pages.
- Read the sources, do not rely on snippets. Record for each useful source: title, URL, date, the specific facts or
  numbers, and how trustworthy it is.
- Note conflicts between sources and look for the reason (dates, definitions, methodology).
- Stop a sub-question when new sources only repeat what you have.

With subagents: give each one sub-question, the scope, and the note format above; ask for facts with sources, not
prose. Launch independent ones together. Check their sources yourself before relying on a surprising claim.

Keep running notes in a scratch file (`research-notes.md`) so nothing is lost if the context is compacted.

## 3. Write the report

```
# Title
**Bottom line**: 3-5 sentences that answer the question.

## Findings
Narrative sections, one per theme, with inline citations [1], [2].

## Comparison (when there are options)
A table of the options against the criteria that matter.

## Uncertainties and disagreements

## Sources
[1] Title - publisher, date. URL
```

Rules: every factual claim and number has a citation; say when evidence is thin, old or contested; separate facts
from your judgement; do not pad. Quote sparingly and briefly; summarise in your own words.

Save the report as a Markdown file if it is long, and give the user the bottom line in chat.
