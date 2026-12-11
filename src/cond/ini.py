"""Comment-preserving, atomic INI editing.

Conan reads UE4 ``.ini`` files. Operators hand-edit those files and add keys
the container does not know about, so a rewrite must be surgical: only the
lines for keys we own change, and every other byte (comments, ordering, blank
lines, unknown sections) survives.

Writes are atomic (temp file in the same directory, fsync, rename) and
idempotent (no write at all when the rendered text is unchanged).
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

_SECTION_RE = re.compile(r"^\s*\[(?P<name>[^\]]+)\]\s*$")


@dataclass
class IniDocument:
    """A parsed INI file that can be edited and rendered back losslessly."""

    lines: list[str] = field(default_factory=list)
    newline: str = "\n"

    # ---- construction --------------------------------------------------
    @classmethod
    def from_text(cls, text: str) -> IniDocument:
        newline = "\r\n" if "\r\n" in text else "\n"
        normalized = text.replace("\r\n", "\n")
        lines = normalized.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        return cls(lines=lines, newline=newline)

    @classmethod
    def from_path(cls, path: Path) -> IniDocument:
        if not path.exists():
            return cls()
        with open(path, encoding="utf-8-sig", errors="replace") as handle:
            return cls.from_text(handle.read())

    # ---- inspection ----------------------------------------------------
    def _section_span(self, section: str) -> tuple[int, int] | None:
        """Return (header_index, end_index) for a section, end exclusive."""
        target = section.lower()
        start = None
        for index, line in enumerate(self.lines):
            match = _SECTION_RE.match(line)
            if not match:
                continue
            if start is not None:
                return start, index
            if match.group("name").strip().lower() == target:
                start = index
        if start is None:
            return None
        return start, len(self.lines)

    @staticmethod
    def _key_parts(line: str) -> tuple[str, str] | None:
        stripped = line.strip()
        if not stripped or stripped[0] in ";#[" or "=" not in stripped:
            return None
        key, _, value = line.partition("=")
        return key.strip(), value.strip()

    def get(self, section: str, key: str) -> str | None:
        span = self._section_span(section)
        if span is None:
            return None
        for line in self.lines[span[0] + 1 : span[1]]:
            parts = self._key_parts(line)
            if parts and parts[0].lower() == key.lower():
                return parts[1]
        return None

    def sections(self) -> list[str]:
        names = []
        for line in self.lines:
            match = _SECTION_RE.match(line)
            if match:
                names.append(match.group("name").strip())
        return names

    # ---- editing -------------------------------------------------------
    def set(self, section: str, key: str, value: str) -> bool:
        """Set ``section.key``. Returns True when the document changed."""
        value = _clean_value(value)
        span = self._section_span(section)
        if span is None:
            if self.lines and self.lines[-1].strip() != "":
                self.lines.append("")
            self.lines.append(f"[{section}]")
            self.lines.append(f"{key}={value}")
            return True

        start, end = span
        for index in range(start + 1, end):
            parts = self._key_parts(self.lines[index])
            if parts and parts[0].lower() == key.lower():
                if parts[1] == value:
                    return False
                prefix = self.lines[index].split("=", 1)[0]
                self.lines[index] = f"{prefix}={value}"
                return True
        insert_at = end
        while insert_at > start + 1 and self.lines[insert_at - 1].strip() == "":
            insert_at -= 1
        self.lines.insert(insert_at, f"{key}={value}")
        return True

    def remove(self, section: str, key: str) -> bool:
        span = self._section_span(section)
        if span is None:
            return False
        start, end = span
        for index in range(start + 1, end):
            parts = self._key_parts(self.lines[index])
            if parts and parts[0].lower() == key.lower():
                del self.lines[index]
                return True
        return False

    # ---- output --------------------------------------------------------
    def render(self) -> str:
        if not self.lines:
            return ""
        return self.newline.join(self.lines) + self.newline

    def write(self, path: Path, *, mode: int = 0o640) -> bool:
        """Atomically write the document. Returns True when the file changed."""
        rendered = self.render()
        if path.exists():
            try:
                with open(path, encoding="utf-8-sig", errors="replace") as handle:
                    if handle.read() == rendered:
                        return False
            except OSError:
                pass
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, rendered, mode=mode)
        return True


def _clean_value(value: object) -> str:
    text = "" if value is None else str(value)
    if "\n" in text or "\r" in text:
        raise ValueError("INI values must not contain newlines")
    return text.strip()


def write_text_atomic(path: Path, text: str, *, mode: int = 0o640) -> None:
    """Write ``text`` to ``path`` atomically, preserving ownership semantics."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise
