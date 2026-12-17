"""The one contract with the ``cf`` device-flow's human output (ADR 0029 B5).

The blocking ``cf auth login --device`` prints the verification URL and the
one-time code on stderr (measured); these two regexes are the whole parsing
rule. Both front-ends feed their captured stderr lines through
``DeviceFlowObserver`` — the Textual pairing screen repaints widgets from it,
the web installer appends its receipts to a job log — so a CLI output-format
change shows up as the pairing lane saying "waiting for the cf CLI output",
never a silent miss, and never in two places.
"""

from __future__ import annotations

import re
from collections.abc import Callable

# the device flow prints the verification URL and one-time code on stderr
# (measured); a format change surfaces as "no code seen", not a silent miss
DEVICE_URL_PATTERN = re.compile(r"https://\S*oauth2/device/verify\S*")
DEVICE_CODE_PATTERN = re.compile(r"code[:\s]+([A-Z0-9-]{6,})", re.IGNORECASE)


class DeviceFlowObserver:
    """Stream the CLI's stderr lines into (url, code) with one update callback.

    ``on_update(code)`` fires as soon as the URL is known (once per feed, while
    the code may still be empty) so the UI can show the link immediately and
    upgrade it in place when the code line lands.
    """

    def __init__(self, on_update: Callable[[str], None] | None = None) -> None:
        self.url = ""
        self.code = ""
        self._on_update = on_update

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
        if changed and self.url and self._on_update is not None:
            self._on_update(self.code)
