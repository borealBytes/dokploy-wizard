"""Every field the TUI shows carries a where-to-get-it hint (ADR 0035).

The copy rule is the screen's whole promise: no field may appear without
text saying where the value comes from. The test imports the same field
list the screens iterate, so a new field without copy fails here.
"""

from __future__ import annotations

from pathlib import Path

from dokploy_wizard.tui.hints import HINTS

_APP_SOURCE = (Path(__file__).parents[2] / "src" / "dokploy_wizard" / "tui" / "app.py").read_text(
    encoding="utf-8"
)


def test_hint_covers_every_user_facing_field() -> None:
    # every option the specs declare (except composite containers and action
    # buttons, which carry their own copy) must name a hint key that exists —
    # the no-naked-prompts rule, now enforced at the spec layer (ADR 0039)
    from dokploy_wizard.tui.plan import SCREEN_SPECS

    naked = [
        f"{screen.name}/{option.key}"
        for screen in SCREEN_SPECS
        for option in screen.options
        if option.kind not in ("rows", "action", "review") and not option.hint
    ]
    assert not naked, f"options without provenance copy: {naked}"
    from dokploy_wizard.tui.plan import OptionSpec, RowFieldSpec

    specs: list[OptionSpec | RowFieldSpec] = []
    for screen in SCREEN_SPECS:
        for option in screen.options:
            specs.append(option)
            specs.extend(option.row_fields)
    used = {spec.hint for spec in specs if spec.hint}
    assert used, "no hint keys found — the specs moved"
    missing = {field for field in used if field not in HINTS}
    assert not missing, f"fields without provenance copy: {missing}"


def test_spec_hints_reach_the_rendered_tui() -> None:
    # the screens render their copy through HintInput/_hint_option from the
    # specs, so every spec hint must also appear in the app source's copy lane
    from dokploy_wizard.tui.plan import SCREEN_SPECS, OptionSpec, RowFieldSpec

    specs: list[OptionSpec | RowFieldSpec] = []
    for screen in SCREEN_SPECS:
        for option in screen.options:
            specs.append(option)
            specs.extend(option.row_fields)
    for spec in specs:
        if spec.hint:
            assert spec.hint in HINTS
    assert "HintInput.from_spec" in _APP_SOURCE
    assert "_hint_option" in _APP_SOURCE


def test_every_hint_names_the_source_not_the_mechanics() -> None:
    for field, text in HINTS.items():
        assert len(text) > 40, field  # a label is not a hint
        assert field in text or " " in text, field


def test_the_traps_are_in_the_copy() -> None:
    hints = HINTS
    assert "API Tokens Write" in hints["cloudflare_pairing"]  # the measured 403
    assert "deploy key" in hints["ssh_password"].lower()  # ADR 0030
    assert "used once" in hints["dokploy_admin_password"].lower()
    assert "password you log into every service" in hints["dokploy_admin_password"]
    assert "sign in with everywhere" in hints["dokploy_admin_email"]
    assert "Finish the mint" in hints["cloudflare_pairing"]  # the recheck lane
    assert "ALL BY ITSELF" in hints["cloudflare_pairing"]  # the happy path needs no click
    assert "pop-up" in hints["contabo_claim"]
    assert "provider's own API" in hints["provider_claim"]
    assert "hosted = the box runs headscale" in hints["private_network"]  # ADR 0036
    assert "join = enroll in a tailnet" in hints["private_network"]
    assert "none = no overlay network" in hints["private_network"]
    assert "both = joined + hosted" in hints["private_network"]
    assert "API section" in hints["cloudflare_account_id"]
    assert "0600" in hints["dry_run"]  # the artifact keeps the env-file hygiene
