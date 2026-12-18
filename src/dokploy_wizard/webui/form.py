"""Collecting the web form into the plan — the mirror of each TUI ``collect()``.

One POST carries the whole page; this module applies it to the shared
``InstallPlan`` with the same rules the Textual screens use, key for key:
secret inputs replace only when non-blank (so a re-save can't erase a hydrated
password), ``root_domain`` lowercases, empty answers fall back to their
defaults, the pack set rebuilds from checkboxes (headscale rides the hosted
row, never a box), and the network radio reseeds its preset rows exactly as
``NetworkScreen._preset_changed`` does — typed credentials carried from the
matching prior row, unrendered policy knobs carried by index.

Pure state changes: dispatching the returned action (save/run/pair/claim/
profile/gateway) is the server's job, so this whole lane is testable without a
socket. The 12-17 pass adds the simple-view mode rule: the advanced radio
wins whenever it names a verb beyond install/modify; otherwise the single
Update checkbox decides (ticked = modify, unticked = install). The ``advanced``
checkbox is plain view state on the plan.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from dokploy_wizard.packs.catalog import iter_pack_catalog
from dokploy_wizard.tui.plan import (
    SCREEN_SPECS,
    Collaborator,
    InstallPlan,
    OptionSpec,
    TailnetRow,
    rows_for_private_network,
)

Form = Mapping[str, Sequence[str]]


def free_net_id(existing_rows: Sequence[TailnetRow], base: str) -> str:
    """The id picker behind "+ joined network" (mirrors the TUI's _free_id)."""
    taken = {row.net_id for row in existing_rows}
    if base not in taken:
        return base
    suffix = 2
    while f"{base}-{suffix}" in taken:
        suffix += 1
    return f"{base}-{suffix}"


def _value(form: Form, key: str, default: str = "") -> str:
    values = form.get(key)
    return values[0].strip() if values else default


def _checked(form: Form, key: str) -> bool:
    return bool(form.get(key))


def _keep_if_blank(plan: InstallPlan, attr: str, typed: str) -> None:
    if typed:
        setattr(plan, attr, typed)


def apply_form(plan: InstallPlan, form: Form) -> str:
    """Write the whole page into ``plan`` and report the posted action."""
    # PRECEDENCE, not position. A real browser posts BOTH the hidden
    # ``action=collect`` page-refresh default AND the clicked button's
    # value, and Chromium orders the submitter entry at its DOCUMENT
    # position (measured 12-18 against a live page — the HTML spec's
    # "append submitter last" applies to submitter-without-a-listed-entry;
    # a rendered submit button is listed in tree order, and the hidden
    # default lived after every button). First-wins and last-wins each
    # broke half the buttons depending on DOM layout; any concrete action
    # beats the collect default, and among several the last non-default
    # wins. Boxed for any caller.
    values = [value.strip() for value in form.get("action", ())]
    specific = [value for value in values if value and value != "collect"]
    action = specific[-1] if specific else "collect"
    _collect_simple(plan, form)
    _collect_mode(plan, form, action)
    _collect_network(plan, form)
    _collect_packs(plan, form)
    _collect_roster(plan, form, action)
    _apply_row_actions(plan, action)
    return action


# Actions whose answer streams into a log lane must NOT dump the operator at
# the top of the page: the pairing consent link lands below the fold and the
# flow looks dead (measured 12-18 driving the live codespace). The PRG
# redirect carries the anchor of the screen the button lives on.
_SCREEN_FOR_ACTION = {
    "pair": "screen-cloudflare",
    "pair-recheck": "screen-cloudflare",
    "run": "screen-review",
    "status": "screen-review",
}


def redirect_for(action: str) -> str:
    """PRG target for a posted action: the section it belongs to when that
    section carries the streaming answer, plain top-of-page otherwise."""
    screen = _SCREEN_FOR_ACTION.get(action) or (
        "screen-network" if action.startswith("claim-") else ""
    )
    return f"/#{screen}" if screen else "/"


def _collect_simple(plan: InstallPlan, form: Form) -> None:
    for screen in SCREEN_SPECS:
        for spec in screen.options:
            # ``profiles`` writes no attribute; ``check-mode`` is the mode
            # checkbox handled by _collect_mode (both NON_COLLECTING lanes)
            if spec.kind not in ("text", "password", "check", "radio"):
                continue
            if spec.key == "mode":
                continue  # the radio+checkbox pair is decided in _collect_mode
            _collect_one(plan, spec, form)


def _collect_mode(plan: InstallPlan, form: Form, action: str) -> None:
    """Mode precedence (ADR 0039 12-17 pass): the advanced radio names a
    verb beyond the install/modify pair, it wins; otherwise the Update
    checkbox decides. Loading a profile sets the mode itself, so the page
    reload must not second-guess it on that action.

    An unchecked checkbox posts no key at all, so a real page POST carries
    the ``page_epoch`` marker render.py puts in the form: with the marker,
    absence of ``update_mode`` means UNticked; without it (hand-built form
    bodies in tests and old bookmarks), the radio answers directly.
    """
    if action in ("load-profile", "new-profile"):
        return
    radio = _value(form, "mode")
    if radio in ("proof", "snapshot", "uninstall"):
        plan.mode = radio
        return
    if "page_epoch" in form:
        plan.mode = "modify" if _checked(form, "update_mode") else "install"
    elif radio:
        plan.mode = radio


# password answers replace only when typed; the review checkbox is a plain check
_PASSWORD_KEEP = frozenset(
    {"ssh_password", "dokploy_admin_password", "cloudflare_token",
     "ai_default_api_key", "contabo_client_secret", "contabo_password"}
)


def _collect_one(plan: InstallPlan, spec: OptionSpec, form: Form) -> None:
    key = spec.key
    if spec.kind == "radio":
        # the network radio has preset semantics; handled in _collect_network
        if key == "private_network":
            return
        _keep_if_blank(plan, key, _value(form, key))
        return
    if spec.kind == "check":
        setattr(plan, key, _checked(form, key))
        return
    typed = _value(form, key)
    if spec.kind == "password" or key in _PASSWORD_KEEP:
        _keep_if_blank(plan, key, typed)
        return
    if key == "root_domain":
        plan.root_domain = typed.lower()
        return
    if key == "env_path":
        if typed:
            plan.env_path = Path(typed).expanduser()
        return
    if key == "ssh_user":
        plan.ssh_user = typed or "root"
        return
    if key == "remote_path":
        plan.remote_path = typed or "/root/dokploy-wizard"
        return
    if key == "dokploy_subdomain":
        plan.dokploy_subdomain = typed or "dokploy"
        return
    if key == "env_path" or key == "state_dir":
        return
    setattr(plan, key, typed)


def _keep_if_present(plan: InstallPlan, attr: str, typed: str) -> None:
    if typed:
        setattr(plan, attr, typed)


def _collect_network(plan: InstallPlan, form: Form) -> None:
    prior = plan.effective_tailnets()
    old_radio = plan.private_network
    new_radio = _value(form, "private_network", old_radio) or old_radio
    plan.private_network = new_radio
    if new_radio != old_radio:
        # the radio answer is a preset, exactly like _preset_changed: reseed
        # the rows but carry the typed credentials from the matching mode
        rows = rows_for_private_network(new_radio)
        for row in rows:
            existing = next((item for item in prior if item.mode == row.mode), None)
            if existing is not None:
                row.auth_key, row.hostname = existing.auth_key, existing.hostname
                row.tags, row.enable_ssh = existing.tags, existing.enable_ssh
                row.control_plane, row.label = existing.control_plane, existing.label
                row.ssh_users, row.policy_json = existing.ssh_users, existing.policy_json
        plan.set_tailnets(rows)
        return
    rows = _read_rows(form, prior)
    if rows:
        plan.set_tailnets(rows)


def _read_rows(form: Form, prior: Sequence[TailnetRow]) -> list[TailnetRow]:
    try:
        count = int(_value(form, "row_count", "0"))
    except ValueError:
        count = 0
    rows: list[TailnetRow] = []
    for index in range(count):
        if f"tailnet{index}id" not in form:
            break
        carried = prior[index] if index < len(prior) else None
        row = TailnetRow(
            net_id=_value(form, f"tailnet{index}id"),
            mode=_value(form, f"tailnet{index}mode", "join"),
            label=_value(form, f"tailnet{index}label"),
            control_plane=_checked(form, f"tailnet{index}cp"),
            hostname=_value(form, f"tailnet{index}hostname"),
            # the auth key is never re-posted blank-overwritten: blank = keep
            auth_key=_value(form, f"tailnet{index}key")
            or (carried.auth_key if carried else ""),
            tags=_value(form, f"tailnet{index}tags"),
            enable_ssh=_checked(form, f"tailnet{index}ssh"),
            # ADR 0036 addendum: knobs the screens do not render ride by index
            ssh_users=carried.ssh_users if carried else "",
            policy_json=carried.policy_json if carried else "",
        )
        rows.append(row)
    return rows


def _collect_packs(plan: InstallPlan, form: Form) -> None:
    selected: set[str] = set()
    if any(row.mode == "hosted" for row in plan.effective_tailnets()):
        selected.add("headscale")
    for pack in iter_pack_catalog():
        if pack.name == "headscale":
            continue
        if _checked(form, f"pack-{pack.name}"):
            selected.add(pack.name)
    plan.packs = selected


def _collect_roster(plan: InstallPlan, form: Form, action: str) -> None:
    if action == "add-collaborator":
        login = _value(form, "collaborators").lower()
        if login:
            password = _value(form, "collaborator_password")
            plan.collaborators = [
                *(c for c in plan.collaborators if c.login.lower() != login),
                Collaborator(login=login, password=password),
            ]
    elif action == "remove-collaborator":
        plan.collaborators = list(plan.collaborators[:-1])


_ROW_ACTION = {
    "add-join": ("join", "tailnet"),
    "add-hosted": ("hosted", "headscale"),
}


def _apply_row_actions(plan: InstallPlan, action: str) -> None:
    rows = list(plan.effective_tailnets())
    if action in _ROW_ACTION:
        mode, base = _ROW_ACTION[action]
        row = TailnetRow(net_id=free_net_id(rows, base), mode=mode)
        if mode == "hosted":
            row.label = "Hosted tailnet"
        rows.append(row)
        plan.set_tailnets(rows)
        return
    if action.startswith("remove-"):
        try:
            index = int(action.removeprefix("remove-"))
        except ValueError:
            return
        if 0 <= index < len(rows):
            rows.pop(index)
            plan.set_tailnets(rows)
    # add-collaborator / remove-collaborator handled in _collect_roster;
    # save/run/pair/claim-N/status are server-dispatched, nothing to mutate


def confirmation_prompts(plan: InstallPlan) -> tuple[str, ...]:
    """The prompts the review screen shows in uninstall mode (ADR 0035 gate)."""
    stack = plan.resolved_stack_name
    if plan.uninstall_mode == "destroy":
        return (
            "1/3 — acknowledge this is destructive",
            "2/3 — state the destroy-data intent",
            f"3/3 — destroy intent plus the environment '{stack}'",
        )
    return (f"the confirmation: uninstall intent, retain data, '{stack}'",)
