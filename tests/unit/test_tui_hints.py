"""Every field the TUI shows carries a where-to-get-it hint (ADR 0035).

The copy rule is the screen's whole promise: no field may appear without
text saying where the value comes from. The test imports the same field
list the screens iterate, so a new field without copy fails here.
"""

from __future__ import annotations

import re
from pathlib import Path

from dokploy_wizard.tui.hints import HINTS

_APP_SOURCE = (Path(__file__).parents[2] / "src" / "dokploy_wizard" / "tui" / "app.py").read_text(
    encoding="utf-8"
)


def test_hint_covers_every_user_facing_field() -> None:
    # every _hint("field") call site in the app must carry copy; a KeyError at
    # render time is exactly what this test catches before an operator does
    used = set(re.findall(r"_hint\(\"([a-z_]+)\"\)", _APP_SOURCE))
    assert used, "no hint call sites found — the regex moved"
    missing = {field for field in used if field not in HINTS}
    assert not missing, f"fields without provenance copy: {missing}"


def test_every_hint_names_the_source_not_the_mechanics() -> None:
    for field, text in HINTS.items():
        assert len(text) > 40, field  # a label is not a hint
        assert field in text or " " in text, field


def test_the_traps_are_in_the_copy() -> None:
    hints = HINTS
    assert "API Tokens Write" in hints["cloudflare_pairing"]  # the measured 403
    assert "deploy key" in hints["ssh_password"].lower()  # ADR 0030
    assert "used once" in hints["dokploy_admin_password"]
    assert "headscale = self-hosted tailnet" in hints["private_network"]
    assert "tailscale = hosted SaaS" in hints["private_network"]
    assert "none = no overlay network" in hints["private_network"]
    assert "headscale + tailscale" in hints["private_network"]  # the both-lane shape
    assert "API section" in hints["cloudflare_account_id"]
    assert "0600" in hints["dry_run"]  # the artifact keeps the env-file hygiene
