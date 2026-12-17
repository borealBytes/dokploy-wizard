"""The Textual 2E (ADR 0035): a driven env-builder, never a second engine.

Every screen reads and writes only the shared ``InstallPlan``; the Run screen
feeds ``plan.remote_argv()`` to ``remote.main`` and the local flow to
``run_install_flow`` — the same entry points the CLI uses. The screens carry
the repo's no-naked-prompts rule: every field renders its provenance hint
from ``tui.hints`` under the input.
"""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
import threading
import webbrowser
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import cast

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widget import Widget
from textual.widgets import (
    Button,
    Checkbox,
    Footer,
    Header,
    Input,
    Label,
    RadioButton,
    RadioSet,
    RichLog,
    Static,
)

from dokploy_wizard.networking.cf_bootstrap import (
    CfBootstrapError,
    CfCli,
    MintedToken,
    login_for_mint,
    mint_zone_wizard_token,
)
from dokploy_wizard.tailscale import claim as tailnet_claim
from dokploy_wizard.tui.hints import HINTS
from dokploy_wizard.tui.plan import (
    MODES,
    PRIVATE_NETWORKS,
    SNAPSHOT_VERBS,
    TRAFFIC_MODES,
    UNINSTALL_MODES,
    Collaborator,
    FieldError,
    InstallPlan,
    TailnetRow,
    rows_for_private_network,
)
from dokploy_wizard.uninstall.confirm import (
    UninstallConfirmationError,
    collect_confirmation_lines,
)
from dokploy_wizard.verification import redact_text

# modes whose success leads into a read-only inspect-state status pass
_STATUS_MODES = frozenset({"install", "proof", "modify"})

# keys whose *values* are secrets: review renders their shape, never contents
_SECRET_MARKERS = ("PASSWORD", "TOKEN", "SECRET", "KEY")
_GENERATED_PREFIXES = ("seaweed-secret-", "seaweed-", "dw-")  # longest first


def masked_env_lines(values: dict[str, str]) -> list[str]:
    """Review-screen rendering: secret values appear as shape, never verbatim."""
    lines: list[str] = []
    for key in sorted(values):
        value = values[key]
        if not any(marker in key for marker in _SECRET_MARKERS):
            lines.append(f"{key}={value}")
            continue
        if not value:
            shown = '""'  # declared-but-blank (the ADR 0016 stack-password shape)
        else:
            shown = next(
                (f"{prefix}<token>" for prefix in _GENERATED_PREFIXES if value.startswith(prefix)),
                f"<{len(value)} chars>",
            )
        lines.append(f"{key}={shown}")
    return lines


# the device flow prints the verification URL and one-time code on stderr
# (measured); these two regexes are the whole contract with the cf CLI's
# human output — a format change shows up as the pairing screen saying
# "waiting for the cf CLI output", never a silent miss.
_DEVICE_URL_PATTERN = re.compile(r"https://\S*oauth2/device/verify\S*")
_DEVICE_CODE_PATTERN = re.compile(r"code[:\s]+([A-Z0-9-]{6,})", re.IGNORECASE)


class HintInput(Vertical):
    """A labeled input with its provenance hint — the no-naked-prompts widget."""

    def __init__(
        self,
        label: str,
        field: str,
        *,
        hint_field: str | None = None,
        password: bool = False,
        value: str = "",
    ) -> None:
        super().__init__(classes="field")
        self.field = field
        self._label = label
        self._hint_field = hint_field or field
        self._password = password
        self._value = value

    def compose(self) -> ComposeResult:
        yield Label(self._label, classes="field-label")
        yield Input(value=self._value, password=self._password, id=f"input-{self.field}")
        hint = HINTS.get(self._hint_field, "")
        if hint:
            yield Label(hint, classes="field-hint")


def _radio(
    field: str, values: Sequence[str], current: str, labels: Sequence[str] | None = None
) -> RadioSet:
    shown = labels or values
    buttons = [
        RadioButton(label, value=value == current, id=f"radio-{field}-{value}")
        for value, label in zip(values, shown, strict=True)
    ]
    return RadioSet(*buttons, id=f"radio-{field}")


def _hint(field: str) -> Static:
    return Static(HINTS[field], classes="field-hint")


class FormScreen(Screen[None]):
    """Shared skeleton: title, error strip, fields, [Back] [Continue]."""

    SCREEN = ""
    TITLE = ""
    NEXT: str = "next"  # screen-name chain, resolved by the app

    def __init__(self, plan: InstallPlan) -> None:
        super().__init__()
        self.plan = plan

    # -- layout ---------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with VerticalScroll():
            yield Static(self.TITLE, id="screen-title", markup=True)
            yield Static(self._crumb(), id="screen-crumb")
            yield Static("", id="screen-errors")
            with Vertical(id="fields"):
                yield from self.fields()
            with Horizontal(id="actions"):
                yield Button("Back", id="back", disabled=not self.can_pop())
                yield Button(self._continue_label(), id="next", variant="primary")
        yield Footer()

    def can_pop(self) -> bool:
        return len(self.app.screen_stack) > 2  # Screen + placeholder under us

    def _crumb(self) -> str:
        order = list(cast("WizardApp", self.app).SCREEN_REGISTRY)
        step = order.index(self.SCREEN) + 1 if self.SCREEN in order else 1
        return f"[dim]step {step} of {len(order)}[/dim]"

    def _continue_label(self) -> str:
        return "Review" if self.next_screen_name() == "review" else "Continue"

    def next_screen_name(self) -> str:
        return self.NEXT

    def fields(self) -> Iterator[Widget]:
        raise NotImplementedError  # subclasses compose the screen

    # -- flow -------------------------------------------------------------------

    @on(Button.Pressed, "#next")
    def action_advance(self) -> None:
        self.collect()
        errors = self.plan.screen_errors(self.SCREEN)
        if errors:
            self.show_errors(errors)
            return
        if self.next_screen_name():
            app = cast("WizardApp", self.app)
            app.push_screen(app.screen_by_name(self.next_screen_name())(self.plan))

    @on(Button.Pressed, "#back")
    def action_back(self) -> None:
        self.app.pop_screen()

    def collect(self) -> None:
        """Copy this screen's widgets into the plan."""

    def show_errors(self, errors: Sequence[FieldError]) -> None:
        body = "\n".join(f" • {error.message}" for error in errors)
        self.query_one("#screen-errors", Static).update(f"[red]{body}[/red]")

    # -- widget helpers -----------------------------------------------------------

    def text(self, field: str) -> str:
        return self.query_one(f"#input-{field}", Input).value.strip()

    def checked(self, field: str) -> bool:
        return self.query_one(f"#check-{field}", Checkbox).value

    def radio_value(self, field: str, default: str) -> str:
        button = self.query_one(f"#radio-{field}", RadioSet).pressed_button
        if button is None or button.id is None:
            return default
        return button.id.removeprefix(f"radio-{field}-")


class ModeScreen(FormScreen):
    SCREEN = "mode"
    TITLE = "What do you want to do?"
    NEXT = "target"

    def fields(self) -> Iterator[Widget]:
        yield _radio("mode", MODES, self.plan.mode)
        yield _hint("mode")
        yield _radio("traffic_mode", TRAFFIC_MODES, self.plan.traffic_mode)
        yield _hint("traffic_mode")
        with Vertical(classes="verb-options"):
            yield Label("verb options (used by snapshot / uninstall / proof)", classes="section")
            yield _radio("snapshot_verb", SNAPSHOT_VERBS, self.plan.snapshot_verb)
            yield _hint("snapshot_verb")
            yield _radio("uninstall_mode", UNINSTALL_MODES, self.plan.uninstall_mode)
            yield _hint("uninstall_mode")
            yield Checkbox(
                "proof: rerun install afterwards and require noop",
                value=self.plan.strict_idempotency,
                id="check-strict_idempotency",
            )
            yield _hint("strict_idempotency")

    def collect(self) -> None:
        self.plan.mode = self.radio_value("mode", self.plan.mode)
        self.plan.traffic_mode = self.radio_value("traffic_mode", self.plan.traffic_mode)
        self.plan.snapshot_verb = self.radio_value("snapshot_verb", self.plan.snapshot_verb)
        self.plan.uninstall_mode = self.radio_value("uninstall_mode", self.plan.uninstall_mode)
        self.plan.strict_idempotency = self.checked("strict_idempotency")


class TargetScreen(FormScreen):
    SCREEN = "target"
    TITLE = "Which box?"
    NEXT = "identity"

    def fields(self) -> Iterator[Widget]:
        yield HintInput("Host (VPS_HOST)", "host", value=self.plan.host)
        yield HintInput("SSH user", "ssh_user", value=self.plan.ssh_user)
        yield HintInput(
            "Root password", "ssh_password", hint_field="ssh_password",
            value="", password=True,
        )
        yield HintInput("Remote path", "remote_path", value=self.plan.remote_path)
        yield HintInput("Write env file to", "env_path", value=str(self.plan.env_path))

    def collect(self) -> None:
        self.plan.host = self.text("host")
        self.plan.ssh_user = self.text("ssh_user") or "root"
        password = self.text("ssh_password")
        if password:
            self.plan.ssh_password = password
        self.plan.remote_path = self.text("remote_path") or "/root/dokploy-wizard"
        env_path = self.text("env_path")
        if env_path:
            self.plan.env_path = Path(env_path).expanduser()

    def next_screen_name(self) -> str:
        # the whole box is the perimeter; the remote lane asks nothing else here
        return "identity"


class IdentityScreen(FormScreen):
    SCREEN = "identity"
    TITLE = "Identity: the zone and the control plane"
    NEXT = "cloudflare"

    def fields(self) -> Iterator[Widget]:
        yield HintInput("Root domain (zone)", "root_domain", value=self.plan.root_domain)
        yield HintInput("Stack name (blank = derived)", "stack_name", value=self.plan.stack_name)
        yield HintInput(
            "Dokploy subdomain", "dokploy_subdomain", value=self.plan.dokploy_subdomain
        )
        yield HintInput(
            "Admin email", "dokploy_admin_email", value=self.plan.dokploy_admin_email
        )
        yield HintInput(
            "Dokploy admin password (blank = generate)",
            "dokploy_admin_password",
            value="",
            password=True,
        )

    def collect(self) -> None:
        self.plan.root_domain = self.text("root_domain").lower()
        self.plan.stack_name = self.text("stack_name")
        self.plan.dokploy_subdomain = self.text("dokploy_subdomain") or "dokploy"
        self.plan.dokploy_admin_email = self.text("dokploy_admin_email")
        password = self.text("dokploy_admin_password")
        if password:
            self.plan.dokploy_admin_password = password


class CloudflareScreen(FormScreen):
    SCREEN = "cloudflare"
    TITLE = "Cloudflare credential"
    NEXT = "network"

    def fields(self) -> Iterator[Widget]:
        yield HintInput(
            "API token", "cloudflare_token", value="", password=True
        )
        yield HintInput(
            "Account ID", "cloudflare_account_id", value=self.plan.cloudflare_account_id
        )
        yield HintInput(
            "Zone ID (optional — resolved from the domain)",
            "cloudflare_zone_id",
            value=self.plan.cloudflare_zone_id,
        )
        yield Button("Mint a token with the device flow…", id="pair", variant="success")

    @on(Button.Pressed, "#pair")
    def start_pairing(self) -> None:
        self.collect()
        if not self.plan.root_domain:
            self.show_errors(self.plan.screen_errors("identity"))
            self.notify("Fill the root domain on the previous screen first.", severity="error")
            return
        self.app.push_screen(PairingScreen(self.plan), callback=self._after_pairing)

    def _after_pairing(self, minted: bool | None) -> None:
        del minted  # the plan is the channel; a None pop just re-seeds
        if self.plan.cloudflare_token:
            self.query_one("#input-cloudflare_token", Input).value = self.plan.cloudflare_token
        if self.plan.cloudflare_account_id:
            self.query_one(
                "#input-cloudflare_account_id", Input
            ).value = self.plan.cloudflare_account_id
        if self.plan.cloudflare_zone_id:
            self.query_one("#input-cloudflare_zone_id", Input).value = self.plan.cloudflare_zone_id

    def collect(self) -> None:
        token = self.text("cloudflare_token")
        if token:
            self.plan.cloudflare_token = token
        self.plan.cloudflare_account_id = self.text("cloudflare_account_id")
        self.plan.cloudflare_zone_id = self.text("cloudflare_zone_id")


class NetworkScreen(FormScreen):
    SCREEN = "network"
    TITLE = "Networks (ADR 0036)"
    NEXT = "packs"

    def fields(self) -> Iterator[Widget]:
        yield _radio(
            "private_network",
            PRIVATE_NETWORKS,
            self.plan.private_network,
            labels=("hosted tailnet", "join a tailnet", "none", "hosted + joined"),
        )
        yield _hint("private_network")
        yield Label("Tailnets", classes="section")
        with Vertical(id="tailnet-rows"):
            yield from ()
        with Horizontal(id="tailnet-add"):
            yield Button("+ joined network", id="tailnet-add-join")
            yield Button("+ hosted tailnet", id="tailnet-add-hosted")

    async def on_mount(self) -> None:
        if not self.query("#tailnet-rows Input"):
            self.plan.set_tailnets(self.plan.effective_tailnets())
            await self._remount_rows()

    # -- rows ------------------------------------------------------------------

    def _row_widgets(self, index: int, row: "TailnetRow") -> Iterator[Widget]:
        from dokploy_wizard.tui.plan import TailnetRow  # noqa: F401 (typing clarity)

        yield Label(
            f"[bold]network {index + 1}[/bold] — {row.label or row.net_id}",
            classes="field-label",
        )
        yield HintInput("Network id", f"tailnet{index}id", value=row.net_id,
                        hint_field="tailnet_id")
        yield HintInput("Label (optional)", f"tailnet{index}label", value=row.label)
        yield _radio(
            f"tailnet{index}mode",
            ("join", "hosted"),
            row.mode,
            labels=("join an existing tailnet", "hosted by this box (headscale)"),
        )
        yield Checkbox(
            "Control plane reachable from this network (SSH, panel, report)",
            value=row.control_plane,
            id=f"check-tailnet{index}cp",
        )
        yield _hint("tailnet_control_plane")
        yield HintInput("Node hostname", f"tailnet{index}hostname", value=row.hostname,
                        hint_field="tailscale_hostname")
        yield HintInput("Auth key (joined networks)", f"tailnet{index}key",
                        value=row.auth_key, password=True, hint_field="tailnet_auth_key")
        yield HintInput("Advertise tags (csv, tag:…)", f"tailnet{index}tags", value=row.tags,
                        hint_field="tailscale_tags")
        yield Checkbox(
            "Enable Tailscale SSH (joined networks, host daemon only)",
            value=row.enable_ssh,
            id=f"check-tailnet{index}ssh",
        )
        if row.mode == "join":
            # ADR 0037: sign in once, the wizard mints and stores its own
            # credential — the no-paste lane beside the paste lane.
            yield Button("Claim & configure (browser)…", id=f"tailnet-{index}-claim")
        yield Button("Remove network", id=f"tailnet-{index}-remove")

    async def _remount_rows(self) -> None:
        container = self.query_one("#tailnet-rows", Vertical)
        # Textual prunes through the message pump: await the removal or the
        # fresh mount collides with the still-registered ids (DuplicateIds).
        await container.remove_children()
        for index, row in enumerate(self.plan.tailnets):
            container.mount(*list(self._row_widgets(index, row)))

    def _read_rows(self) -> list["TailnetRow"]:
        rows: list[TailnetRow] = []
        for index in range(len(self.plan.tailnets)):
            try:
                rows.append(
                    TailnetRow(
                        net_id=self.text(f"tailnet{index}id"),
                        mode=self.radio_value(f"tailnet{index}mode", "join"),
                        label=self.text(f"tailnet{index}label"),
                        control_plane=self.checked(f"tailnet{index}cp"),
                        hostname=self.text(f"tailnet{index}hostname"),
                        auth_key=self.query_one(
                            f"#input-tailnet{index}key", Input
                        ).value.strip(),
                        tags=self.text(f"tailnet{index}tags"),
                        enable_ssh=self.checked(f"tailnet{index}ssh"),
                    )
                )
            except Exception:  # noqa: BLE001 - widgets may already be gone mid-edit
                continue
        return rows

    # -- events ------------------------------------------------------------------

    @on(Button.Pressed, "#tailnet-add-join")
    async def _add_join(self) -> None:
        await self._mutate_rows(
            lambda rows: rows.append(TailnetRow(net_id=_free_id(rows, "tailnet"), mode="join"))
        )

    @on(Button.Pressed, "#tailnet-add-hosted")
    async def _add_hosted(self) -> None:
        await self._mutate_rows(
            lambda rows: rows.append(
                TailnetRow(net_id=_free_id(rows, "headscale"), mode="hosted",
                           label="Hosted tailnet")
            )
        )

    @on(Button.Pressed)
    async def _remove_row(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id.endswith("-claim"):
            self._start_claim(int(button_id.removeprefix("tailnet-").removesuffix("-claim")))
            return
        if not button_id.endswith("-remove"):
            return
        index = int(button_id.removeprefix("tailnet-").removesuffix("-remove"))
        await self._mutate_rows(
            lambda rows: rows.pop(index) if index < len(rows) else None
        )

    def _start_claim(self, index: int) -> None:
        self.collect()
        rows = self.plan.effective_tailnets()
        if not (0 <= index < len(rows)) or rows[index].mode != "join":
            return
        self.app.push_screen(
            TailscaleClaimScreen(self.plan, rows[index]),
            callback=lambda _ok: self._refill_claimed_key(index),
        )

    def _refill_claimed_key(self, index: int) -> None:
        rows = self.plan.effective_tailnets()
        if 0 <= index < len(rows) and rows[index].auth_key:
            self.query_one(f"#input-tailnet{index}key", Input).value = rows[index].auth_key

    @on(RadioSet.Changed, "#radio-private_network")
    async def _preset_changed(self, event: RadioSet.Changed) -> None:
        button = getattr(event, "button", None)
        if button is None or button.id is None:
            return
        value = button.id.removeprefix("radio-private_network-")
        old = self._read_rows() or list(self.plan.tailnets)
        preset = rows_for_private_network(value)
        for row in preset:  # carry typed credentials from the matching old row
            prior = next((item for item in old if item.mode == row.mode), None)
            if prior is not None:
                row.auth_key, row.hostname = prior.auth_key, prior.hostname
                row.tags, row.enable_ssh = prior.tags, prior.enable_ssh
                row.control_plane, row.label = prior.control_plane, prior.label
        self.plan.private_network = value
        self.plan.set_tailnets(preset)
        await self._remount_rows()

    async def _mutate_rows(self, edit: "Callable[[list[TailnetRow]], object]") -> None:
        rows = self._read_rows() or list(self.plan.tailnets)
        edit(rows)
        self.plan.set_tailnets(rows)
        await self._remount_rows()

    def collect(self) -> None:
        self.plan.private_network = self.radio_value(
            "private_network", self.plan.private_network
        )
        rows = self._read_rows()
        self.plan.set_tailnets(rows if rows else self.plan.tailnets)


def _free_id(existing_rows: list["TailnetRow"], base: str) -> str:
    taken = {row.net_id for row in existing_rows}
    if base not in taken:
        return base
    suffix = 2
    while f"{base}-{suffix}" in taken:
        suffix += 1
    return f"{base}-{suffix}"


class PacksScreen(FormScreen):
    SCREEN = "packs"
    TITLE = "Application packs"
    NEXT = "collaborators"

    def fields(self) -> Iterator[Widget]:
        from dokploy_wizard.packs.catalog import iter_pack_catalog

        yield _hint("packs")
        for pack in iter_pack_catalog():
            if pack.name == "headscale":
                continue  # owned by the private-network screen, as in the guided flow
            yield Checkbox(
                pack.prompt_label,
                value=pack.name in self.plan.packs,
                id=f"pack-{pack.name}",
            )
        yield Static(
            "[dim]Headscale is chosen on the private-network screen. Casdoor and LiteLLM "
            "are shared core: always on, no checkbox (CASDOOR_ENABLED=0 only via edit).[/dim]"
        )

    def collect(self) -> None:
        selected: set[str] = set()
        if any(row.mode == "hosted" for row in self.plan.effective_tailnets()):
            selected.add("headscale")
        for checkbox in self.query(Checkbox):
            if checkbox.id is not None and checkbox.id.startswith("pack-") and checkbox.value:
                selected.add(checkbox.id.removeprefix("pack-"))
        self.plan.packs = selected


class CollaboratorsScreen(FormScreen):
    SCREEN = "collaborators"
    TITLE = "Collaborators to seed"
    NEXT = "ops"

    def fields(self) -> Iterator[Widget]:
        yield _hint("collaborators")
        yield HintInput("Login", "collaborators", hint_field="collaborators", value="")
        yield HintInput(
            "Initial password (blank = stack password)",
            "collaborator_password",
            hint_field="collaborators",
            value="",
            password=True,
        )
        yield Button("Add person", id="add-collaborator")
        yield Static(self._roster_text(), id="roster", markup=True)
        yield Button("Remove last", id="remove-collaborator", variant="error")

    def _roster_text(self) -> str:
        if not self.plan.collaborators:
            return "[dim]No collaborators yet — they can also be added later with modify.[/dim]"
        rows = "\n".join(
            " • {} — [i]{}[/i]".format(
                c.login, "stack password" if not c.password else "password set"
            )
            for c in self.plan.collaborators
        )
        return rows

    @on(Button.Pressed, "#add-collaborator")
    def add_person(self) -> None:
        login = self.text("collaborators").lower()
        if not login:
            return
        password = self.text("collaborator_password")
        self.plan.collaborators = [
            *(c for c in self.plan.collaborators if c.login.lower() != login),
            Collaborator(login=login, password=password),
        ]
        self._refresh_roster()

    @on(Button.Pressed, "#remove-collaborator")
    def remove_last(self) -> None:
        self.plan.collaborators = self.plan.collaborators[:-1]
        self._refresh_roster()

    def _refresh_roster(self) -> None:
        self.query_one("#roster", Static).update(self._roster_text())
        self.query_one("#input-collaborators", Input).value = ""
        self.query_one("#input-collaborator_password", Input).value = ""


class OpsScreen(FormScreen):
    SCREEN = "ops"
    TITLE = "Optional: AI, alerts, and snapshots"
    NEXT = "review"

    def fields(self) -> Iterator[Widget]:
        yield HintInput(
            "AI provider key (optional)", "ai_default_api_key", value="", password=True
        )
        yield HintInput("Alert email (optional)", "alert_email", value=self.plan.alert_email)
        yield _hint("contabo")
        yield HintInput(
            "Contabo client id", "contabo_client_id", hint_field="contabo",
            value=self.plan.contabo_client_id,
        )
        yield HintInput(
            "Contabo client secret", "contabo_client_secret", hint_field="contabo",
            value="", password=True,
        )
        yield HintInput(
            "Contabo sub-user", "contabo_username", hint_field="contabo",
            value=self.plan.contabo_username,
        )
        yield HintInput(
            "Contabo sub-user password", "contabo_password", hint_field="contabo",
            value="", password=True,
        )
        yield Checkbox(
            "No nightly snapshots (manual `snapshot --now` still works)",
            value=self.plan.snapshot_opt_out,
            id="check-snapshot_opt_out",
        )
        yield _hint("snapshot_opt_out")

    def collect(self) -> None:
        key = self.text("ai_default_api_key")
        if key:
            self.plan.ai_default_api_key = key
        self.plan.alert_email = self.text("alert_email")
        for field_name in (
            "contabo_client_id",
            "contabo_client_secret",
            "contabo_username",
            "contabo_password",
        ):
            value = self.text(field_name)
            if value:
                setattr(self.plan, field_name, value)
        self.plan.snapshot_opt_out = self.checked("snapshot_opt_out")


class ReviewScreen(FormScreen):
    SCREEN = "review"
    TITLE = "Review — the env file and the command you are about to run"
    NEXT = ""

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with VerticalScroll():
            yield Static(self.TITLE, id="screen-title", markup=True)
            yield Static(self._crumb(), id="screen-crumb")
            yield Static("", id="screen-errors")
            yield RichLog(id="env-preview", markup=True, wrap=True)
            yield Checkbox(
                "Dry run — write the timestamped env file only; run nothing on any box",
                value=self.plan.dry_run,
                id="check-dry_run",
            )
            with Horizontal(id="actions"):
                yield Button("Back", id="back", disabled=not self.can_pop())
                yield Button("Save .install.env", id="save", variant="success")
                yield Button("Save & Run", id="run", variant="primary")
        yield Footer()

    def on_mount(self) -> None:
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        preview = self.query_one("#env-preview", RichLog)
        preview.clear()
        for error in self.plan.validate():
            preview.write(f"[red]{error.field}: {error.message}[/red]")
        preview.write("")
        for line in masked_env_lines(self.plan.build_raw_env().values):
            preview.write(line)
        preview.write("")
        if self.plan.dry_run:
            preview.write(
                f"[dim]dry run — writes {self.plan.dry_run_env_path().name}, runs nothing[/dim]"
            )
        preview.write(f"[dim]$ {self.plan.argv_preview()}[/dim]")

    def _write_dry_run_artifact(self) -> None:
        artifact = self.plan.write_dry_run_env()
        self.notify(
            f"dry run: wrote {artifact} (0600) — nothing executed",
            severity="information",
        )
        self._refresh_preview()

    @on(Button.Pressed, "#save")
    def save_env(self) -> None:
        self.plan.dry_run = self.query_one("#check-dry_run", Checkbox).value
        errors = self.plan.validate()
        if errors:
            self.show_errors(errors)
            self._refresh_preview()
            return
        if self.plan.dry_run:
            self._write_dry_run_artifact()
            return
        path = self.plan.write_env_file()
        self.notify(f"wrote {path} (0600)", severity="information")
        self._refresh_preview()

    @on(Button.Pressed, "#run")
    def run_plan(self) -> None:
        self.plan.dry_run = self.query_one("#check-dry_run", Checkbox).value
        errors = self.plan.validate()
        if errors:
            self.show_errors(errors)
            self._refresh_preview()
            return
        if self.plan.dry_run:
            self._write_dry_run_artifact()
            return
        path = self.plan.write_env_file()
        self.notify(f"wrote {path} (0600)", severity="information")
        if self.plan.mode == "uninstall":
            # the destructive lane keeps its teeth (ADR 0035): review leads
            # to the typed confirmations, never straight to Run
            self.app.push_screen(
                UninstallConfirmScreen(self.plan), callback=self._after_confirmation
            )
        else:
            self.app.push_screen(RunScreen(self.plan, path))

    def _after_confirmation(self, confirm_path: Path | None) -> None:
        del confirm_path  # a None pop means cancelled; the plan carries the path
        if self.plan.uninstall_confirm_path is None:
            return
        self.app.push_screen(RunScreen(self.plan, self.plan.env_path))


class _ThreadUiMixin:
    """Post to the UI thread whether called from it or from a worker thread."""

    def _ui(self, call: Callable[..., object], *args: object) -> None:
        if threading.current_thread() is threading.main_thread():
            call(*args)
            return
        cast("Screen[object]", self).app.call_from_thread(call, *args)


class UninstallConfirmScreen(_ThreadUiMixin, ModalScreen[Path | None]):
    """Typed confirmations that keep the uninstall gate intact (ADR 0035).

    Reuses the CLI's own validator verbatim: the lines land in a confirm
    file and pass through ``collect_confirmation_lines`` — the exact loader
    ``dokploy-wizard uninstall --confirm-file`` runs — so the TUI can neither
    soften the gate nor drift its rules, and the file rides the same remote
    upload lane the plain CLI uses.
    """

    def __init__(self, plan: InstallPlan) -> None:
        super().__init__()
        self.plan = plan

    def _prompts(self) -> tuple[str, ...]:
        stack = self.plan.resolved_stack_name
        if self.plan.uninstall_mode == "destroy":
            return (
                "1/3 — acknowledge this is destructive",
                "2/3 — state the destroy-data intent",
                f"3/3 — destroy intent plus the environment '{stack}'",
            )
        return (f"the confirmation: uninstall intent, retain data, '{stack}'",)

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-body"):
            yield Static(
                f"[b]Uninstall ({self.plan.uninstall_mode}) of "
                f"'{self.plan.resolved_stack_name}'[/b]",
                id="confirm-title",
                markup=True,
            )
            yield Static(HINTS["uninstall_mode"], classes="field-hint")
            yield Static(
                "A bare yes/ok/confirm is rejected. The lines are validated by the "
                "same loader the CLI's --confirm-file uses, written to a 0600 file "
                "beside the env, and uploaded by the remote lane like any other.",
                classes="field-hint",
            )
            for index, prompt in enumerate(self._prompts()):
                yield Label(prompt, classes="field-label")
                yield Input(id=f"confirm-line-{index}")
            yield Static("", id="confirm-errors")
            with Horizontal(id="confirm-actions"):
                yield Button("Cancel", id="cancel", variant="default")
                yield Button("Confirm", id="confirm", variant="error")

    def on_mount(self) -> None:
        try:
            self.query_one(f"#confirm-line-{len(self._prompts()) - 1}", Input).focus()
        except Exception:
            pass

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#confirm")
    def confirm(self) -> None:
        values = {widget.id: widget.value.strip() for widget in self.query(Input)}
        lines = tuple(
            values.get(f"confirm-line-{index}", "") for index in range(len(self._prompts()))
        )
        if not all(lines):
            self._show_error("Every confirmation line must be typed.")
            return
        path = self.plan.uninstall_confirm_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "\n".join(
            [
                f"# Uninstall ({self.plan.uninstall_mode}) confirmation for "
                f"{self.plan.resolved_stack_name}",
                *lines,
            ]
        ) + "\n"
        path.write_text(body, encoding="utf-8")
        path.chmod(0o600)
        try:
            collect_confirmation_lines(
                non_interactive=True,
                confirm_file=path,
                mode=self.plan.uninstall_mode,
                environment=self.plan.resolved_stack_name,
            )
        except UninstallConfirmationError as error:
            path.unlink(missing_ok=True)
            self._show_error(str(error))
            return
        self.plan.uninstall_confirm_path = path
        self.dismiss(path)

    def _show_error(self, message: str) -> None:
        self.query_one("#confirm-errors", Static).update(f"[red]{message}[/red]")


class PairingScreen(_ThreadUiMixin, ModalScreen[bool]):
    """The Cloudflare device flow inside the app (ADR 0029 B5, ADR 0035).

    The blocking ``cf auth login --device`` runs as a thread worker through
    the ``CfCli(device_run_fn=...)`` seam: the URL and one-time code print on
    the CLI's stderr (measured), so the seam streams them into widgets while
    the CLI polls for consent. The mint itself reuses ``login_for_mint`` and
    ``mint_zone_wizard_token`` verbatim — one device path, no pexpect.
    """

    def __init__(self, plan: InstallPlan) -> None:
        super().__init__()
        self.plan = plan
        self._epoch = 0
        self._proc: subprocess.Popen[str] | None = None
        self._url = ""
        self._browser_opened = False
        self._recheck_only = False

    def compose(self) -> ComposeResult:
        with Vertical(id="pair-body"):
            yield Static("[b]Cloudflare device pairing[/b]", id="pair-title", markup=True)
            yield Static(
                "[bold]Keep [yellow]API Tokens Write[/yellow] ticked[/bold] under "
                "[i]Sensitive scopes[/i] on the consent card — unchecking it 403s "
                "the mint (the one mistake measured on the reference box).",
                id="pair-warning",
                markup=True,
            )
            yield Static("", id="pair-code", markup=True)
            yield Static("", id="pair-status", markup=True)
            with Horizontal(id="pair-actions"):
                yield Button("Reopen the link", id="reopen", disabled=True)
                yield Button("Already approved — mint now", id="recheck")
                yield Button("Cancel", id="cancel", variant="default")

    def on_mount(self) -> None:
        self._restart(recheck_only=False)

    @on(Button.Pressed, "#recheck")
    def recheck(self) -> None:
        self._restart(recheck_only=True)

    @on(Button.Pressed, "#reopen")
    def reopen(self) -> None:
        if self._url:
            webbrowser.open(self._url)

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self._epoch += 1
        self._kill_proc()
        self.dismiss(False)

    def _restart(self, *, recheck_only: bool) -> None:
        self._kill_proc()
        self._epoch += 1
        self._recheck_only = recheck_only
        self._url = ""
        self._browser_opened = False
        self._status("checking the cf session…")
        self.run_worker(self._pair, thread=True, exclusive=True, group="pairing")

    def _kill_proc(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.kill()

    # -- worker lane -------------------------------------------------------------

    def _pair(self) -> None:
        epoch = self._epoch
        try:
            minted = self._mint_lane()
        except Exception as error:  # noqa: BLE001 - the message IS the UI
            if epoch == self._epoch:
                self._status(f"[red]{error}[/red]")
            return
        self.plan.cloudflare_token = minted.token
        self.plan.cloudflare_account_id = minted.account_id
        self.plan.cloudflare_zone_id = minted.zone_id
        if epoch == self._epoch:
            self._ui(self.dismiss, True)

    def _mint_lane(self) -> MintedToken:
        cli = CfCli(device_run_fn=self._stream_device_run)
        if not self._recheck_only:
            login_for_mint(cli, self.plan.root_domain)
        return mint_zone_wizard_token(
            cli,
            stack_name=self.plan.resolved_stack_name,
            root_domain=self.plan.root_domain,
        )

    def _stream_device_run(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> str:
        proc = subprocess.Popen(  # noqa: S603
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=dict(env),
        )
        self._proc = proc
        epoch = self._epoch
        captured: list[str] = []
        code = ""
        assert proc.stderr is not None and proc.stdout is not None
        try:
            for line in proc.stderr:
                captured.append(line)
                if not self._url:
                    url_match = _DEVICE_URL_PATTERN.search(line)
                    if url_match:
                        self._url = url_match.group(0)
                if not code:
                    code_match = _DEVICE_CODE_PATTERN.search(line)
                    if code_match:
                        code = code_match.group(1)
                if self._url and epoch == self._epoch:
                    self._ui(self._show_pairing, code)
            try:
                returncode = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise CfBootstrapError(
                    "the cf device flow timed out (the CLI self-caps at 5 minutes); "
                    "approve the consent card faster or use the paste-a-token lane."
                ) from None
        finally:
            self._proc = None
        if returncode != 0:
            tail = "".join(captured).strip()[-400:]
            raise CfBootstrapError(f"cf device login exited {returncode}: {tail}")
        return ""

    def _show_pairing(self, code: str) -> None:
        try:
            self.query_one("#reopen", Button).disabled = False
            # quoted link target: an unquoted URL trips Textual's markup
            # grammar (the `:` opens what it reads as a nested style)
            self.query_one("#pair-code", Static).update(
                f'Open [link="{self._url}"]{self._url}[/link]'
                + (f"  and enter the code: [b]{code}[/b]" if code else "")
            )
            self.query_one("#pair-status", Static).update(
                "waiting for consent — approve it in the browser, this screen "
                "mints the moment it lands"
            )
        except Exception:
            return
        if not self._browser_opened:
            self._browser_opened = True
            webbrowser.open(self._url)

    def _status(self, text: str) -> None:
        def apply() -> None:
            try:
                self.query_one("#pair-status", Static).update(text)
            except Exception:
                pass

        self._ui(apply)


class TailscaleClaimScreen(_ThreadUiMixin, ModalScreen[bool]):
    """Claim & configure the tailnet inside the app (ADR 0037).

    The disclosure panel is the whole point: a scripted browser that signs
    you in can read like a phishing kit, so the screen states the pinned
    origins, what gets created, where it is stored, and how to revoke it
    BEFORE any window opens. The blocking lane runs as a thread worker
    (Playwright's sync API owns that thread); only redacted receipts
    return.
    """

    def __init__(self, plan: InstallPlan, row: "TailnetRow") -> None:
        super().__init__()
        self.plan = plan
        self.row = row
        self._done = False

    def compose(self) -> ComposeResult:
        with Vertical(id="claim-body"):
            yield Static("[b]Claim & configure your tailnet[/b]", markup=True)
            yield Static(
                "The wizard opens Tailscale's own sign-in page "
                "([link=https://login.tailscale.com]login.tailscale.com[/link]) in a "
                "local browser window. You sign in however you normally do — IdP, OTP, "
                "passkey — the wizard never sees those credentials. "
                "Once signed in, it asks the console itself (same window, same cookies) "
                "to mint one least-privilege OAuth client named [b]dokploy-wizard[/b] "
                "(scopes: devices, auth keys, policy file), repairs the policy so the "
                "advertised tags exist, and writes the client pair into the env file "
                "(0600, operator-side only — it never ships to the box). "
                "Browser profile: [i]~/.dokploy-wizard/[/i]. Revoke anytime: Settings → "
                "Trust credentials in the admin console.",
                id="claim-disclosure",
                markup=True,
            )
            yield Static("", id="claim-status", markup=True)
            with Horizontal(id="claim-actions"):
                yield Button("Cancel", id="cancel", variant="default")

    def on_mount(self) -> None:
        self._status("starting the sign-in window…")
        self.run_worker(self._claim, thread=True, exclusive=True, group="tailscale-claim")

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self._done = True
        self.dismiss(False)

    def _claim(self) -> None:
        try:
            stack_name = self.plan.resolved_stack_name or "stack"
            receipt, oauth = tailnet_claim.run_claim(
                env_values=dict(self.plan.build_raw_env().values),
                tags=tuple(
                    tag.strip() for tag in self.row.tags.split(",") if tag.strip()
                ),
                hostname=self.row.hostname or f"{stack_name}-{self.row.net_id}",
                session_factory=self._session_factory(),
                on_status=self._status,
                mint_auth_key=True,
            )
        except Exception as error:  # noqa: BLE001 - the message IS the UI
            self._status(f"[red]{error}[/red]")
            return
        key = tailnet_claim.take_minted_key(receipt)
        rows = self.plan.effective_tailnets()
        for index, row in enumerate(rows):
            if row is self.row or (row.net_id == self.row.net_id and row.mode == self.row.mode):
                if key:
                    rows[index].auth_key = key
                break
        self.plan.set_tailnets(rows)
        if oauth is not None:
            self.plan.extra.update(oauth.as_env())
        if not self._done:
            self._ui(self.dismiss, True)

    @staticmethod
    def _session_factory() -> tailnet_claim.ConsoleSessionFactory:
        from dokploy_wizard.tailscale.console_browser import make_session_factory

        return make_session_factory()

    def _status(self, text: str) -> None:
        def apply() -> None:
            try:
                self.query_one("#claim-status", Static).update(text)
            except Exception:
                pass

        self._ui(apply)


class RunScreen(_ThreadUiMixin, Screen[None]):
    """Executes the plan's verb through the engine's own entry points.

    Remote: ``remote.main(plan.remote_argv())`` — the bin shim's entry.
    Local: ``run_install_flow`` — the CLI's own flow. stdout/stderr of the
    call are captured line-by-line into the log; nothing here reimplements a
    verb (ADR 0035).
    """

    def __init__(self, plan: InstallPlan, env_path: Path) -> None:
        super().__init__()
        self.plan = plan
        self.env_path = env_path

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Vertical():
            yield Static(
                "[b]Running[/b] — 10–20 min cold is healthy, not stuck (progress "
                "lines are the wizard breathing). Back detaches the view, not the "
                "run: the remote pass keeps converging on the box.",
                id="run-note",
                markup=True,
            )
            yield RichLog(id="run-log", markup=True, wrap=True)
            with Horizontal(id="actions"):
                yield Button("Show box status", id="status", disabled=True)
                yield Button("Back to review", id="back", disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        if self.plan.traffic_mode == "remote":
            self.log_line(f"$ {self.plan.argv_preview()}")
        else:
            self.log_line(
                f"$ dokploy-wizard install --env-file {self.env_path} "
                "(local engine, in-process)"
            )
        self.run_worker(self._execute, thread=True, exclusive=True)

    @on(Button.Pressed, "#back")
    def action_back(self) -> None:
        self.app.pop_screen()

    def log_line(self, line: str) -> None:
        try:
            log = self.query_one("#run-log", RichLog)
            # one write per newline: RichLog soft-wraps long lines and joining
            # the rendered strips would re-split words on wrap boundaries
            for part in line.splitlines() or [""]:
                log.write(part)
        except Exception:
            pass  # detached mid-run: the worker keeps converging without a viewer

    # -- worker lane -------------------------------------------------------------

    def _execute(self) -> None:
        writer = _RunWriter(self)
        rc = 1
        try:
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                if self.plan.traffic_mode == "remote":
                    from dokploy_wizard import remote

                    rc = remote.main(self.plan.remote_argv())
                else:
                    from dokploy_wizard.cli import run_install_flow

                    summary = run_install_flow(
                        env_file=self.env_path,
                        state_dir=self.plan.state_dir,
                        dry_run=False,
                        raw_env=self.plan.build_raw_env(),
                        prompt_for_memory_shortfall=False,
                        enforce_live_run_contamination_check=True,
                    )
                    print(json.dumps(summary, indent=2, sort_keys=True))
                    rc = 0
        except SystemExit as exit_error:  # argparse rejections surface as codes
            code = exit_error.code
            rc = code if isinstance(code, int) else (0 if code is None else 2)
        except Exception as error:  # noqa: BLE001 - the log shows the failure
            writer.write(f"[red]{redact_text(str(error))}[/red]\n")
        finally:
            writer.flush()
        hints: tuple[str, ...] = ()
        if rc == 0 and self.plan.mode in {"install", "proof"}:
            hints = (
                f"rerun any time: dokploy-wizard tui --env-file {self.env_path}",
                "the deploy key beside the env file owns SSH now (ADR 0030): "
                "the root password became optional",
            )
        status_rc: int | None = None
        if rc == 0 and self.plan.mode in _STATUS_MODES:
            status_rc = self._status_pass()
        self._finish(rc, hints, status_rc)

    @on(Button.Pressed, "#status")
    def show_status(self) -> None:
        self.run_worker(self._status_pass, thread=True, exclusive=True, group="status")

    def _inspect_argv(self) -> list[str]:
        if self.plan.traffic_mode == "remote":
            argv = ["inspect-state", str(self.env_path)]
            if self.plan.host:
                argv += ["--host", self.plan.host]
            if self.plan.ssh_password:
                argv += ["--password", self.plan.ssh_password]
            return argv + ["--user", self.plan.ssh_user, "--remote-path", self.plan.remote_path]
        return [
            "inspect-state",
            "--env-file",
            str(self.env_path),
            "--state-dir",
            str(self.plan.state_dir),
        ]

    def _status_pass(self) -> int:
        """Read the box back through the engine's own read-only verb.

        The roster is the result of an install: what exists now, at which
        URL, per the ownership ledger and the applied state — not what the
        plan hoped for.
        """
        out: list[str] = []
        writer = _RunWriter(self, collect=out, echo=False)
        err = _RunWriter(self)
        self.log_line("")
        self.log_line("[b]box status[/b] (inspect-state, read-only)")
        rc = 1
        try:
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(err):
                if self.plan.traffic_mode == "remote":
                    from dokploy_wizard import remote

                    rc = remote.main(self._inspect_argv())
                else:
                    from dokploy_wizard import cli

                    rc = cli.main(self._inspect_argv())
        except SystemExit as exit_error:
            code = exit_error.code
            rc = code if isinstance(code, int) else (0 if code is None else 2)
        except Exception as error:  # noqa: BLE001 - the log shows the failure
            writer.flush()
            err.flush()
            self.log_line(f"[red]{redact_text(str(error))}[/red]")
            return rc
        writer.flush()
        err.flush()
        if rc == 0:
            self._render_status("".join(out))
        else:
            self.log_line(
                "[dim]no persisted state to read (a teardown answer, not a failure)[/dim]"
            )
        return rc

    def _render_status(self, raw: str) -> None:
        try:
            payload = json.loads(raw[raw.index("{") : raw.rindex("}") + 1])
        except ValueError:
            for line in raw.splitlines():
                if line.strip():
                    self.log_line(line)
            return
        hostnames = payload.get("hostnames")
        packs = payload.get("enabled_packs")
        if isinstance(packs, list) and packs:
            self.log_line(f"  packs: {', '.join(sorted(str(pack) for pack in packs))}")
        if isinstance(hostnames, dict):
            for name in sorted(hostnames):
                value = str(hostnames[name])
                url = value if value.startswith("http") else f"https://{value}"
                self.log_line(f"  {name}: {url}")
        dokploy = payload.get("dokploy_url")
        if isinstance(dokploy, str):
            self.log_line(f"  dokploy (control plane): {dokploy}")
        drift = payload.get("live_drift")
        if isinstance(drift, dict) and drift:
            changed = drift.get("changed") or drift.get("drifted") or drift
            self.log_line(f"  live drift: {json.dumps(changed, sort_keys=True)[:160]}")

    def _finish(self, rc: int, hints: Sequence[str], status_rc: int | None = None) -> None:
        def apply() -> None:
            self.log_line(f"[b]exit code {rc}[/b]")
            for hint in hints:
                self.log_line(f"[dim]{hint}[/dim]")
            self.query_one("#back", Button).disabled = False
            success = status_rc == 0 or (
                status_rc is None and rc == 0 and self.plan.mode in _STATUS_MODES
            )
            if success:
                self.query_one("#status", Button).disabled = False

        self._ui(apply)


class _RunWriter:
    """File-like newline splitter feeding the run log from the worker.

    With ``collect`` the raw stream is remembered too (the status pass parses
    the inspect-state JSON out of it).
    """

    def __init__(
        self, screen: RunScreen, collect: list[str] | None = None, *, echo: bool = True
    ) -> None:
        self._screen = screen
        self._collect = collect
        self._echo = echo
        self._buffer = ""

    def write(self, text: str) -> int:
        if self._collect is not None:
            self._collect.append(text)
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            if line.strip() and self._echo:
                self._screen._ui(self._screen.log_line, line)
        return len(text)

    def flush(self) -> None:
        rest = self._buffer.strip()
        self._buffer = ""
        if rest and self._echo:
            self._screen._ui(self._screen.log_line, rest)

    def isatty(self) -> bool:
        return False


class WizardApp(App[None]):
    """The wizard's 2E: assemble a plan, write the env, drive the engine."""

    TITLE = "dokploy-wizard"

    CSS = """
    #screen-title { padding: 1 0 0 0; text-style: bold; }
    #screen-crumb { color: $text-muted; }
    .verb-options { border: round $secondary; padding: 1 2; height: auto; }
    .section { text-style: bold; color: $text-muted; padding: 0 0 1 0; }
    .field { height: auto; padding: 0 0 1 0; }
    .field-label { text-style: bold; }
    .field-hint { color: $text-muted; height: auto; }
    #fields { height: auto; }
    #actions { align-horizontal: right; padding: 1 0; }
    #tailnet-rows { height: auto; }
    #tailnet-add { height: auto; }
    #env-preview, #run-log { height: 1fr; border: round $primary; }
    #run-note { padding: 0 0 1 0; }
    RadioSet { height: auto; }
    """

    BINDINGS = [Binding("ctrl+q", "quit", "Quit", priority=True)]

    # our own registry (App.SCREENS expects zero-arg screens; ours take the plan)
    SCREEN_REGISTRY: dict[str, type[FormScreen]] = {
        "mode": ModeScreen,
        "target": TargetScreen,
        "identity": IdentityScreen,
        "cloudflare": CloudflareScreen,
        "network": NetworkScreen,
        "packs": PacksScreen,
        "collaborators": CollaboratorsScreen,
        "ops": OpsScreen,
        "review": ReviewScreen,
    }

    def __init__(self, plan: InstallPlan | None = None) -> None:
        super().__init__()
        self.plan = plan if plan is not None else InstallPlan()

    def on_mount(self) -> None:
        self.push_screen(ModeScreen(self.plan))

    def screen_by_name(self, name: str) -> type[FormScreen]:
        return self.SCREEN_REGISTRY[name]


def run_tui(env_file: Path | None = None) -> int:
    """Entry point for ``dokploy-wizard tui`` (called lazily by the CLI)."""
    plan = InstallPlan.from_env_file(env_file) if env_file else InstallPlan()
    WizardApp(plan).run()
    return 0
