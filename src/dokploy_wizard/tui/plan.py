"""The framework-free env-builder model behind the TUI (ADR 0035).

The Textual screens only read and write an ``InstallPlan``; turning collected
answers into the wizard's env vocabulary lives here, importable without
textual, so the parity contract — *the TUI is just a front-end over the
existing env-builder, never a second implementation* — is a UI-free unit
test. The mapping mirrors ``cli._prompt_for_initial_install_raw_env`` (the
guided flow) key for key and routes the pack result through the same
``apply_prompt_selection`` the guided flow calls.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from dokploy_wizard.core.models import COLLABORATOR_PASSWORD_PREFIX
from dokploy_wizard.packs.catalog import iter_pack_catalog
from dokploy_wizard.packs.prompts import PromptSelection, apply_prompt_selection
from dokploy_wizard.state.env import derive_stack_name_from_root_domain, parse_env_file
from dokploy_wizard.state.models import RawEnvInput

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
DEFAULT_PACKS: frozenset[str] = frozenset({"seaweedfs", "coder", "gitea"})

_MODIFIABLE_MODES = frozenset({"modify", "snapshot", "uninstall"})

_LOGIN_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\Z")

def generate_credential(*, prefix: str) -> str:
    """The wizard's generated-secret shape (``dw-<token>`` family).

    Mirrors ``packs.prompts._generate_credential`` on purpose: a TUI-minted
    credential is indistinguishable from a guided-flow one.
    """
    return f"{prefix}-{secrets.token_urlsafe(12)}"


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
    private_network: str = "headscale"
    tailscale_auth_key: str = ""
    tailscale_hostname: str = ""
    tailscale_enable_ssh: bool = False
    tailscale_tags: tuple[str, ...] = ()
    tailscale_subnet_routes: tuple[str, ...] = ()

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
        enable_headscale = self.private_network in ("headscale", "both")
        enable_tailscale = self.private_network in ("tailscale", "both")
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
        if enable_tailscale:
            if self.tailscale_auth_key:
                values["TAILSCALE_AUTH_KEY"] = self.tailscale_auth_key
            if self.tailscale_hostname:
                values["TAILSCALE_HOSTNAME"] = self.tailscale_hostname
            values["TAILSCALE_ENABLE_SSH"] = "true" if self.tailscale_enable_ssh else "false"
            if self.tailscale_tags:
                values["TAILSCALE_TAGS"] = ",".join(self.tailscale_tags)
            if self.tailscale_subnet_routes:
                values["TAILSCALE_SUBNET_ROUTES"] = ",".join(self.tailscale_subnet_routes)
        elif "TAILSCALE_AUTH_KEY" in values:  # switching tailscale off drops the block
            # switching tailscale off drops the whole tailscale block
            for key in (
                "TAILSCALE_AUTH_KEY",
                "TAILSCALE_HOSTNAME",
                "TAILSCALE_ENABLE_SSH",
                "TAILSCALE_TAGS",
                "TAILSCALE_SUBNET_ROUTES",
            ):
                values.pop(key, None)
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
        plan.private_network = (
            "both"
            if enable_tailscale and enable_headscale
            else "tailscale"
            if enable_tailscale
            else "headscale"
            if enable_headscale
            else "none"
        )
        plan.tailscale_auth_key = values.pop("TAILSCALE_AUTH_KEY", "")
        plan.tailscale_hostname = values.pop("TAILSCALE_HOSTNAME", "")
        plan.tailscale_enable_ssh = values.pop("TAILSCALE_ENABLE_SSH", "false").lower() == "true"
        raw_tags = values.pop("TAILSCALE_TAGS", "")
        plan.tailscale_tags = tuple(
            sorted(item.strip() for item in raw_tags.split(",") if item.strip())
        )
        raw_routes = values.pop("TAILSCALE_SUBNET_ROUTES", "")
        plan.tailscale_subnet_routes = tuple(
            sorted(item.strip() for item in raw_routes.split(",") if item.strip())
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
        if self.private_network in ("tailscale", "both") and self.mode == "install":
            if not self.tailscale_auth_key:
                add(
                    "network",
                    "tailscale_auth_key",
                    "A Tailscale auth key (admin console → Keys) is required to join the tailnet.",
                )
            if not self.tailscale_hostname:
                add("network", "tailscale_hostname", "Pick the name this node joins as.")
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

    def dry_run_env_path(self, *, now: datetime | None = None) -> Path:
        """The dry-run artifact's name: domain + run timestamp + tui provenance.

        ``install-<domain>-<UTC compact timestamp>-tui.env`` (e.g.
        ``install-openmerge.me-20261215T193020Z-tui.env``), written beside the
        env path so a dry run never overwrites a live env file.
        """
        stamp = (now or datetime.now(tz=UTC)).strftime("%Y%m%dT%H%M%SZ")
        domain = re.sub(r"[^A-Za-z0-9.-]+", "-", self.root_domain or "no-domain")
        return self.env_path.parent / f"install-{domain}-{stamp}-tui.env"

    def write_dry_run_env(self, *, now: datetime | None = None) -> Path:
        """The same env, the same 0600, a name that says where it came from."""
        path = self.dry_run_env_path(now=now)
        stamp = (now or datetime.now(tz=UTC)).isoformat(timespec="seconds")
        lines = [
            f"# written by dokploy-wizard tui (dry run) at {stamp}",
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
