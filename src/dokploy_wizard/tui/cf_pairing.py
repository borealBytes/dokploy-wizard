"""The one contract with the ``cf`` device-flow's human output (ADR 0029 B5).

The blocking ``cf auth login --device`` prints the verification URL and the
one-time code on stderr (measured); this observer is the whole parsing rule.
Both front-ends feed their captured stderr lines through
``DeviceFlowObserver`` — the Textual pairing screen repaints widgets from it,
the web installer appends its receipts to a job log — so a CLI output-format
change shows up as the pairing lane saying "waiting for the cf CLI output",
never a silent miss, and never in two places.

Measured shapes (2026-12-17, cf CLI 1.0.0-beta.28): the URL lands bare on its
own line, the prompt ``and enter the code:`` lands on its own line, and the
code lands on the NEXT non-empty line. Older builds printed
``code: XXXXX`` inline; both shapes are accepted, and a line-spanning state
machine means the code is never silently missed again (the first web pass
missed it — the inline-only regex matched nothing and the lane printed the
link without a code).
"""

from __future__ import annotations

import re
from collections.abc import Callable

# the device flow prints the verification URL and one-time code on stderr
# (measured); a format change surfaces as "no code seen", not a silent miss
DEVICE_URL_PATTERN = re.compile(r"https://\S*oauth2/device/verify\S*")
DEVICE_CODE_PATTERN = re.compile(r"code[:\s]+([A-Z0-9-]{6,})", re.IGNORECASE)
# the prompt line itself ("and enter the code:") — the code rides the next line
DEVICE_CODE_PROMPT = re.compile(r"\bcode\s*:?\s*$", re.IGNORECASE)
_BARE_CODE = re.compile(r"\A[A-Z0-9-]{6,}\Z")


class DeviceFlowObserver:
    """Stream the CLI's stderr lines into (url, code) with one update callback.

    ``on_update(code)`` fires whenever the URL or the code first lands (the
    code may still be empty at the URL moment) so the UI can show the link
    immediately and upgrade it in place when the code line arrives.
    """

    def __init__(self, on_update: Callable[[str], None] | None = None) -> None:
        self.url = ""
        self.code = ""
        self.on_update = on_update
        self._awaiting_code_line = False

    def feed(self, line: str) -> None:
        changed = False
        if not self.url:
            url_match = DEVICE_URL_PATTERN.search(line)
            if url_match:
                self.url = url_match.group(0)
                changed = True
        if not self.code:
            code_match = DEVICE_CODE_PATTERN.search(line)
            if code_match:
                self.code = code_match.group(1)
                changed = True
            elif self._awaiting_code_line:
                stripped = line.strip()
                if stripped and _BARE_CODE.match(stripped):
                    self.code = stripped
                    changed = True
            if DEVICE_CODE_PROMPT.search(line):
                self._awaiting_code_line = True
            elif line.strip():
                self._awaiting_code_line = False
        if changed and self.url and self.on_update is not None:
            self.on_update(self.code)
