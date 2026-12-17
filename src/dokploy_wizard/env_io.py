"""Shared operator env-file writer (ADR 0037).

The claim lanes (tailnet, Contabo) all end by pinning values into the
operator env file. This is the one atomic writer they share: comments,
ordering, and unrelated lines survive; new keys append; the file's mode is
pulled down to 0600 (never up) because this file holds secrets.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path


def upsert_env_keys(path: Path, values: Mapping[str, str]) -> None:
    """Add or update ``KEY=value`` lines in the env file in place.

    Comments, ordering, and unrelated lines survive; new keys append. The
    file's mode is pulled down to 0600 (never up) and the write is atomic,
    because this file holds secrets (ADR 0037).
    """
    remaining = dict(values)
    try:
        original = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        original = ""
    lines = original.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    for index, line in enumerate(lines):
        key, separator, _value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        if key in remaining:
            lines[index] = f"{key}={remaining.pop(key)}\n"
    for key, value in remaining.items():
        lines.append(f"{key}={value}\n")
    payload = "".join(lines)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(payload, encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(path)
