"""Newline-preserving text file helpers.

`Path.read_text` / `Path.write_text` translate line endings on Windows, so a
one-line edit of an LF file comes back as a whole-file CRLF rewrite. These
helpers read and write bytes and keep whichever line ending the file had.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path


def read_text_lf(path: Path) -> tuple[str, str]:
    """Return `(text_with_lf_newlines, original_newline)` for a UTF-8 file."""
    raw = path.read_bytes().decode("utf-8", errors="replace")
    newline = "\r\n" if "\r\n" in raw else "\n"
    return raw.replace("\r\n", "\n"), newline


def write_text_newline(path: Path, text: str, newline: str = "\n") -> None:
    """Write LF-normalised `text` using exactly `newline` as the line ending."""
    normalised = text.replace("\r\n", "\n")
    if newline != "\n":
        normalised = normalised.replace("\n", newline)
    path.write_bytes(normalised.encode("utf-8"))


def rewrite_text(path: Path, transform: Callable[[str], str]) -> None:
    """Apply `transform` to a file's LF-normalised text, keeping its line endings."""
    text, newline = read_text_lf(path)
    write_text_newline(path, transform(text), newline)
