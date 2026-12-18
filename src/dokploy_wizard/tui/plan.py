"""The framework-free env-builder model behind the TUI (ADR 0035).

The Textual screens only read and write an ``InstallPlan``; turning collected
answers into the wizard's env vocabulary lives here, importable without
textual, so the parity contract — *the TUI is just a front-end over the
existing env-builder, never a second implementation* — is a UI-free unit
test. The mapping mirrors ``cli._prompt_for_initial_install_raw_env`` (the
guided flow) key for key and routes the pack result through the same
``apply_prompt_selection`` the guided flow calls.

This module also carries the option surface itself (ADR 0039): ``SCREEN_SPECS``
enumerates every screen and every option the installer asks for. The Textual
screens satisfy it (a parity test walks the specs against the real widgets) and
the web front-end in ``webui/`` is *generated* from it, so the two UIs can
never offer different questions. Adding an option means adding a spec here —
the test fails for both front-ends until each renders it.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from dokploy_wizard.core.models import COLLABORATOR_PASSWORD_PREFIX
from dokploy_wizard.packs.catalog import iter_pack_catalog
from dokploy_wizard.packs.prompts import PromptSelection, apply_prompt_selection
from dokploy_wizard.state.env import derive_stack_name_from_root_domain, parse_env_file
from dokploy_wizard.state.models import RawEnvInput

if TYPE_CHECKING:
    from dokploy_wizard.state.models import Tailnet

MODES: tuple[str, ...] = (
    "install",
    "proof",
    "modify",
    "snapshot",
    "uninstall",
)
TRAFFIC_MODES: tuple[str, ...] = ("remote", "local")
PRIVATE_NETWORKS: tuple[str, ...] = ("headscale", "tailscale", "none", "both")
SNAPSHOT_VERBS: tuple[str, ...] = ("status", "now")
UNINSTALL_MODES: tuple[str, ...] = ("retain", "destroy")

# The shipped example env's selection (PACKS=seaweedfs,coder,gitea): what the
# pack picker starts with. HeadScale is deliberately not here — the private
# network screen owns it, exactly as the guided flow does.
# The web/TUI starting selection: the four packs a normal box wants on day
# one (storage, files, git, dev workspaces). Matrix/Moodle/DocuSeal ride
# unticked; headscale is deliberately not here — the private-network screen
# owns it, exactly as the guided flow does.
DEFAULT_PACKS: frozenset[str] = frozenset({"seaweedfs", "filex", "gitea", "coder"})

_MODIFIABLE_MODES = frozenset({"modify", "snapshot", "uninstall"})

_LOGIN_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\Z")

def generate_credential(*, prefix: str) -> str:
    """The wizard's generated-secret shape (``dw-<token>`` family).

    Mirrors ``packs.prompts._generate_credential`` on purpose: a TUI-minted
    credential is indistinguishable from a guided-flow one.
    """
    return f"{prefix}-{secrets.token_urlsafe(12)}"


# keys whose *values* are secrets: review renders their shape, never contents
_SECRET_MARKERS = ("PASSWORD", "TOKEN", "SECRET", "KEY")
_GENERATED_PREFIXES = ("seaweed-secret-", "seaweed-", "dw-")  # longest first


def secret_shape(key: str, value: str) -> str:
    """The masked display form of one env value (secret values as shape only)."""
    if not any(marker in key for marker in _SECRET_MARKERS):
        return value
    if not value:
        return '""'  # declared-but-blank (the ADR 0016 stack-password shape)
    return next(
        (f"{prefix}<token>" for prefix in _GENERATED_PREFIXES if value.startswith(prefix)),
        f"<{len(value)} chars>",
    )


def masked_env_lines(values: dict[str, str]) -> list[str]:
    """Review-screen rendering: secret values appear as shape, never verbatim."""
    return [f"{key}={secret_shape(key, value)}" for key, value in sorted(values.items())]


@dataclass(frozen=True)
class Collaborator:
    """One named person seeded at create-time (ADR 0016)."""

    login: str
    password: str = ""  # empty = seeded with the stack password

    @property
    def env_key(self) -> str:
        return COLLABORATOR_PASSWORD_PREFIX + self.login.upper().replace("-", "_")


@dataclass(frozen=True)
class FieldError:
    """A validation failure bound to the screen/field that owns it."""

    screen: str
    field: str
    message: str


@dataclass
class TailnetRow:
    """One tailnet in the plan (ADR 0036): the widget-backed mutable row."""

    net_id: str
    mode: str  # join | hosted
    label: str = ""
    control_plane: bool = True
    hostname: str = ""
    auth_key: str = ""  # join mode; empty = hydrated value absent and none typed
    tags: str = ""  # raw csv typed by the operator ("tag:a,tag:b")
    enable_ssh: bool = False
    # Advanced policy-lane knobs (ADR 0036 addendum): carried raw so a TUI
    # re-save never silently drops keys an operator set in the env file by
    # hand; the network screen simply does not render them.
    ssh_users: str = ""  # raw csv ("root,admin"); empty = the documented default
    policy_json: str = ""  # operator POLICY_JSON override, verbatim

    def env_entry(self, *, stack_name: str) -> "Tailnet":
        """The state-layer entry for this row (shared vocabulary, no copy)."""
        from dokploy_wizard.state.models import Tailnet  # noqa: F811 (runtime import)

        tags = tuple(sorted(item.strip() for item in self.tags.split(",") if item.strip()))
        return Tailnet(
            net_id=self.net_id,
            mode=self.mode,
            label=self.label or self.net_id,
            control_plane=self.control_plane,
            hostname=self.hostname or f"{stack_name}-{self.net_id}",
            auth_key=self.auth_key or None,
            tags=tags,
            enable_ssh=self.enable_ssh,
            ssh_users=(
                tuple(sorted({i.strip() for i in self.ssh_users.split(",") if i.strip()}))
                or ("root",)
            ),
            policy_json=self.policy_json.strip() or None,
        )


def rows_for_private_network(value: str) -> list[TailnetRow]:
    """The preset rows a private-network radio answer selects (ADR 0036)."""
    if value == "headscale":
        return [TailnetRow(net_id="headscale", mode="hosted", label="Hosted tailnet")]
    if value == "tailscale":
        return [TailnetRow(net_id="tailscale", mode="join", label="My tailnet")]
    if value == "both":
        return [
            TailnetRow(net_id="tailscale", mode="join", label="My tailnet"),
            TailnetRow(net_id="headscale", mode="hosted", label="Hosted tailnet"),
        ]
    return []


def _hydrate_tailnet_rows(values: dict[str, str]) -> list[TailnetRow]:
    """Pop the tailnet env keys (either format) back into editable rows."""
    from dokploy_wizard.tailnets import env_field_for, normalize_net_id

    legacy = {
        key: values.pop(key, "")
        for key in (
            "TAILSCALE_AUTH_KEY",
            "TAILSCALE_HOSTNAME",
            "TAILSCALE_ENABLE_SSH",
            "TAILSCALE_TAGS",
            "TAILSCALE_SUBNET_ROUTES",
        )
    }
    raw_list = values.pop("TAILNETS", "")
    per_net: dict[str, dict[str, str]] = {}
    for key in [key for key in values if key.startswith("TAILNET_")]:
        parts = key.split("_")
        suffix = "_".join(parts[2:])
        # ids map to env segments via the same replace; re-derive from the
        # list rather than guess-splitting ambiguous underscores.
        matched = False
        for candidate in raw_list.split(","):
            candidate = candidate.strip()
            if candidate and env_field_for(candidate, suffix) == key:
                per_net.setdefault(candidate, {})[suffix] = values.pop(key)
                matched = True
                break
        if not matched:
            values.pop(key, None)  # orphan key from a dropped id
    rows: list[TailnetRow] = []
    for raw_id in raw_list.split(","):
        try:
            net_id = normalize_net_id(raw_id)
        except Exception:  # noqa: BLE001 - a broken id lands as an editable row, not a crash
            continue
        fields = per_net.get(net_id, {})
        rows.append(
            TailnetRow(
                net_id=net_id,
                mode=fields.get("MODE", "join"),
                label=fields.get("LABEL", ""),
                control_plane=fields.get("CONTROL_PLANE", "true").lower() != "false",
                hostname=fields.get("HOSTNAME", ""),
                auth_key=fields.get("AUTH_KEY", ""),
                tags=fields.get("TAGS", ""),
                enable_ssh=fields.get("ENABLE_SSH", "false").lower() == "true",
                ssh_users=fields.get("SSH_USERS", ""),
                policy_json=fields.get("POLICY_JSON", ""),
            )
        )
    if not rows and (legacy["TAILSCALE_AUTH_KEY"] or legacy["TAILSCALE_HOSTNAME"]):
        # ADR 0036 compatibility: a pre-list env file hydrates to the one
        # joined row its legacy block describes — rerunning the TUI over a
        # live box moves it onto the list model without losing the key.
        rows.append(
            TailnetRow(
                net_id="tailscale",
                mode="join",
                label="My tailnet",
                hostname=legacy["TAILSCALE_HOSTNAME"],
                auth_key=legacy["TAILSCALE_AUTH_KEY"],
                tags=legacy["TAILSCALE_TAGS"],
                enable_ssh=legacy["TAILSCALE_ENABLE_SSH"].lower() == "true",
            )
        )
    return rows


@dataclass
class InstallPlan:
    """Every answer the TUI collects, plus the env-file location it writes.

    Field defaults mirror the guided flow's defaults so a plan accepted with
    bare Enters produces the same env the plain ``input()`` flow would.
    """

    mode: str = "install"
    traffic_mode: str = "remote"

    # --- target box (remote lane) -------------------------------------------
    host: str = ""
    ssh_user: str = "root"
    ssh_password: str = ""
    remote_path: str = "/root/dokploy-wizard"

    # --- where the plan lands locally ---------------------------------------
    env_path: Path = Path(".install.env")
    state_dir: Path = Path(".dokploy-wizard-state")

    # --- identity ------------------------------------------------------------
    root_domain: str = ""
    stack_name: str = ""  # empty = derived from root_domain
    dokploy_subdomain: str = "dokploy"
    dokploy_admin_email: str = "admin@example.com"
    dokploy_admin_password: str = ""  # empty = generated at build time

    # --- cloudflare ----------------------------------------------------------
    cloudflare_token: str = ""
    cloudflare_account_id: str = ""
    cloudflare_zone_id: str = ""

    # --- private network ------------------------------------------------------
    # ADR 0036: the radio answer stays as a preset selector; ``tailnets`` is
    # the live list (one row per network, ``[]`` = "preset, not edited").
    # ``effective_tailnets()`` folds the two into the single truth screens
    # and the env writer use.
    private_network: str = "headscale"
    tailnets: list[TailnetRow] = field(default_factory=list)

    # --- packs & people --------------------------------------------------------
    packs: set[str] = field(default_factory=lambda: set(DEFAULT_PACKS))
    collaborators: list[Collaborator] = field(default_factory=list)

    # --- optional ops ----------------------------------------------------------
    ai_default_api_key: str = ""
    alert_email: str = ""
    contabo_client_id: str = ""
    contabo_client_secret: str = ""
    contabo_username: str = ""
    contabo_password: str = ""
    snapshot_opt_out: bool = False

    # --- verb options ------------------------------------------------------------
    dry_run: bool = False  # review: write the env file only, run nothing
    strict_idempotency: bool = False  # proof
    # view state (never an env key): the simple/advanced half of both UIs
    # (ADR 0039 12-17 pass) — advanced=True reveals every expert knob
    advanced: bool = False
    snapshot_verb: str = "status"  # snapshot
    uninstall_mode: str = "retain"  # uninstall
    # written by the uninstall confirmation screen beside the env file; the
    # Run screen only ever reaches uninstall with it set
    uninstall_confirm_path: Path | None = None

    # keys carried through from a hydrated env file the plan does not model
    extra: dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------------ derived

    @property
    def resolved_stack_name(self) -> str:
        if self.stack_name:
            return self.stack_name
        if self.root_domain:
            return derive_stack_name_from_root_domain(self.root_domain)
        return ""

    def selected_packs(self) -> tuple[str, ...]:
        """PACKS csv membership — headscale rides ENABLE_HEADSCALE instead."""
        return tuple(sorted(self.packs - {"headscale"}))

    def prompt_selection(self) -> PromptSelection:
        """The same PromptSelection shape the guided flow hands the engine."""
        secrets_map = self.seaweedfs_credentials()
        return PromptSelection(
            selected_packs=self.selected_packs(),
            disabled_packs=(),
            seaweedfs_access_key=secrets_map.get("SEAWEEDFS_ACCESS_KEY"),
            seaweedfs_secret_key=secrets_map.get("SEAWEEDFS_SECRET_KEY"),
            generated_secrets=dict(sorted(secrets_map.items())),
        )

    def effective_tailnets(self) -> list[TailnetRow]:
        """The live list, or the radio's preset when untouched (ADR 0036)."""
        if self.tailnets:
            return list(self.tailnets)
        return rows_for_private_network(self.private_network)

    def set_tailnets(self, rows: list[TailnetRow]) -> None:
        # An emptied list reads back as the radio preset; when the operator
        # deletes every row, sync the radio to "none" so the preset can't
        # resurrect what was just removed.
        self.tailnets = list(rows)
        if not rows:
            self.private_network = "none"

    def seaweedfs_credentials(self) -> dict[str, str]:
        """Generated when storage is selected and no key exists yet.

        An explicit value (typed, or hydrated from an existing env file) is
        reused verbatim — rerunning the TUI over a live env must not mint a
        second set and drift the bucket credentials (the ADR 0005
        rotate-through-the-operator rule).
        """
        if "seaweedfs" not in self.packs:
            return {}
        existing = self.extra.get("SEAWEEDFS_ACCESS_KEY", "")
        existing_secret = self.extra.get("SEAWEEDFS_SECRET_KEY", "")
        if existing and existing_secret:
            return {
                "SEAWEEDFS_ACCESS_KEY": existing,
                "SEAWEEDFS_SECRET_KEY": existing_secret,
            }
        minted = {
            "SEAWEEDFS_ACCESS_KEY": generate_credential(prefix="seaweed"),
            "SEAWEEDFS_SECRET_KEY": generate_credential(prefix="seaweed-secret"),
        }
        # sticky: keep the mint on the plan so a second build (review rerender)
        # shows and writes exactly what the first one promised
        self.extra.update(minted)
        return minted

    # ------------------------------------------------------------------ building

    def build_raw_env(self) -> RawEnvInput:
        """The env mapping, produced through the engine's own pack lane."""
        rows = self.effective_tailnets()
        enable_headscale = any(row.mode == "hosted" for row in rows)
        enable_tailscale = any(row.mode == "join" for row in rows)
        admin_password = self.dokploy_admin_password or generate_credential(prefix="dw")
        self.dokploy_admin_password = admin_password

        values: dict[str, str] = dict(self.extra)
        values.update(
            {
                "ROOT_DOMAIN": self.root_domain,
                "DOKPLOY_SUBDOMAIN": self.dokploy_subdomain or "dokploy",
                "DOKPLOY_ADMIN_EMAIL": self.dokploy_admin_email,
                "DOKPLOY_ADMIN_PASSWORD": admin_password,
                "ENABLE_HEADSCALE": "true" if enable_headscale else "false",
                "ENABLE_TAILSCALE": "true" if enable_tailscale else "false",
            }
        )
        # Optional-by-shape keys ride only when the operator actually has a
        # value: an empty CLOUDFLARE_TOKEN= is a wrong answer, not "absent".
        # (Collaborator roster keys are the deliberate exception — presence
        # declares the person, emptiness selects the stack password.)
        optional = {
            "STACK_NAME": self.resolved_stack_name,
            "CLOUDFLARE_API_TOKEN": self.cloudflare_token,
            "CLOUDFLARE_ACCOUNT_ID": self.cloudflare_account_id,
            "CLOUDFLARE_ZONE_ID": self.cloudflare_zone_id,
        }
        values.update({key: value for key, value in optional.items() if value})
        # ADR 0036: the legacy TAILSCALE_* block is never emitted by the TUI
        # anymore — the per-net keys are the writer — but it is always
        # dropped, so a plan that once joined via the legacy keys rewrites
        # cleanly onto the list model.
        for key in (
            "TAILSCALE_AUTH_KEY",
            "TAILSCALE_HOSTNAME",
            "TAILSCALE_ENABLE_SSH",
            "TAILSCALE_TAGS",
            "TAILSCALE_SUBNET_ROUTES",
        ):
            values.pop(key, None)
        for key in [key for key in values if key.startswith("TAILNET")]:
            values.pop(key, None)
        if rows:
            from dokploy_wizard.tailnets import tailnet_env_lines

            entries = [
                row.env_entry(stack_name=self.resolved_stack_name or "stack") for row in rows
            ]
            values.update(tailnet_env_lines(tuple(entries)))
        if self.ai_default_api_key:
            values["AI_DEFAULT_API_KEY"] = self.ai_default_api_key
        if self.alert_email:
            values["WIZARD_ALERT_EMAIL"] = self.alert_email
        if self.traffic_mode == "remote" and self.host:
            values["VPS_HOST"] = self.host
            if self.ssh_password:
                values["VPS_ROOT_PASSWORD"] = self.ssh_password
        contabo = {
            "CONTABO_API_CLIENT_ID": self.contabo_client_id,
            "CONTABO_API_CLIENT_SECRET": self.contabo_client_secret,
            "CONTABO_API_USERNAME": self.contabo_username,
            "CONTABO_API_PASSWORD": self.contabo_password,
        }
        if all(contabo.values()):
            values.update(contabo)
            if self.snapshot_opt_out:
                values["SNAPSHOT_AUTO_BACKUP"] = "false"
        for collaborator in self.collaborators:
            values[collaborator.env_key] = collaborator.password
        raw_env = RawEnvInput(format_version=1, values=values)
        return apply_prompt_selection(raw_env, self.prompt_selection())

    def env_lines(self) -> list[str]:
        return [f"{key}={value}" for key, value in sorted(self.build_raw_env().values.items())]

    def write_env_file(self) -> Path:
        """Write the env file in the guided flow's shape (sorted, 0600)."""
        path = self.env_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(self.env_lines()) + "\n", encoding="utf-8")
        path.chmod(0o600)
        return path

    # ------------------------------------------------------------------ hydrate

    @classmethod
    def from_env_file(cls, path: Path) -> "InstallPlan":
        """Load an operator's existing env file back into an editable plan.

        Every key the plan does not model survives verbatim in ``extra`` and
        re-emits on the next write — the TUI modify path can never silently
        drop keys it has no widget for.
        """
        raw_env = parse_env_file(path)
        values = dict(raw_env.values)
        plan = cls(env_path=path)
        plan.stack_name = values.pop("STACK_NAME", "")
        plan.root_domain = values.pop("ROOT_DOMAIN", "")
        plan.dokploy_subdomain = values.pop("DOKPLOY_SUBDOMAIN", "dokploy")
        plan.dokploy_admin_email = values.pop("DOKPLOY_ADMIN_EMAIL", "admin@example.com")
        plan.dokploy_admin_password = values.pop("DOKPLOY_ADMIN_PASSWORD", "")
        plan.cloudflare_token = values.pop("CLOUDFLARE_API_TOKEN", "")
        plan.cloudflare_account_id = values.pop("CLOUDFLARE_ACCOUNT_ID", "")
        plan.cloudflare_zone_id = values.pop("CLOUDFLARE_ZONE_ID", "")
        enable_headscale = values.pop("ENABLE_HEADSCALE", "false").lower() == "true"
        enable_tailscale = values.pop("ENABLE_TAILSCALE", "false").lower() == "true"
        plan.tailnets = _hydrate_tailnet_rows(values)
        # ADR 0036: the pack flags hydrate into rows so the next write keeps
        # every network the box runs — a flag with no row means that network
        # exists (server-only headscale, or a join whose key sits in the key
        # lane) and gets a row on the list model.
        if enable_headscale and not any(row.mode == "hosted" for row in plan.tailnets):
            plan.tailnets.append(
                TailnetRow(net_id="headscale", mode="hosted", label="Hosted tailnet")
            )
        if enable_tailscale and not any(row.mode == "join" for row in plan.tailnets):
            plan.tailnets.append(TailnetRow(net_id="tailscale", mode="join", label="My tailnet"))
        if plan.tailnets:
            hosted = any(row.mode == "hosted" for row in plan.tailnets)
            joined = any(row.mode == "join" for row in plan.tailnets)
            plan.private_network = (
                "both"
                if hosted and joined
                else "tailscale"
                if joined
                else "headscale"
                if hosted
                else "none"
            )
        else:
            plan.private_network = (
                "both"
                if enable_tailscale and enable_headscale
                else "tailscale"
                if enable_tailscale
                else "headscale"
                if enable_headscale
                else "none"
            )
        packs_csv = values.pop("PACKS", "")
        packs = {item.strip() for item in packs_csv.split(",") if item.strip()}
        if enable_headscale:
            packs.add("headscale")
        for pack in iter_pack_catalog():
            flag_value = values.pop(pack.env_flag, None)
            if flag_value is None:
                continue
            # A legacy flag folds into the canonical PACKS entry; the
            # deprecated ones must not be re-emitted (the resolver warns).
            if flag_value.lower() == "true":
                packs.add(pack.name)
            else:
                packs.discard(pack.name)
        plan.packs = packs
        plan.ai_default_api_key = values.pop("AI_DEFAULT_API_KEY", "")
        # AI_DEFAULT_BASE_URL is derived downstream when absent, but a typed
        # value stays verbatim in extra — the modifier drops nothing it has
        # no widget for (measured: the proof env carries provider keys, SMTP
        # lines, TZ, and the alert heartbeat that no screen owns).
        plan.alert_email = values.pop("WIZARD_ALERT_EMAIL", "")
        plan.host = values.pop("VPS_HOST", "")
        plan.ssh_password = values.pop("VPS_ROOT_PASSWORD", "")
        plan.contabo_client_id = values.pop("CONTABO_API_CLIENT_ID", "")
        plan.contabo_client_secret = values.pop("CONTABO_API_CLIENT_SECRET", "")
        plan.contabo_username = values.pop("CONTABO_API_USERNAME", "")
        plan.contabo_password = values.pop("CONTABO_API_PASSWORD", "")
        plan.snapshot_opt_out = values.pop("SNAPSHOT_AUTO_BACKUP", "true").lower() == "false"
        collaborators: list[Collaborator] = []
        for key in sorted(values):
            if key.startswith(COLLABORATOR_PASSWORD_PREFIX):
                login = key[len(COLLABORATOR_PASSWORD_PREFIX) :].lower().replace("_", "-")
                collaborators.append(Collaborator(login=login, password=values.pop(key)))
        plan.collaborators = collaborators
        # legacy ENABLE_* flags and generated keys: remember them for reuse,
        # but they are re-emitted from plan state, not verbatim
        for key in ("SEAWEEDFS_ACCESS_KEY", "SEAWEEDFS_SECRET_KEY"):
            if key in values:
                plan.extra[key] = values.pop(key)
        plan.extra.update(values)
        return plan

    # ------------------------------------------------------------------ validate

    def validate(self) -> tuple[FieldError, ...]:
        """Every rule the screens enforce, in one framework-free pass.

        Screen-local validation (the ``Next`` gate) calls this and filters by
        ``screen``; the review screen lists all of it.
        """
        errors: list[FieldError] = []

        def add(screen: str, field: str, message: str) -> None:
            errors.append(FieldError(screen=screen, field=field, message=message))

        if self.mode not in MODES:
            add("mode", "mode", f"Unknown mode {self.mode!r}; expected one of {MODES}.")
        if self.mode in _MODIFIABLE_MODES and self.traffic_mode == "local":
            add("mode", "traffic_mode", f"{self.mode} is remote-only today (v1).")
        if self.traffic_mode == "remote":
            if not self.host:
                add("target", "host", "The box's IPv4 (VPS_HOST) is required for the remote lane.")
            if self.mode == "install" and not self.ssh_password:
                add(
                    "target",
                    "ssh_password",
                    "The root password is needed until first login installs the deploy key "
                    "(ADR 0030); modify/snapshot lanes can run key-only.",
                )
        if self.mode in {"install", "proof"} or self.root_domain:
            if not self.root_domain:
                add("identity", "root_domain", "The zone you own (e.g. example.com) is required.")
            elif not re.fullmatch(r"[A-Za-z0-9.-]+", self.root_domain) or "." not in (
                self.root_domain
            ):
                add("identity", "root_domain", "Expected a bare zone name like example.com.")
            if self.mode == "install" or self.cloudflare_token or self.cloudflare_account_id:
                if not self.cloudflare_token:
                    add(
                        "cloudflare",
                        "cloudflare_token",
                        "Paste a Zone-DNS-Edit token or mint one with the device flow.",
                    )
                if not self.cloudflare_account_id:
                    add(
                        "cloudflare",
                        "cloudflare_account_id",
                        "Account ID: dash → any account page → the API section.",
                    )
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", self.dokploy_admin_email):
                add("identity", "dokploy_admin_email", "Expected a valid email address.")
        if self.private_network not in PRIVATE_NETWORKS:
            add("network", "private_network", f"Expected one of {PRIVATE_NETWORKS}.")
        rows = self.effective_tailnets()
        seen_ids: set[str] = set()
        for index, row in enumerate(rows):
            field = f"tailnet-{index}"
            try:
                from dokploy_wizard.tailnets import normalize_net_id

                normalize_net_id(row.net_id)
            except Exception:  # noqa: BLE001 - StateValidationError travels as text
                add(
                    "network",
                    f"{field}-id",
                    "Ids are lowercase letters/digits with inner dashes, max 24 chars.",
                )
            if row.net_id in seen_ids:
                add("network", f"{field}-id", f"Duplicate tailnet id {row.net_id!r}.")
            seen_ids.add(row.net_id)
            if row.mode not in ("join", "hosted"):
                add("network", f"{field}-mode", f"Unknown tailnet mode {row.mode!r}.")
            if row.mode == "join":
                if self.mode in ("install", "proof") and not row.auth_key:
                    add(
                        "network",
                        f"{field}-auth-key",
                        "An auth key (admin console → Keys; reusable keys let the "
                        "wizard re-login unattended) is required to join.",
                    )
                if not row.hostname:
                    add("network", f"{field}-hostname", "Pick the name this node joins as.")
        if sum(1 for row in rows if row.mode == "hosted") > 1:
            add(
                "network",
                "tailnets",
                "One hosted tailnet max — the headscale pack is a single server.",
            )
        if rows and not any(row.control_plane for row in rows):
            add(
                "network",
                "tailnets",
                "At least one network must carry the control plane (SSH, panel, "
                "report) or nothing is left to get into the box.",
            )
        unknown = self.packs - {pack.name for pack in iter_pack_catalog()}
        if unknown:
            add("packs", "packs", f"Unknown pack(s): {sorted(unknown)}.")
        seen_logins: set[str] = set()
        for collaborator in self.collaborators:
            login = collaborator.login
            if not _LOGIN_PATTERN.match(login):
                add(
                    "collaborators",
                    "collaborators",
                    f"Login {login!r}: alphanumeric with inner dashes (the env key "
                    "upper-cases it).",
                )
            if login.lower() in seen_logins:
                add("collaborators", "collaborators", f"Duplicate collaborator login {login!r}.")
            seen_logins.add(login.lower())
        contabo = (
            self.contabo_client_id,
            self.contabo_client_secret,
            self.contabo_username,
            self.contabo_password,
        )
        if any(contabo) and not all(contabo):
            add(
                "ops",
                "contabo",
                "All four Contabo credential keys together (the instance is auto-discovered), "
                "or none.",
            )
        if self.mode == "snapshot" and self.snapshot_verb not in SNAPSHOT_VERBS:
            add("mode", "snapshot_verb", f"Expected one of {SNAPSHOT_VERBS}.")
        if self.mode == "uninstall" and self.uninstall_mode not in UNINSTALL_MODES:
            add("mode", "uninstall_mode", f"Expected one of {UNINSTALL_MODES}.")
        return tuple(errors)

    def screen_errors(self, screen: str) -> tuple[FieldError, ...]:
        return tuple(error for error in self.validate() if error.screen == screen)

    def can_advance(self, screen: str) -> bool:
        return not self.screen_errors(screen)

    # ------------------------------------------------------------------ remote argv

    def adopt(self, other: "InstallPlan") -> None:
        """In-place load: copy every field of ``other`` into this plan.

        The web front-end hands one long-lived ``InstallPlan`` to every lane;
        the profiles dropdown replaces its contents without rebinding anyone's
        reference (ADR 0039 12-17 pass).
        """
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(other, name))

    def remote_argv(self) -> list[str]:
        """The exact ``dokploy-wizard-remote`` argv for this plan's verb.

        The Run screen feeds this to ``remote.main`` — the same entry point
        the bin shim execs, so the TUI cannot drift from the helper.
        """
        argv = [self.mode, str(self.env_path)]
        if self.traffic_mode == "remote":
            if self.host:
                argv += ["--host", self.host]
            if self.ssh_password:
                argv += ["--password", self.ssh_password]
            argv += ["--user", self.ssh_user, "--remote-path", self.remote_path]
        if self.mode == "proof" and self.strict_idempotency:
            argv.append("--strict-idempotency")
        if self.mode == "snapshot":
            argv.append("--now" if self.snapshot_verb == "now" else "--status")
        if self.mode == "uninstall":
            argv.append("--destroy-data" if self.uninstall_mode == "destroy" else "--retain-data")
            if self.uninstall_confirm_path is not None:
                argv += ["--confirm-file", str(self.uninstall_confirm_path)]
        return argv

    def dry_run_env_path(self, *, now: datetime | None = None, source: str = "tui") -> Path:
        """The dry-run artifact's name: domain + run timestamp + UI provenance.

        ``install-<domain>-<UTC compact timestamp>-<source>.env`` (e.g.
        ``install-example.com-20261215T193020Z-tui.env``; the web front-end
        passes ``source="web"``, ADR 0039), written beside the env path so a
        dry run never overwrites a live env file.
        """
        stamp = (now or datetime.now(tz=UTC)).strftime("%Y%m%dT%H%M%SZ")
        domain = re.sub(r"[^A-Za-z0-9.-]+", "-", self.root_domain or "no-domain")
        return self.env_path.parent / f"install-{domain}-{stamp}-{source}.env"

    def write_dry_run_env(self, *, now: datetime | None = None, source: str = "tui") -> Path:
        """The same env, the same 0600, a name that says where it came from."""
        path = self.dry_run_env_path(now=now, source=source)
        stamp = (now or datetime.now(tz=UTC)).isoformat(timespec="seconds")
        lines = [
            f"# written by dokploy-wizard {source} (dry run) at {stamp}",
            f"# domain {self.root_domain} · stack {self.resolved_stack_name} · nothing executed",
            *self.env_lines(),
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        path.chmod(0o600)
        return path

    def uninstall_confirm_file_path(self) -> Path:
        """The typed confirmations ride beside the env file (0600)."""
        return self.env_path.parent / f"{self.env_path.stem}.uninstall.confirm"

    def argv_preview(self) -> str:
        """Display form of ``remote_argv()``: never the root password."""
        argv = self.remote_argv()
        if "--password" in argv:
            index = argv.index("--password")
            argv[index + 1] = f"<{len(argv[index + 1])} chars>"
        return " ".join(["dokploy-wizard-remote", *argv])


# ---------------------------------------------------------------------- options
#
# ADR 0039: the option surface as data. Both front-ends — the Textual screens
# and the generated web installer — read their questions from ``SCREEN_SPECS``.
# A parity test walks the specs against the TUI widgets (ids, choice labels,
# hint keys) and against the rendered web form, so an option added on one side
# fails CI until the other renders it too.
#
# The 12-17 pass adds the SIMPLE/ADVANCED split: every option carries
# ``advanced``, and the default view hides the expert knobs (both UIs hide
# them the same way, because the flag lives here, not in either front-end).
# Two kinds carry the new top-of-page lanes: ``profiles`` (pick a previous
# ``.install*.env`` config or start a new one — a selector, so it writes no
# plan attribute) and ``check-mode`` (the Update checkbox: ticked = modify an
# existing stack, unticked = fresh install; it drives the ``mode`` attribute,
# with the advanced radio winning whenever it names a verb beyond install).


@dataclass(frozen=True)
class RowFieldSpec:
    """One input inside a repeatable row (tailnet row, collaborator roster)."""

    key: str  # attribute on TailnetRow / Collaborator
    name: str  # form name / widget-id infix (``tailnet{index}{name}`` for
    # row-scoped kinds, the bare name for flat ones like the roster)
    kind: str  # text | password | check | radio
    label: str
    choices: tuple[str, ...] = ()
    choice_labels: tuple[str, ...] = ()
    hint: str = ""
    advanced: bool = False

    @property
    def shown_labels(self) -> tuple[str, ...]:
        return self.choice_labels or self.choices


@dataclass(frozen=True)
class OptionSpec:
    """One question the installer asks, with everything both UIs render."""

    key: str  # InstallPlan attribute, or the pseudo-key of a composite widget
    kind: str  # text | password | check | check-mode | radio | profiles | bundle
    # | rows | packs | roster | review | action
    label: str
    choices: tuple[str, ...] = ()  # radio values / pack names, in render order
    choice_labels: tuple[str, ...] = ()  # display text (default: the values)
    hint: str = ""  # HINTS key; empty = no provenance line (actions)
    note: str = ""  # dim footnote under the widget (pack-picker shape)
    actions: tuple[str, ...] = ()  # buttons this option owns (one each)
    row_fields: tuple[RowFieldSpec, ...] = ()  # kinds rows/roster/packs-payload
    carry: tuple[str, ...] = ()  # row attributes carried, never rendered
    advanced: bool = False  # simple view hides this control

    @property
    def shown_labels(self) -> tuple[str, ...]:
        return self.choice_labels or self.choices


@dataclass(frozen=True)
class ScreenSpec:
    """One installer screen: title plus the options it owns, in order."""

    name: str
    title: str
    options: tuple[OptionSpec, ...]

    def option(self, key: str) -> OptionSpec:
        for spec in self.options:
            if spec.key == key:
                return spec
        raise KeyError(f"screen {self.name!r} has no option {key!r}")


SCREEN_SPECS: tuple[ScreenSpec, ...] = (
    ScreenSpec(
        name="mode",
        title="What do you want to do?",
        options=(
            OptionSpec(
                key="advanced",
                kind="check",
                label="Advanced options (show every expert knob)",
                hint="advanced",
            ),
            OptionSpec(
                key="profile",
                kind="profiles",
                label="Config",
                actions=("load-profile", "new-profile"),
                hint="profile",
            ),
            OptionSpec(
                # ADR 0040: the portable bundle — configs + keys + (default)
                # state in one optional-AES zip. A command lane, not a
                # question: it writes no plan attribute in either UI.
                key="bundle",
                kind="bundle",
                label="Portable bundle",
                actions=("export-bundle", "import-bundle"),
                hint="bundle",
            ),
            OptionSpec(
                key="mode",
                kind="radio",
                label="Mode",
                choices=MODES,
                choice_labels=(
                    "install (fresh box)",
                    "proof (install + verify)",
                    "update (modify in place)",
                    "snapshot",
                    "uninstall",
                ),
                hint="mode",
                advanced=True,
            ),
            OptionSpec(
                # same attribute as the radio: the simple view's single
                # install-vs-update decision (ticked = modify). The radio wins
                # when it names a verb beyond that pair; both front-ends apply
                # that precedence in their collect() lanes.
                key="mode",
                kind="check-mode",
                label="Update an existing stack (unticked: fresh install)",
                hint="mode_update",
            ),
            OptionSpec(
                key="traffic_mode",
                kind="radio",
                label="Traffic",
                choices=TRAFFIC_MODES,
                hint="traffic_mode",
                advanced=True,
            ),
            OptionSpec(
                key="snapshot_verb",
                kind="radio",
                label="snapshot verb",
                choices=SNAPSHOT_VERBS,
                hint="snapshot_verb",
                advanced=True,
            ),
            OptionSpec(
                key="uninstall_mode",
                kind="radio",
                label="uninstall mode",
                choices=UNINSTALL_MODES,
                hint="uninstall_mode",
                advanced=True,
            ),
            OptionSpec(
                key="strict_idempotency",
                kind="check",
                label="proof: rerun install afterwards and require noop",
                hint="strict_idempotency",
                advanced=True,
            ),
        ),
    ),
    ScreenSpec(
        name="target",
        title="Which box?",
        options=(
            OptionSpec(
                key="host", kind="text", label="Host (VPS_HOST)", hint="host"
            ),
            OptionSpec(key="ssh_user", kind="text", label="SSH user", hint="ssh_user"),
            OptionSpec(
                key="ssh_password", kind="password", label="Root password",
                hint="ssh_password",
            ),
            OptionSpec(
                key="remote_path", kind="text", label="Remote path", hint="remote_path"
            ),
            OptionSpec(
                key="env_path", kind="text", label="Write env file to",
                hint="env_path", advanced=True,
            ),
        ),
    ),
    ScreenSpec(
        name="identity",
        title="Identity: the zone and the control plane",
        options=(
            OptionSpec(
                key="root_domain", kind="text", label="Root domain (zone)",
                hint="root_domain",
            ),
            OptionSpec(
                key="stack_name", kind="text", label="Stack name (blank = derived)",
                hint="stack_name", advanced=True,
            ),
            OptionSpec(
                key="dokploy_subdomain", kind="text", label="Dokploy subdomain",
                hint="dokploy_subdomain", advanced=True,
            ),
            OptionSpec(
                key="dokploy_admin_email", kind="text", label="Admin email",
                hint="dokploy_admin_email",
            ),
            OptionSpec(
                key="dokploy_admin_password", kind="password",
                label="Admin password (blank = generate)",
                hint="dokploy_admin_password",
            ),
        ),
    ),
    ScreenSpec(
        name="cloudflare",
        title="Cloudflare credential",
        options=(
            OptionSpec(
                key="pair", kind="action", actions=("pair", "pair-recheck"),
                label="Sign in with Cloudflare (one-time code)",
                hint="cloudflare_pairing",
                note=(
                    "approving in the browser finishes the mint AUTOMATICALLY — "
                    "the second button is only for a pass whose approval landed "
                    "after a timeout or a page reload"
                ),
            ),
            OptionSpec(
                key="cloudflare_token", kind="password", label="API token",
                hint="cloudflare_token", advanced=True,
            ),
            OptionSpec(
                key="cloudflare_account_id", kind="text", label="Account ID",
                hint="cloudflare_account_id", advanced=True,
            ),
            OptionSpec(
                key="cloudflare_zone_id", kind="text",
                label="Zone ID (optional — resolved from the domain)",
                hint="cloudflare_zone_id", advanced=True,
            ),
        ),
    ),
    ScreenSpec(
        name="network",
        title="Networks (ADR 0036)",
        options=(
            OptionSpec(
                key="private_network",
                kind="radio",
                label="Private network shape",
                choices=PRIVATE_NETWORKS,
                choice_labels=("hosted tailnet", "join a tailnet", "none", "hosted + joined"),
                hint="private_network",
                advanced=True,
            ),
            OptionSpec(
                key="tailnets",
                kind="rows",
                label="Networks",
                hint="tailnets",
                actions=("add-join", "add-hosted"),
                carry=("ssh_users", "policy_json"),
                note=(
                    "By default the box hosts its own network (headscale) and mints "
                    "its own key on apply — nothing to fill. Advanced reveals every "
                    "row knob: ids, modes, paste-a-key, tags, SSH, add/remove."
                ),
                row_fields=(
                    RowFieldSpec(
                        key="net_id", name="id", kind="text", label="Network id",
                        hint="tailnet_id", advanced=True,
                    ),
                    RowFieldSpec(
                        key="label", name="label", kind="text",
                        label="Label (optional)", advanced=True,
                    ),
                    RowFieldSpec(
                        key="mode", name="mode", kind="radio", label="Network mode",
                        choices=("join", "hosted"),
                        choice_labels=(
                            "join an existing tailnet", "hosted by this box (headscale)"
                        ),
                        advanced=True,
                    ),
                    RowFieldSpec(
                        key="control_plane", name="cp", kind="check",
                        label="Control plane reachable from this network (SSH, panel, report)",
                        hint="tailnet_control_plane", advanced=True,
                    ),
                    RowFieldSpec(
                        key="hostname", name="hostname", kind="text",
                        label="Node hostname", hint="tailscale_hostname", advanced=True,
                    ),
                    RowFieldSpec(
                        key="auth_key", name="key", kind="password",
                        label="Auth key (joined networks)", hint="tailnet_auth_key",
                        advanced=True,
                    ),
                    RowFieldSpec(
                        key="tags", name="tags", kind="text",
                        label="Advertise tags (csv, tag:…)", hint="tailscale_tags",
                        advanced=True,
                    ),
                    RowFieldSpec(
                        key="enable_ssh", name="ssh", kind="check",
                        label="Enable Tailscale SSH (joined networks, host daemon only)",
                        hint="tailscale_enable_ssh", advanced=True,
                    ),
                ),
            ),
        ),
    ),
    ScreenSpec(
        name="packs",
        title="Application packs",
        options=(
            OptionSpec(
                key="packs",
                kind="packs",
                label="Application packs",
                hint="packs",
                # render order = defaults first; the parity test pins this set
                # against the pack catalog (minus headscale, owned by network)
                choices=("seaweedfs", "filex", "gitea", "coder", "matrix", "moodle",
                         "docuseal"),
                choice_labels=("SeaweedFS", "FileX", "Gitea", "Coder", "Matrix",
                               "Moodle", "DocuSeal"),
                note=(
                    "Headscale is chosen on the private-network screen. Casdoor and "
                    "LiteLLM are shared core: always on, no checkbox (CASDOOR_ENABLED=0 "
                    "only via edit)."
                ),
            ),
        ),
    ),
    ScreenSpec(
        name="collaborators",
        title="Collaborators to seed",
        options=(
            OptionSpec(
                key="collaborators",
                kind="roster",
                label="Collaborators to seed",
                hint="collaborators",
                actions=("add-collaborator", "remove-collaborator"),
                row_fields=(
                    RowFieldSpec(
                        key="login", name="collaborators", kind="text", label="Login",
                        hint="collaborators",
                    ),
                    RowFieldSpec(
                        key="password", name="collaborator_password", kind="password",
                        label="Initial password (blank = stack password)",
                        hint="collaborators",
                    ),
                ),
            ),
        ),
    ),
    ScreenSpec(
        name="ops",
        title="Optional: AI, alerts, and snapshots",
        options=(
            OptionSpec(
                key="contabo_claim", kind="action", actions=("gateway-contabo",),
                label="Claim Contabo access (in a pop-up form)",
                hint="contabo_claim",
                note=(
                    "verifies the panel credentials, pins the instance, can rotate "
                    "the client secret and invite a second user; the keys land here "
                    "automatically afterwards"
                ),
            ),
            OptionSpec(
                key="openrouter_claim", kind="action", actions=("gateway-openrouter",),
                label="OpenRouter key (in a pop-up form)",
                hint="provider_claim",
            ),
            OptionSpec(
                key="nvidia_claim", kind="action", actions=("gateway-nvidia",),
                label="NVIDIA key (in a pop-up form)",
                hint="provider_claim",
            ),
            OptionSpec(
                key="opencode_claim", kind="action", actions=("gateway-opencode",),
                label="OpenCode key (in a pop-up form)",
                hint="provider_claim",
            ),
            OptionSpec(
                key="ai_default_api_key", kind="password",
                label="AI provider key (optional)", hint="ai_default_api_key",
                advanced=True,
            ),
            OptionSpec(
                key="alert_email", kind="text", label="Alert email (optional)",
                hint="alert_email", advanced=True,
            ),
            OptionSpec(
                key="contabo_client_id", kind="text", label="Contabo client id",
                hint="contabo", advanced=True,
            ),
            OptionSpec(
                key="contabo_client_secret", kind="password",
                label="Contabo client secret", hint="contabo", advanced=True,
            ),
            OptionSpec(
                key="contabo_username", kind="text", label="Contabo sub-user",
                hint="contabo", advanced=True,
            ),
            OptionSpec(
                key="contabo_password", kind="password",
                label="Contabo sub-user password", hint="contabo", advanced=True,
            ),
            OptionSpec(
                key="snapshot_opt_out", kind="check",
                label="No nightly snapshots (manual `snapshot --now` still works)",
                hint="snapshot_opt_out", advanced=True,
            ),
        ),
    ),
    ScreenSpec(
        name="review",
        title="Review — the env file and the command you are about to run",
        options=(
            OptionSpec(
                key="dry_run", kind="check",
                label="Dry run — write the timestamped env file only; run nothing on any box",
                hint="dry_run",
            ),
            OptionSpec(
                key="review", kind="review", label="Env preview and actions",
                actions=("save", "run", "status"),
                note="secret values render as shape, never contents",
            ),
        ),
    ),
)


def screen_spec(name: str) -> ScreenSpec:
    for spec in SCREEN_SPECS:
        if spec.name == name:
            return spec
    raise KeyError(f"unknown installer screen {name!r}")


# Option kinds that drive a plan attribute only through a named action or a
# composite widget — the parity test excludes them from the collect()-writes
# rule (``check-mode`` writes ``mode``, which the radio option already owns).
# ``bundle`` is the ADR 0040 command lane: buttons act immediately, nothing
# rides collect().
NON_COLLECTING_KINDS: frozenset[str] = frozenset(
    {"action", "review", "profiles", "bundle"}
)


def profile_candidates(env_path: Path) -> list[Path]:
    """Previous configs to offer the dropdown: ``.install*.env`` files beside
    the current env file and in the working directory, newest first, deduped.

    ADR 0039 (12-17 pass): the operator's answer to “where do the saved
    configs come from?” was “scan existing ``.install*.env`` files” — so the
    list is exactly the files the wizard itself would have written, matched
    by name shape, never a secret scan of the whole disk.
    """
    found: dict[Path, float] = {}
    import os

    for directory in (env_path.parent, Path.cwd()):
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for candidate in entries:
            name = candidate.name
            if not (name.startswith(".install") or name.startswith("install")):
                continue
            if not name.endswith(".env"):
                continue
            if not candidate.is_file():
                continue
            try:
                found[candidate.resolve()] = os.stat(candidate).st_mtime
            except OSError:
                continue
    return sorted(found, key=lambda path: found[path], reverse=True)
