"""Language registry mapping extensions -> Monaco language ids, icons, colors
and the runtime ids used by the Run engine. Used by the explorer, tab bar and
the run pipeline (runtimes.registry)."""
from __future__ import annotations

from typing import Optional

LANGS: dict[str, dict] = {
    "python":   {"ext": ["py", "pyw"], "runtime": "python", "icon": "🐍", "color": "yellow",
                 "comment": "#"},
    "javascript": {"ext": ["js", "mjs", "cjs", "jsx"], "runtime": "node", "icon": "JS", "color": "amber",
                   "comment": "//"},
    "typescript": {"ext": ["ts", "tsx"], "runtime": "node", "icon": "TS", "color": "blue",
                    "comment": "//"},
    "html":     {"ext": ["html", "htm"], "runtime": "node", "icon": "<>", "color": "orange",
                 "comment": "<!--"},
    "css":      {"ext": ["css"], "runtime": None, "icon": "#", "color": "blue", "comment": "/*"},
    "json":     {"ext": ["json"], "runtime": "node", "icon": "{}", "color": "amber", "comment": "//"},
    "markdown": {"ext": ["md", "markdown"], "runtime": None, "icon": "M↓", "color": "blue",
                 "comment": "<!--"},
    "c":        {"ext": ["c", "h"], "runtime": "clang", "icon": "C", "color": "blue", "comment": "//"},
    "cpp":      {"ext": ["cpp", "cc", "cxx", "hpp", "hh"], "runtime": "clang", "icon": "C++",
                 "color": "blue", "comment": "//"},
    "csharp":   {"ext": ["cs"], "runtime": "dotnet", "icon": "C#", "color": "purple",
                 "comment": "//"},
    "java":     {"ext": ["java"], "runtime": "openjdk", "icon": "☕", "color": "orange",
                 "comment": "//"},
    "php":      {"ext": ["php"], "runtime": "php", "icon": "PHP", "color": "indigo",
                 "comment": "//"},
    "rust":     {"ext": ["rs"], "runtime": "rust", "icon": "🦀", "color": "orange",
                 "comment": "//"},
    "go":       {"ext": ["go"], "runtime": "golang", "icon": "Go", "color": "cyan",
                 "comment": "//"},
    "ruby":     {"ext": ["rb"], "runtime": "ruby", "icon": "◆", "color": "red",
                 "comment": "#"},
    "lua":      {"ext": ["lua"], "runtime": "lua", "icon": "🌙", "color": "blue",
                 "comment": "--"},
    "perl":     {"ext": ["pl", "pm"], "runtime": "perl", "icon": "🐪", "color": "cyan",
                 "comment": "#"},
    "r":        {"ext": ["r", "R"], "runtime": "r", "icon": "R", "color": "blue",
                 "comment": "#"},
    "shell":    {"ext": ["sh", "bash"], "runtime": "bash", "icon": "$", "color": "green",
                 "comment": "#"},
    "sql":      {"ext": ["sql"], "runtime": None, "icon": "SQL", "color": "amber",
                 "comment": "--"},
    "yaml":     {"ext": ["yml", "yaml"], "runtime": None, "icon": "Y", "color": "purple",
                 "comment": "#"},
    "toml":     {"ext": ["toml"], "runtime": None, "icon": "T", "color": "orange",
                 "comment": "#"},
    "dockerfile": {"ext": ["dockerfile"], "runtime": None, "icon": "🐳", "color": "blue",
                   "comment": "#"},
    "text":     {"ext": ["txt", "log", "ini", "conf"], "runtime": None, "icon": "≡",
                 "color": "grey", "comment": "#"},
}

# ext -> lang name (built once)
EXT_MAP: dict[str, str] = {}
for _name, _info in LANGS.items():
    for _e in _info["ext"]:
        EXT_MAP.setdefault(_e.lower(), _name)


def lang_of(path: str) -> str:
    """Monaco language id for a file path."""
    name = path.rsplit("/", 1)[-1].lower()
    if name in ("dockerfile", "makefile", "cmakelists.txt"):
        return {"dockerfile": "dockerfile", "makefile": "shell",
                "cmakelists.txt": "shell"}[name]
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    lang = EXT_MAP.get(ext, "")
    if lang:
        return lang
    return "plaintext"


def lang_info(path: str) -> dict:
    lid = lang_of(path)
    info = LANGS.get(lid) or {}
    return {"lang": lid, "runtime": info.get("runtime"),
            "icon": info.get("icon", "≡"), "color": info.get("color", "grey"),
            "comment": info.get("comment", "#")}


def runtime_for(path: str) -> Optional[str]:
    return lang_info(path).get("runtime")


def files_of_runtime(rid: str) -> list[str]:
    out = []
    for name, info in LANGS.items():
        if info.get("runtime") == rid:
            out += info["ext"]
    return out
