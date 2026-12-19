# Omni skill library

Optional skills that work with any model Omni can drive: Claude through Claude Code, the Anthropic, OpenAI, Gemini and
OpenRouter APIs, local models, and the free-model groups. Each one is a plain `SKILL.md` in the standard Agent Skills
layout. Nothing in them depends on Claude-only tools. Where a skill needs a capability (a shell, a subagent tool, web
search), it says what to do with it and how to manage without it.

They are **off by default**: a skill costs context for its one-line description, so only the ones you switch on are listed
to the model.

```
/skills library            list them, with ✓ for the ones that are on
/skills enable pdf xlsx    switch skills on (saved to settings.json, for every profile)
/skills enable all
/skills disable pdf
```

You can also list them by hand: `"skillLibrary": ["pdf", "code-review"]` (or `"all"`) in settings.json, or
`"skill_library": [...]` in a profile, which adds to the settings list. A switched-on library skill is offered even when
the profile's `skills_allow` would hide it, because you asked for it by name.

| skill | for |
|---|---|
| code-review | reviewing a diff or branch for real bugs, ranked |
| security-review | finding exploitable problems in a change |
| simplify | cleaning up changed code without changing behaviour |
| debug | finding the cause of a bug before fixing it |
| run-and-verify | starting the app or game and checking a change works in it |
| git-commit-pr | commits with good messages, branches and pull requests |
| project-init | writing an AGENTS.md / CLAUDE.md that orients a new session |
| deep-research | multi-source research written up as a report |
| dataviz | charts that read well, in any library |
| pdf | reading, extracting, merging, splitting and making PDFs |
| docx | reading and making Word documents |
| xlsx | reading, cleaning and making spreadsheets |
| pptx | reading and making PowerPoint decks |

Claude Code users: the Claude app's own synced skills (`~/.claude/skills/synced/`) use tools that only exist inside the
Claude apps, so Omni no longer lists them to other models. Set `"claudeAppSkills": true` in settings.json to list them
anyway.
