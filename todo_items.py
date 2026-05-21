"""Markdown todo loading for menubar-monitor."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional


TODO_PATTERN = re.compile(r"^\s*[-*+]\s+\[\s*\]\s+(.+?)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class TodoItem:
    """A single unchecked Markdown task."""

    index: int
    text: str
    source_path: str

    @property
    def key(self) -> str:
        return f"todo:{self.index}:{self.text}"


class MarkdownTodoSource:
    """Reads unchecked `- [ ] ...` tasks from a configured Markdown file.

    The source caches by file mtime/size so callers can ask for todos on every
    UI tick without repeatedly parsing an unchanged file.
    """

    def __init__(self, path: Optional[str]):
        self.path = Path(path).expanduser() if path else None
        self._signature = None
        self._items: List[TodoItem] = []
        self._err: Optional[str] = None

    @property
    def err(self) -> Optional[str]:
        return self._err

    def items(self, force: bool = False) -> List[TodoItem]:
        if not self.path:
            self._err = None
            self._items = []
            self._signature = None
            return []

        try:
            stat = self.path.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
            if not force and signature == self._signature:
                return list(self._items)

            text = self.path.read_text(encoding="utf-8")
            self._items = [
                TodoItem(index=i, text=match.strip(), source_path=str(self.path))
                for i, match in enumerate(TODO_PATTERN.findall(text))
                if match.strip()
            ]
            self._signature = signature
            self._err = None
        except Exception as e:
            self._items = []
            self._signature = None
            self._err = str(e)

        return list(self._items)
