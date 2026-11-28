"""Pi's `<agent-dir>/keybindings.json`: reassign keys to named actions.

    {
      "$schema": "https://pi.dev/schemas/keybindings.json",
      "app.model.select": "ctrl+k",                 one key
      "app.tools.expand": ["ctrl+o", "f2"],         or several
      "app.thinking.toggle": [],                    unbound
      "app.session.new": "ctrl+n",                  actions Pi leaves unassigned run the matching command
      "/board": "f3"                                Omni extra: any slash command
    }

Key names are lower-case with modifiers in the order `ctrl+alt+shift+key` (Pi's `shift+ctrl+p` is accepted too).
An action you list loses its default keys; actions you do not list keep theirs. `/reload` re-reads the file, and
`/hotkeys` shows the result. Actions for parts of Pi's interface this one does not have are ignored.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 89 Pi keybinding actions: action -> (handler target key or "/cmd", default keys).
PI_ACTIONS: Dict[str, Tuple[str, List[str]]] = {
    # tui.editor.* (29)
    "tui.editor.cursorUp": ("up", ["up"]),
    "tui.editor.cursorDown": ("down", ["down"]),
    "tui.editor.cursorLeft": ("left", ["left"]),
    "tui.editor.cursorRight": ("right", ["right"]),
    "tui.editor.cursorWordLeft": ("alt+left", ["alt+left", "ctrl+left", "alt+b"]),
    "tui.editor.cursorWordRight": ("alt+right", ["alt+right", "ctrl+right", "alt+f"]),
    "tui.editor.cursorLineStart": ("home", ["home", "ctrl+a"]),
    "tui.editor.cursorLineEnd": ("end", ["end", "ctrl+e"]),
    "tui.editor.jumpForward": ("ctrl+]", ["ctrl+]"]),
    "tui.editor.jumpBackward": ("ctrl+alt+]", ["ctrl+alt+]"]),
    "tui.editor.pageUp": ("pageup", ["pageup"]),
    "tui.editor.pageDown": ("pagedown", ["pagedown"]),
    "tui.editor.deleteCharBackward": ("backspace", ["backspace"]),
    "tui.editor.deleteCharForward": ("delete", ["delete"]),
    "tui.editor.deleteWordBackward": ("ctrl+w", ["ctrl+w", "alt+backspace", "ctrl+backspace"]),
    "tui.editor.deleteWordForward": ("alt+d", ["alt+d", "alt+delete", "ctrl+delete"]),
    "tui.editor.deleteToLineStart": ("ctrl+u", ["ctrl+u"]),
    "tui.editor.deleteToLineEnd": ("ctrl+k", ["ctrl+k"]),
    "tui.editor.yank": ("ctrl+y", ["ctrl+y"]),
    "tui.editor.yankPop": ("alt+y", ["alt+y"]),
    "tui.editor.undo": ("ctrl+-", ["ctrl+-"]),
    "tui.editor.newLine": ("shift+enter", ["shift+enter"]),
    "tui.editor.submit": ("enter", ["enter"]),
    "tui.editor.selectUp": ("up", ["up"]),
    "tui.editor.selectDown": ("down", ["down"]),
    "tui.editor.selectPageUp": ("pageup", ["pageup"]),
    "tui.editor.selectPageDown": ("pagedown", ["pagedown"]),
    "tui.editor.selectConfirm": ("enter", ["enter"]),
    "tui.editor.selectCancel": ("escape", ["escape"]),
    # tui.input.* (4)
    "tui.input.submit": ("enter", ["enter"]),
    "tui.input.newLine": ("shift+enter", ["shift+enter", "ctrl+j", "ctrl+enter"]),
    "tui.input.cancel": ("escape", ["escape"]),
    "tui.input.tab": ("tab", ["tab"]),
    # tui.select.* (6)
    "tui.select.up": ("up", ["up"]),
    "tui.select.down": ("down", ["down"]),
    "tui.select.pageUp": ("pageup", ["pageup"]),
    "tui.select.pageDown": ("pagedown", ["pagedown"]),
    "tui.select.confirm": ("enter", ["enter"]),
    "tui.select.cancel": ("escape", ["escape"]),
    # tui.altScreen.* (6)
    "tui.altScreen.scrollUp": ("up", ["up"]),
    "tui.altScreen.scrollDown": ("down", ["down"]),
    "tui.altScreen.pageUp": ("pageup", ["pageup"]),
    "tui.altScreen.pageDown": ("pagedown", ["pagedown"]),
    "tui.altScreen.scrollTop": ("ctrl+home", ["ctrl+home"]),
    "tui.altScreen.scrollBottom": ("ctrl+end", ["ctrl+end"]),
    # app.* (44)
    "app.interrupt": ("escape", ["escape"]),
    "app.clear": ("ctrl+c", ["ctrl+c"]),
    "app.exit": ("ctrl+d", ["ctrl+d"]),
    "app.suspend": ("ctrl+z", ["ctrl+z"]),
    "app.editor.external": ("ctrl+g", ["ctrl+g"]),
    "app.model.select": ("ctrl+l", ["ctrl+l"]),
    "app.model.cycleForward": ("ctrl+p", ["ctrl+p"]),
    "app.model.cycleBackward": ("alt+p", ["ctrl+shift+p", "alt+p"]),
    "app.models.select": ("ctrl+l", []),
    "app.models.cycleForward": ("ctrl+p", []),
    "app.models.cycleBackward": ("alt+p", []),
    "app.models.scoped": ("/scoped-models", []),
    "app.thinking.cycle": ("shift+tab", ["shift+tab"]),
    "app.thinking.toggle": ("ctrl+t", ["ctrl+t"]),
    "app.thinking.save": ("", []),
    "app.tools.expand": ("ctrl+o", ["ctrl+o"]),
    "app.message.copy": ("ctrl+x", ["ctrl+x"]),
    "app.message.followUp": ("alt+enter", ["alt+enter"]),
    "app.message.dequeue": ("alt+up", ["alt+up"]),
    "app.clipboard.pasteImage": ("ctrl+v", ["ctrl+v"]),
    "app.clipboard.copyLast": ("ctrl+x", []),
    "app.session.new": ("/new", []),
    "app.session.tree": ("/tree", []),
    "app.session.fork": ("/fork", []),
    "app.session.resume": ("/resume", []),
    "app.session.rename": ("/name", []),
    "app.session.compact": ("/compact", []),
    "app.session.export": ("/export", []),
    "app.session.clone": ("/clone", []),
    "app.tree.up": ("up", ["up"]),
    "app.tree.down": ("down", ["down"]),
    "app.tree.collapse": ("left", ["left"]),
    "app.tree.expand": ("right", ["right"]),
    "app.tree.foldOrParent": ("ctrl+left", ["ctrl+left"]),
    "app.tree.unfoldOrChild": ("ctrl+right", ["ctrl+right"]),
    "app.tree.select": ("enter", ["enter"]),
    "app.tree.cancel": ("escape", ["escape"]),
    "app.tree.editLabel": ("l", ["l"]),
    "app.tree.summarize": ("s", ["s"]),
    "app.tree.filter.default": ("1", ["1"]),
    "app.tree.filter.noTools": ("2", ["2"]),
    "app.tree.filter.userOnly": ("3", ["3"]),
    "app.tree.filter.labeledOnly": ("4", ["4"]),
    "app.tree.filter.all": ("5", ["5"]),
}

ACTIONS: Dict[str, Tuple[str, List[str]]] = {
    **PI_ACTIONS,
    "app.voice.toggle": ("alt+v", ["alt+v"]),          # Omni extra (round 20): push-to-talk voice input
}

DEFAULT_KEYBINDINGS: Dict[str, List[str]] = {k: list(v[1]) for k, v in ACTIONS.items()}

KEYBINDING_NAME_MIGRATIONS: Dict[str, str] = {
    "cursorUp": "tui.editor.cursorUp",
    "cursorDown": "tui.editor.cursorDown",
    "cursorLeft": "tui.editor.cursorLeft",
    "cursorRight": "tui.editor.cursorRight",
    "cursorWordLeft": "tui.editor.cursorWordLeft",
    "cursorWordRight": "tui.editor.cursorWordRight",
    "cursorLineStart": "tui.editor.cursorLineStart",
    "cursorLineEnd": "tui.editor.cursorLineEnd",
    "jumpForward": "tui.editor.jumpForward",
    "jumpBackward": "tui.editor.jumpBackward",
    "pageUp": "tui.editor.pageUp",
    "pageDown": "tui.editor.pageDown",
    "deleteCharBackward": "tui.editor.deleteCharBackward",
    "deleteCharForward": "tui.editor.deleteCharForward",
    "deleteWordBackward": "tui.editor.deleteWordBackward",
    "deleteWordForward": "tui.editor.deleteWordForward",
    "deleteToLineStart": "tui.editor.deleteToLineStart",
    "deleteToLineEnd": "tui.editor.deleteToLineEnd",
    "yank": "tui.editor.yank",
    "yankPop": "tui.editor.yankPop",
    "undo": "tui.editor.undo",
    "newLine": "tui.input.newLine",
    "submit": "tui.input.submit",
    "selectUp": "tui.select.up",
    "selectDown": "tui.select.down",
    "selectPageUp": "tui.select.pageUp",
    "selectPageDown": "tui.select.pageDown",
    "selectConfirm": "tui.select.confirm",
    "selectCancel": "tui.select.cancel",
    "interrupt": "app.interrupt",
    "clear": "app.clear",
    "exit": "app.exit",
    "suspend": "app.suspend",
    "externalEditor": "app.editor.external",
    "selectModel": "app.model.select",
    "cycleModelForward": "app.model.cycleForward",
    "cycleModelBackward": "app.model.cycleBackward",
    "cycleThinkingLevel": "app.thinking.cycle",
    "toggleThinking": "app.thinking.toggle",
    "saveThinking": "app.thinking.save",
    "expandTools": "app.tools.expand",
    "copyLastMessage": "app.message.copy",
    "followUp": "app.message.followUp",
    "dequeue": "app.message.dequeue",
    "pasteImage": "app.clipboard.pasteImage",
    "newSession": "app.session.new",
    "sessionTree": "app.session.tree",
    "forkSession": "app.session.fork",
    "resumeSession": "app.session.resume",
    "compactSession": "app.session.compact",
    "exportSession": "app.session.export",
    "cloneSession": "app.session.clone",
    "treeUp": "app.tree.up",
    "treeDown": "app.tree.down",
    "treeCollapse": "app.tree.collapse",
    "treeExpand": "app.tree.expand",
    "treeSelect": "app.tree.select",
    "treeEditLabel": "app.tree.editLabel",
    "treeSummarize": "app.tree.summarize",
    "app.pasteImage": "app.clipboard.pasteImage",
}

_MODS = ("ctrl", "alt", "shift")


def normalize(key: str) -> str:
    parts = [p.strip().lower() for p in str(key).split("+") if p.strip()]
    if not parts:
        return ""
    if str(key).rstrip().endswith("+") and len(str(key).strip()) > 1:   # "ctrl++"
        parts.append("+")
    mods = [m for m in _MODS if m in parts[:-1]]
    return "+".join(mods + [parts[-1]])


class Keymap:
    def __init__(self, table: Dict[str, str], bindings: Dict[str, List[str]], problems: List[str], warnings: Optional[List[str]] = None):
        self.table = table              # pressed key -> handler key, "/command", or "" (unbound)
        self.bindings = bindings        # action or /command -> keys, as shown by /hotkeys
        self.problems = problems
        self.warnings = list(warnings or [])

    def resolve(self, key: str) -> Optional[str]:
        """None: not remapped, handle as usual. '': swallowed. Otherwise the key or '/command' to act on."""
        return self.table.get(key)

    def __bool__(self) -> bool:
        return bool(self.table)


def _valid_schema(val: Any) -> bool:
    if not isinstance(val, str):
        return False
    s = val.strip()
    if not s:
        return False
    return s.endswith(".json") or s.startswith(("http://", "https://", "./", "../", "/")) or "schema" in s.lower()


def load(agent_dir: Any) -> Keymap:
    path = Path(agent_dir) / "keybindings.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return Keymap({}, {}, [])
    except ValueError as e:
        return Keymap({}, {}, [f"keybindings.json: {e}"])
    if not isinstance(raw, dict):
        return Keymap({}, {}, ["keybindings.json: expected an object of action -> key(s)"])
    table: Dict[str, str] = {}
    bindings: Dict[str, List[str]] = {}
    problems: List[str] = []
    warnings: List[str] = []
    custom: Dict[str, Tuple[str, List[str]]] = {}
    for raw_action, keys in raw.items():
        if raw_action == "$schema":
            if not _valid_schema(keys):
                msg = f"keybindings.json: invalid $schema {keys!r}"
                problems.append(msg)
                warnings.append(msg)
            continue
        action = KEYBINDING_NAME_MIGRATIONS.get(str(raw_action), str(raw_action))
        if action != raw_action:
            warnings.append(f"keybindings.json: migrated '{raw_action}' -> '{action}'")
        keys = [keys] if isinstance(keys, str) else keys if isinstance(keys, list) else []
        keys = [k for k in (normalize(k) for k in keys) if k]
        if str(action).startswith("/"):
            custom[str(action)] = (str(action), keys)
        elif action in ACTIONS:
            custom[action] = (ACTIONS[action][0], keys)
        elif not str(action).startswith(("tui.", "app.")):
            problems.append(f"keybindings.json: unknown action '{raw_action}'")
    # default keys of a reassigned action stop working, unless another action still owns them
    for action, (_target, keys) in custom.items():
        for k in ACTIONS.get(action, ("", []))[1]:
            if k not in keys:
                table[k] = ""
    for action, (target, defaults) in ACTIONS.items():
        if action not in custom:
            for k in defaults:
                if table.get(k) == "":
                    del table[k]         # still the default of an untouched action
    for action, (target, keys) in custom.items():
        bindings[action] = keys
        for k in keys:
            if table.get(k) not in (None, "") and table[k] != target:
                problems.append(f"keybindings.json: {k} is assigned twice; '{action}' wins")
            table[k] = target
    # a key mapped to itself needs no entry
    return Keymap({k: v for k, v in table.items() if k != v}, bindings, problems, warnings=warnings)


def describe(km: Keymap) -> str:
    rows = []
    for action, (_target, defaults) in ACTIONS.items():
        keys = km.bindings.get(action, defaults)
        mark = "*" if action in km.bindings else " "
        rows.append(f"{mark} {action:<34} {', '.join(keys) or '(none)'}")
    rows += [f"* {a:<34} {', '.join(k) or '(none)'}" for a, k in km.bindings.items() if a.startswith("/")]
    return "\n".join(rows) + ("\n* = from keybindings.json" if km.bindings else "") + "".join(f"\n! {p}" for p in km.problems)
