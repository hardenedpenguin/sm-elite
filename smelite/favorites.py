"""Read and write Supermon-compatible favorites.ini files.

Each section holds parallel ``label[]`` / ``cmd[]`` lists paired by position,
so all labels may come before all commands (as supermon-ng writes them).
``[general]`` entries apply to every node; a ``[<node>]`` section applies to
that local node only and may use plain ``label`` / ``cmd`` keys for a single
entry. A node number is taken from ``ilink <code> <node>`` when the command is
a link. Header rows are labels with no node. Rewriting the file from the
parsed list avoids the string-splice bugs in older favorites editors.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_NODE_IN_CMD = re.compile(r"\bilink\s+(\d+)\s+(\d{1,8})\b", re.IGNORECASE)
_PERMANENT_CODES = {11, 12, 13, 18}
_LINK_MODE = {
    1: "disconnect", 11: "disconnect",
    2: "monitor", 12: "monitor",
    3: "connect", 13: "connect",
    8: "local_monitor", 18: "local_monitor",
}
_FILE_RE = re.compile(r"^favorites[\w.\-]*\.ini$")
_SECTION_RE = re.compile(r"^\[([\w.\-]+)\]")
GENERAL = "general"


@dataclass
class Favorite:
    label: str
    cmd: str
    node: str | None
    section: str = GENERAL
    listed: bool = True
    link: str = ""
    permanent: bool = False

    @property
    def header(self) -> bool:
        return self.node is None and not self.cmd.strip()

    @property
    def command(self) -> bool:
        return self.node is None and bool(self.cmd.strip())


def _unquote(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        return text[1:-1]
    return text


def parse_favorites(text: str) -> list[Favorite]:
    sections: dict[str, dict] = {}
    current = GENERAL
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith((";", "#")):
            continue
        match = _SECTION_RE.match(line)
        if match:
            current = match.group(1)
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().lower()
        listed = key.endswith("[]")
        name = key[:-2].rstrip() if listed else key
        if name not in ("label", "cmd"):
            continue
        entry = sections.setdefault(current, {"label": [], "cmd": [], "listed": True})
        if listed:
            entry[name].append(_unquote(value))
        else:
            entry[name] = [_unquote(value)]
            entry["listed"] = False
    items: list[Favorite] = []
    for section, entry in sections.items():
        labels, cmds = entry["label"], entry["cmd"]
        for index in range(max(len(labels), len(cmds))):
            label = labels[index] if index < len(labels) else ""
            cmd = cmds[index] if index < len(cmds) else ""
            if not label and not cmd:
                continue
            match = _NODE_IN_CMD.search(cmd)
            code = int(match.group(1)) if match else 0
            items.append(Favorite(
                label,
                cmd,
                match.group(2) if match else None,
                section,
                entry["listed"],
                _LINK_MODE.get(code, "connect") if match else "",
                code in _PERMANENT_CODES,
            ))
    return items


def render_favorites(items: list[Favorite]) -> str:
    lines = [
        "; SM-Elite favorites. Compatible with Supermon and AllScan.",
        "; [general] entries apply to every node; [<node>] entries to that node only.",
        "; %node% is the local node when a command is shown to an operator.",
    ]
    order = [GENERAL] + [item.section for item in items if item.section != GENERAL]
    for section in dict.fromkeys(order):
        group = [item for item in items if item.section == section]
        if not group and section != GENERAL:
            continue
        lines += ["", f"[{section}]"]
        listed = len(group) != 1 or group[0].listed
        suffix = "[]" if listed else ""
        for item in group:
            label = item.label.replace('"', "'")
            cmd = item.cmd.replace('"', "'")
            lines.append(f'label{suffix} = "{label}"')
            lines.append(f'cmd{suffix} = "{cmd}"')
    return "\n".join(lines).rstrip() + "\n"


def safe_filename(name: str) -> str:
    base = Path(name).name
    if not _FILE_RE.fullmatch(base):
        raise ValueError("favorites file name is not allowed")
    return base


def list_files(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(path.name for path in directory.glob("favorites*.ini") if path.is_file())


def load_file(directory: Path, name: str) -> list[Favorite]:
    path = directory / safe_filename(name)
    if not path.is_file():
        raise FileNotFoundError(name)
    return parse_favorites(path.read_text(encoding="utf-8", errors="replace"))


def save_file(directory: Path, name: str, items: list[Favorite]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / safe_filename(name)
    path.write_text(render_favorites(items), encoding="utf-8")


def file_path(directory: Path, name: str) -> Path:
    path = directory / safe_filename(name)
    if not path.is_file():
        raise FileNotFoundError(name)
    return path


def copy_file(directory: Path, source: str, dest: str) -> None:
    src = file_path(directory, source)
    target_name = safe_filename(dest)
    target = directory / target_name
    if target.exists():
        raise ValueError("that favorites file already exists")
    target.write_text(src.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")


def rename_file(directory: Path, source: str, dest: str) -> None:
    src = file_path(directory, source)
    target_name = safe_filename(dest)
    if target_name == src.name:
        return
    target = directory / target_name
    if target.exists():
        raise ValueError("that favorites file already exists")
    src.rename(target)


def write_upload(directory: Path, name: str, text: str) -> None:
    if len(text) > 256_000:
        raise ValueError("favorites file is too large")
    # Parse once so a bad upload cannot replace a working list with junk that will not load.
    parse_favorites(text)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / safe_filename(name)).write_text(text, encoding="utf-8")


def add_favorite(items: list[Favorite], node: str, label: str, section: str = GENERAL) -> list[Favorite]:
    """Add ``node`` to ``[general]`` (every local node) or to one local node's own section."""
    if not re.fullmatch(r"\d{1,8}", node):
        raise ValueError("node number is invalid")
    if section != GENERAL and not re.fullmatch(r"\d{1,8}", section):
        raise ValueError("local node number is invalid")
    label = label.strip() or node
    for item in items:
        if item.node != node:
            continue
        if item.section == section:
            raise ValueError(
                "that node is already a favorite" if section == GENERAL
                else f"that node is already a favorite for node {section}"
            )
        if item.section == GENERAL:
            raise ValueError("that node is already a favorite for every node")
    items = list(items)
    items.append(Favorite(
        label=label,
        cmd=f"rpt cmd %node% ilink 3 {node}",
        node=node,
        section=section,
    ))
    return items


def remove_favorite(items: list[Favorite], node: str, sections: set[str] | None = None) -> list[Favorite]:
    """Remove ``node``; from every section, or only from ``sections`` when given."""
    kept = [item for item in items if item.node != node or (sections is not None and item.section not in sections)]
    if len(kept) == len(items):
        raise ValueError("favorite was not found")
    return kept


def _locate(items: list[Favorite], node: str, section: str) -> int:
    for index, item in enumerate(items):
        if item.node == node and item.section == section:
            return index
    raise ValueError("favorite was not found")


def edit_favorite(items: list[Favorite], node: str, label: str, section: str = GENERAL) -> list[Favorite]:
    """Rename one favorite in ``section``."""
    label = label.strip()
    if not label:
        raise ValueError("favorite name is required")
    if len(label) > 80:
        raise ValueError("favorite name is too long")
    items = list(items)
    index = _locate(items, node, section)
    current = items[index]
    items[index] = Favorite(
        label, current.cmd, current.node, current.section, current.listed, current.link, current.permanent,
    )
    return items


def move_favorite(items: list[Favorite], node: str, direction: str, section: str = GENERAL) -> list[Favorite]:
    """Move one favorite up or down among the other entries in the same section."""
    if direction not in {"up", "down"}:
        raise ValueError("move must be up or down")
    items = list(items)
    index = _locate(items, node, section)
    step = -1 if direction == "up" else 1
    cursor = index + step
    while 0 <= cursor < len(items) and items[cursor].section != section:
        cursor += step
    if cursor < 0 or cursor >= len(items) or items[cursor].section != section:
        return items
    items[index], items[cursor] = items[cursor], items[index]
    return items
