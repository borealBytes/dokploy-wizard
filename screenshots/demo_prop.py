"""Demo-prop lifecycle for the screenshot workflow: seed, status, teardown.

The demo person is a CAPTURE prop, not a product fixture: shot lanes
(filex-people, litellm-users, coder-users, gitea rows) prove the stack serves
a second human, so the boot lane seeds demo before a full run — and this tool
removes every trace after it, so the box never keeps "demo" as a permanent
resident. One-ID design means the deployer (DOKPLOY_ADMIN_*) can drive every
surface; the wizard's own state files carry the service tokens.

All API shapes here were measured on the box (2026-11-19/20):
  casdoor : loopback edge with a session cookie (curl -c/-b jar): POST
            /api/login {application: app-built-in, organization: <stack>,
            username: <admin login>, password: ..., type: "login", name: ...}
            — the exact body the product's own client posts (measured:
            type="login", NOT "password"); then POST /api/add-user
            {owner: <stack>, name, email, password, type: normal-user}.
            Creating the row HERE (not in Coder) is the door-era point of the
            prop: the identity lanes converge everything else — gitea
            pre-stand + weld, FileX account + private storage, LiteLLM
            user — via the same reconciliation pass the on-box 5-minute
            timer fires (systemd oneshot dokploy-wizard-identity.service);
            the prop TRIGGERS that pass and polls, loudly, rather than
            racing the cadence (a 50/52 shoot pass proved the race is real).
  coder   : the token lane now prefers the wizard's stored document
            (state file coder-wizard-token.json): under
            CODER_DISABLE_PASSWORD_AUTH the password login welds 401 for
            EVERYONE (ADR 0020 front-door addendum). CLI-created demo rows
            carry --login-type oidc so the door's callback accepts them
            (box-verifies on the shoot pass; `users update` is the fallback).
            User removal rides the product's own CLI
            lane — docker exec -e CODER_URL=http://127.0.0.1:3000
            -e CODER_SESSION_TOKEN=<t> <server> /opt/coder users delete demo
            (REST DELETE /api/v2/users/{user} exists but refuses
            users with workspaces: HTTP 417; REST workspace stop 404s and
            DELETE 405s on this pin — only the CLI cascades workspaces;
            --yes is "unknown flag" there, no-TTY exec runs unconfirmed)
  gitea   : DELETE /api/v1/admin/users/{username}?purge=true with the
            provisioner token (state file gitea-provisioner.json) — purge is
            REQUIRED for accounts holding repos: without it Gitea answers 422
            "user still has ownership of repositories" (measured). Purge
            cascades wizard-demo with the user.
  filex   : GET/DELETE /api/admin/users[/{id}] with the FileX provisioner
            token (state file filex-provisioner.json)
  litellm : GET /user/list, POST /user/delete {"user_ids": [...]} (measured:
            {"user_id": ...} alone is rejected "body user_ids Field required")
            with the master key (LITELLM_MASTER_KEY on the container env)
  casdoor : POST /api/delete-user {"owner": <stack>, "name": "demo"} with the
            admin session cookie — LAST, so every consumer lane above can
            still drive its own API while the identity row is intact.
Everything rides the loopback edge on the box (https://127.0.0.1 + Host
header, -k): UFW blocks host->overlay, and this is the same door the wizard's
own pack lanes use. The gitea-identities ledger drops the demo claim by
itself: the coder identity sync untracks any claim whose account exists
nowhere (see _identity_sync_actions), so the next forced coder pass converges
the ledger — no state-file editing here.

Usage:
  uv run screenshots/demo_prop.py --env-file <install.env> --host <ip> seed
  uv run screenshots/demo_prop.py --env-file <install.env> --host <ip> status
  uv run screenshots/demo_prop.py --env-file <install.env> --host <ip> teardown
"""

from __future__ import annotations

import argparse
import json
import shlex
import time
from pathlib import Path

import paramiko  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parent
STATE_DIR = "/root/dokploy-wizard/state"
DEMO_USER = "demo"
DEMO_EMAIL = "demo@wizard.local.test"
DEMO_PASSWORD = "demo-demo-demo"  # the playbook's loginAs password — keep aligned
# The ~/shared two-person fixture for the filex-versions frame (and the
# honest-bytes claim of the shared-write / shared-seen-b terminal shots):
# v1 truncates through the deployer's mount (70B), v2 appends through
# demo's (134B). The strings are byte-identical to the playbook's typed
# lines so a wc -c on the box matches the pixels.
SHARED_ACT_V1 = "kickoff checklist\n\nv1 authored by clayton through the workspace mount\n"
SHARED_ACT_V2 = "\nv2: demo reviewed and signed off (second mount, second person)\n"
HOSTS = {
    "coder": "coder.{root}",
    "gitea": "gitea.{root}",
    "filex": "filex.{root}",
    "casdoor": "auth.{root}",
}


def _ssh(host: str, password: str) -> paramiko.SSHClient:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        host,
        username="root",
        password=password,
        allow_agent=False,
        look_for_keys=False,
        auth_timeout=30,
    )
    return client


def _run(client: paramiko.SSHClient, cmd: str, timeout: int = 120) -> str:
    _, out, err = client.exec_command(cmd, timeout=timeout)
    text = (out.read().decode() + err.read().decode()).strip()
    return str(text)


def _edge(
    client: paramiko.SSHClient,
    host: str,
    method: str,
    path: str,
    headers: dict[str, str],
    body: str | None = None,
) -> tuple[int, str]:
    hdrs = " ".join(f"-H {shlex.quote(f'{k}: {v}')}" for k, v in headers.items())
    data = f" --data {shlex.quote(body)}" if body is not None else ""
    raw = _run(
        client,
        f"curl -sk -m 30 -X {method} -w '\\nHTTP%{{http_code}}' "
        f"{hdrs}{data} 'https://127.0.0.1{path}'",
    )
    body_part, _, code_part = raw.rpartition("HTTP")
    return int(code_part.strip() or 0), body_part.strip()


def _state_json(client: paramiko.SSHClient, name: str) -> dict[str, object]:
    raw = _run(client, f"cat {STATE_DIR}/{name}")
    return json.loads(raw) if raw.startswith("{") else {}


class DemoProp:
    def __init__(
        self,
        client: paramiko.SSHClient,
        root: str,
        deployer_email: str,
        deployer_password: str,
        stack: str = "",
    ) -> None:
        self.client = client
        self.root = root
        self.email = deployer_email
        self.password = deployer_password
        # The Casdoor org name IS the stack name (ADR 0020 org doctrine),
        # and the wizard derives the stack from the root domain by spelling
        # every dot as a dash (openmerge.me -> openmerge-me, state.planner
        # stack_name); taking only the first label was wrong on any root
        # whose TLD is part of the brand (measured on the shoot pass).
        self.stack = stack or root.replace(".", "-")

    # -- coder ----------------------------------------------------------------

    def _coder_token(self) -> str:
        # Door era first: CODER_DISABLE_PASSWORD_AUTH welds the password
        # login for EVERYONE (box-measured 401, ADR 0020 addendum), so the
        # wizard's stored personal token is the lane when present; the
        # password login is the pre-door fallback.
        doc = _state_json(self.client, "coder-wizard-token.json")
        token = str(doc.get("token") or "")
        if token:
            return token
        _, payload = self._coder(
            "POST", "/api/v2/users/login", {"email": self.email, "password": self.password}
        )
        return str(json.loads(payload).get("session_token", ""))

    def _coder(
        self,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
        token: str | None = None,
    ) -> tuple[int, str]:
        headers = {
            "Host": HOSTS["coder"].format(root=self.root),
            "Content-Type": "application/json",
        }
        if token:
            headers["Coder-Session-Token"] = token
        return _edge(
            self.client,
            HOSTS["coder"].format(root=self.root),
            method,
            path,
            headers,
            json.dumps(body) if body is not None else None,
        )

    def coder_users(self, token: str) -> list[dict[str, object]]:
        _, payload = self._coder("GET", "/api/v2/users", token=token)
        rows = json.loads(payload).get("users", [])
        return [r for r in rows if isinstance(r, dict)]

    def coder_workspace_names(self, token: str, owner: str) -> list[str]:
        # Owner-QUALIFIED names: workspace names are per-owner (measured —
        # both persons' workspaces are literally 'showmeseewhycom-workspace'),
        # and an unqualified `coder delete <name>` resolves against the
        # TOKEN OWNER. A first teardown pass ate the deployer's workspace
        # that way (recoverable: the coder pack re-ensures the default
        # workspace on its next pass). Never send a bare name.
        from urllib.parse import quote

        _, payload = self._coder(
            "GET", f"/api/v2/workspaces?q={quote('owner:' + owner)}", token=token
        )
        rows = json.loads(payload).get("workspaces", [])
        return [
            f"{r.get('owner_name')}/{r['name']}"
            for r in rows
            if isinstance(r, dict) and r.get("name")
        ]

    # -- gitea -----------------------------------------------------------------

    def gitea(self, method: str, path: str) -> tuple[int, str]:
        tok = _state_json(self.client, "gitea-provisioner.json").get("token", "")
        return _edge(
            self.client,
            HOSTS["gitea"].format(root=self.root),
            method,
            path,
            {"Host": HOSTS["gitea"].format(root=self.root), "Authorization": f"token {tok}"},
        )

    def gitea_usernames(self) -> list[str]:
        code, payload = self.gitea("GET", "/api/v1/admin/users")
        if code != 200:
            return []
        return [str(r.get("username", "")) for r in json.loads(payload) if isinstance(r, dict)]

    # -- filex -----------------------------------------------------------------

    def filex(self, method: str, path: str, body: str | None = None) -> tuple[int, str]:
        tok = _state_json(self.client, "filex-provisioner.json").get("token", "")
        return _edge(
            self.client,
            HOSTS["filex"].format(root=self.root),
            method,
            path,
            {"Host": HOSTS["filex"].format(root=self.root), "Authorization": f"Bearer {tok}"},
            body,
        )

    def filex_usernames(self) -> list[str]:
        code, payload = self.filex("GET", "/api/admin/users")
        if code != 200:
            return []
        return [str(r.get("username", "")) for r in json.loads(payload) if isinstance(r, dict)]

    # -- litellm ---------------------------------------------------------------

    def _litellm_key(self) -> str:
        raw = _run(
            self.client,
            "docker inspect $(docker ps -qf name=litellm | head -1) "
            "--format '{{range .Config.Env}}{{println .}}{{end}}' "
            "| grep '^LITELLM_MASTER_KEY=' | head -1",
        )
        return raw.split("=", 1)[1].strip() if "=" in raw else ""

    def litellm_user_ids(self) -> list[str]:
        key = self._litellm_key()
        raw = _run(
            self.client,
            f"curl -s -m 15 -H 'Authorization: Bearer {key}' http://127.0.0.1:4000/user/list",
        )
        try:
            rows = json.loads(raw).get("users", [])
        except json.JSONDecodeError:
            return []
        return [str(r.get("user_id", "")) for r in rows if isinstance(r, dict)]

    # -- casdoor ----------------------------------------------------------------

    def _casdoor_cookie(self) -> str:
        """Admin session cookie from the door's own form endpoint (loopback)."""
        body = json.dumps(
            {
                "application": "app-built-in",
                "organization": self.stack,
                "username": self.email.split("@")[0],
                "password": self.password,
                "type": "login",
                "name": self.email.split("@")[0],
            }
        )
        raw = _run(
            self.client,
            "curl -sk -m 30 -c /tmp/demo-prop-cookies -X POST "
            "-H 'Content-Type: application/json' "
            f"-H 'Host: {HOSTS['casdoor'].format(root=self.root)}' "
            f"--data {shlex.quote(body)} https://127.0.0.1/api/login",
        )
        if '"status":"ok"' not in raw.replace(" ", ""):
            raise RuntimeError(f"casdoor admin login failed: {raw[:300]}")
        jar = _run(self.client, "cat /tmp/demo-prop-cookies")
        for line in jar.splitlines():
            parts = line.split("\t")
            if len(parts) >= 7 and parts[5].startswith("casdoor"):
                return f"{parts[5]}={parts[6]}"
        raise RuntimeError("casdoor login set no session cookie")

    def casdoor(
        self, method: str, path: str, cookie: str, body: str | None = None
    ) -> tuple[int, str]:
        data = f" --data {shlex.quote(body)}" if body is not None else ""
        raw = _run(
            self.client,
            f"curl -sk -m 30 -X {method} -w '\\nHTTP%{{http_code}}' "
            f"-H 'Host: {HOSTS['casdoor'].format(root=self.root)}' "
            f"-H 'Content-Type: application/json' "
            f"-H 'Cookie: {cookie}'{data} "
            # The URL MUST be quoted: multi-param query strings
            # ('?id=…&columns=Groups') otherwise split at the '&' and
            # the shell silently runs a TRUNCATED url (columns lost —
            # the update-user no-op-that-answers-ok trap, receipted on
            # the prop's own first join attempt).
            f"'https://127.0.0.1{path}'",
        )
        code_text, _, payload = raw.rpartition("\nHTTP")
        # rpartition returns (before, sep, after): the body is the BEFORE and
        # the status digits the AFTER — the first seed pass on the box caught
        # the halves swapped (int('}')).
        return int(payload.strip() or 0), code_text

    def casdoor_user(self, cookie: str, name: str = DEMO_USER) -> dict[str, object] | None:
        code, payload = self.casdoor(
            "GET",
            f"/api/get-user?id={self.stack}/{name}",
            cookie,
        )
        if code != 200 or not payload.startswith("{"):
            return None
        row = json.loads(payload).get("data")
        return row if isinstance(row, dict) and row.get("name") else None

    def casdoor_usernames(self, cookie: str) -> list[str]:
        code, payload = self.casdoor("GET", f"/api/get-users?owner={self.stack}", cookie)
        if code != 200:
            return []
        try:
            rows = json.loads(payload).get("data") or []
        except json.JSONDecodeError:
            return []
        return [str(r.get("name", "")) for r in rows if isinstance(r, dict)]

    # -- surfaces --------------------------------------------------------------

    def seed(self) -> None:
        """Re-prime the capture prop the door-era way: ONE Casdoor row.

        Under the front door a person is a Casdoor org row and everything
        downstream is the product converging — the 5-minute identity timer
        springs the Gitea account (with the login weld), the FileX account
        and private storage, and the LiteLLM user, with no wizard pass at
        all. The prop creates the row through the door's own API (exactly
        what the console does) and then WAITS for the lanes, loudly; only
        the Coder workspace — a human's own create — is prodded by CLI, so
        the workspace shot has a running box to photograph.
        """
        cookie = self._casdoor_cookie()
        existing = self.casdoor_user(cookie)
        expected_id = f"{self.stack}/{DEMO_USER}"
        if existing:
            print(f"casdoor: '{DEMO_USER}' row already exists")
            # Pass-6 lesson (ADR 0020 correction 20): Casdoor signs the OIDC
            # `sub` claim from the user row's stored id, and add-user mints a
            # UUID when the body omits it — so the first prop rows arrived
            # with a UUID subject and bounced the Gitea weld. The id cannot
            # be renamed afterwards (measured: update-user with
            # columns=Id answers "The ID is immutable."), so the repair only
            # lifts emailVerified (the shape the seed pins) and the DURABLE
            # fix rides the weld lane: it keys on the stored id column, so a
            # UUID-subject person links on the next timer tick regardless.
            if not existing.get("emailVerified"):
                repaired = {
                    "owner": self.stack,
                    "name": DEMO_USER,
                    "email": DEMO_EMAIL,
                    "emailVerified": True,
                }
                code, payload = self.casdoor(
                    "POST",
                    f"/api/update-user?id={self.stack}/{DEMO_USER}&columns=EmailVerified",
                    cookie,
                    json.dumps(repaired),
                )
                ok = code == 200 and '"status":"ok"' in payload.replace(" ", "")
                print(f"casdoor: repaired emailVerified ({'ok' if ok else payload[:160]})")
            if existing.get("id") != expected_id:
                print(
                    "casdoor: row carries a non-formula id "
                    f"({existing.get('id')!r}); weld keys on the stored id"
                )
        else:
            body = json.dumps(
                {
                    "owner": self.stack,
                    "name": DEMO_USER,
                    # The id pin (correction 20): the sub claim rides this
                    # column, and the Gitea weld's "<org>/<login>" key resolves
                    # only when the row carries it (else AddUser UUIDs it).
                    "id": expected_id,
                    "displayName": DEMO_USER,
                    "email": DEMO_EMAIL,
                    "emailVerified": True,
                    "password": DEMO_PASSWORD,
                    "type": "normal-user",
                    # Group-less on purpose: a NEW joiner starts with no
                    # entitlements (rung K creation-only doctrine) — the shot
                    # story is the identity lanes, not shared drives.
                }
            )
            code, payload = self.casdoor("POST", "/api/add-user", cookie, body)
            if code != 200 or '"status":"ok"' not in payload.replace(" ", ""):
                raise RuntimeError(f"casdoor add-user failed ({code}): {payload[:300]}")
            print(f"casdoor user '{DEMO_USER}': created under '{self.stack}'")

        # The CODER row is minted here rather than JITted by the first door
        # login (the walkthrough's next frame on the human path) because the
        # consumer lanes roster off it and the workspace prodded below needs
        # an owner row to hang from — same shape the callback would make.
        token = self._coder_token()
        container = self._coder_server_container()
        env = f"-e CODER_URL=http://127.0.0.1:3000 -e CODER_SESSION_TOKEN={token}"
        door = bool(_state_json(self.client, "coder-wizard-token.json").get("token"))
        coder_logins = {str(u.get("username")) for u in self.coder_users(token)}
        if DEMO_USER not in coder_logins:
            # Door era: the row must answer the OIDC callback, so it is born
            # oidc-typed. Box-verified at the pin (v2.40.1): `users create`
            # with --login-type oidc REJECTS -p outright ("Password cannot be
            # set for non-password (\"oidc\") authentication.") — the door row
            # is born credential-less, which is the point (the IdP holds the
            # password). The -p flag rides only on the password-door shape.
            login_type = "oidc" if door else "password"
            password_flag = "" if door else f"-p {DEMO_PASSWORD} "
            out = _run(
                self.client,
                f"docker exec {env} {container} /opt/coder users create "
                f"-u {DEMO_USER} -e {DEMO_EMAIL} --login-type {login_type} "
                f"{password_flag}2>&1; echo EXIT=$?",
            )
            print(f"coder user '{DEMO_USER}' (login-type {login_type}):\n{out}")
        else:
            print(f"coder: '{DEMO_USER}' already exists")
        # Measured: users created by the CLI land DORMANT, and a dormant
        # user's agent 401s forever ("User is not active"), so the boot lane
        # never runs. Activate unconditionally — idempotent for a live demo.
        # `activate` prompts ("yes/no") and EOFs on a no-TTY exec; unlike
        # `create`, `--yes` is rejected per-command, so the honest lane
        # answers the prompt on stdin (`docker exec -i`).
        out = _run(
            self.client,
            f"echo yes | docker exec -i {env} {container} /opt/coder users activate "
            f"{DEMO_USER} 2>&1; echo EXIT=$?",
        )
        print(f"coder activate '{DEMO_USER}':\n{out[-300:]}")
        # The workspace is the one thing a person clicks; the prop clicks it
        # so the shot has a running box. `create` asks "Confirm create?
        # (yes/no)" and EOFs on a no-TTY exec — the GLOBAL --yes (accepted
        # here, unlike on `users delete`) is what makes it run through.
        # Wizard's own default-workspace rule (coder.py
        # `_default_workspace_name`): the root domain with dots stripped plus
        # '-workspace' — a hardcoded name from another box's root silently
        # creates a second workspace the shots never show.
        ws = f"{DEMO_USER}/{self.root.replace('.', '')}-workspace"
        if not self.coder_workspace_names(token, DEMO_USER):
            out = _run(
                self.client,
                f"docker exec {env} {container} /opt/coder create {ws} "
                f"--template ubuntu-vscode-hermes-desktop --yes 2>&1; "
                f"echo EXIT=$?",
                timeout=600,
            )
            print(f"coder workspace '{ws}':\n{out[-500:]}")
        else:
            print("coder: demo workspace already listed")

        # Entitlement comes LAST on purpose: the casdoor-user shot proves a
        # creation-only row (rung K), and only then does the prop put the
        # person in the `team` gate group — the FileX editor grant on Shared
        # rides that membership (measured: without it the workspace mount's
        # S3 key 403s on upload with 'buckets map to filex storages and are
        # created by an administrator', because FileX reads a missing grant
        # as a missing bucket). The identity pass syncs the casdoor group
        # into FileX — the forced pass below is that sync; the two-person
        # file story needs it.
        self.join_gate_group(cookie)

        # Convergence is TRIGGERED, not waited for: every input the lanes
        # read now exists (casdoor row, coder roster row, gate-group
        # write), so one deliberate reconciliation pass lands the gitea
        # pre-stand + weld, the FileX pre-stand + group mirror, and the
        # LiteLLM upsert immediately. Racing the 5-minute cadence instead
        # is what cost the first full-door shoot pass its two demo shots
        # (the walkthrough frames ran before the post-seed tick).
        lanes = ("gitea", "filex", "litellm")

        def converged(seen: dict[str, list[str]]) -> bool:
            return all(DEMO_USER in seen.get(lane, []) for lane in lanes)

        seen: dict[str, list[str]] = {}
        for attempt in (1, 2, 3):
            self.run_identity_pass()
            deadline = time.monotonic() + 45
            while not converged(seen := self.status()) and time.monotonic() < deadline:
                time.sleep(10)
            if converged(seen):
                print(
                    "converged: gitea+filex+litellm rows all carry "
                    f"'{DEMO_USER}' (forced identity pass #{attempt})"
                )
                return
            short = [lane for lane in lanes if DEMO_USER not in seen.get(lane, [])]
            print(f"identity pass #{attempt} left the lanes short: {short}; retrying")
        raise RuntimeError(f"identity lanes did not converge after 3 forced passes: {seen}")

    def run_identity_pass(self, timeout: int = 300) -> None:
        # The reconciliation unit is the EXACT path the on-box timer fires
        # (Type=oneshot; ExecStart = python -m dokploy_wizard
        # sync-identities --env-file … --state-dir …), so `start` blocks
        # until a full pass lands — the prop converges in seconds instead
        # of racing the cadence. reset-failed first: a unit that once
        # exited non-zero refuses start until the failure state clears.
        _run(
            self.client,
            "systemctl reset-failed dokploy-wizard-identity.service 2>/dev/null;"
            " systemctl start dokploy-wizard-identity.service",
            timeout=timeout,
        )

    def join_gate_group(self, cookie: str) -> None:
        # ADR 0020 correction 20 (second bullet): casdoor keeps membership
        # on the USER row's `groups` column — that is what the OIDC claim
        # and the wizard's FileX mirror read — and update-group never touches
        # it (object/group.go at v4.35.0: Add/UpdateGroup write only the
        # group row). The write that counts is update-user with
        # columns=Groups, the exact lane the seed's rung-K initial membership
        # uses (seed.py `_ensure_entitlement_groups`). The group row's own
        # `users` list is mirrored afterwards for console display.
        member = f"{self.stack}/team"
        code, payload = self.casdoor("GET", f"/api/get-user?id={self.stack}/{DEMO_USER}", cookie)
        row = json.loads(payload).get("data") if code == 200 else None
        if not isinstance(row, dict):
            raise RuntimeError(f"casdoor user unreadable ({code}): {payload[:200]}")
        groups = [str(entry) for entry in (row.get("groups") or [])]
        if member not in groups:
            code, payload = self.casdoor(
                "POST",
                f"/api/update-user?id={self.stack}/{DEMO_USER}&columns=Groups",
                cookie,
                json.dumps({"owner": self.stack, "name": DEMO_USER, "groups": groups + [member]}),
            )
            ok = code == 200 and '"status":"ok"' in payload.replace(" ", "")
            print(f"casdoor: 'demo' groups += team ({'ok' if ok else payload[:160]})")
        else:
            print("casdoor: 'demo' already carries the team group")
        code, payload = self.casdoor("GET", f"/api/get-group?id={self.stack}/team", cookie)
        group = json.loads(payload).get("data") if code == 200 else None
        if isinstance(group, dict):
            users = list(group.get("users") or [])
            want = f"{self.stack}/{DEMO_USER}"
            if want not in users:
                users.append(want)
                group["users"] = users
                self.casdoor(
                    "POST",
                    f"/api/update-group?id={self.stack}/team",
                    cookie,
                    json.dumps(group),
                )

    def _workspace_container(self, login: str) -> str:
        # Coder names containers coder-{owner}-{workspace}; the wizard's
        # deterministic default workspace is the root domain with dots
        # stripped plus "-workspace" (ADR 0019), so no lookup is needed.
        ws = self.root.replace(".", "") + "-workspace"
        return f"coder-{login}-{ws}"

    def _wait_mount(self, container: str, timeout: int = 600) -> None:
        # A just-created workspace boots for minutes (apt stage) before the
        # rclone FUSE mount is live; writes into an unmounted ~ /shared land
        # in the image layer and vanish — so wait for the mount, not the
        # container (box-measured on the fresh gallery pass).
        deadline = time.time() + timeout
        while time.time() < deadline:
            out = _run(
                self.client,
                f"docker exec {container} bash -lc "
                '\'mount | grep -q "shared type fuse.rclone" '
                "&& echo MOUNTED || true'",
            )
            if "MOUNTED" in out:
                return
            time.sleep(10)
        raise RuntimeError(f"{container}: ~/shared FUSE mount never came up within {timeout}s")

    def seed_fixtures(self) -> None:
        """Two-person ~/shared fixture for the filex-versions frame.

        Runs right after ``seed``: v1 truncates through the deployer's
        mount, v2 appends through demo's — distinct authors, exact bytes
        (70B then 134B), matching the shared-write / shared-seen-b
        terminal shots verbatim. The office .docx lane is separate
        (upload-office-seed.mjs via the web UI, not this bucket write).
        """
        login = self.email.split("@")[0]
        a, b = self._workspace_container(login), self._workspace_container(DEMO_USER)
        self._wait_mount(a)
        self._wait_mount(b)

        def write(container: str, payload: str, redirect: str) -> None:
            fmt = payload.replace("\n", "\\n")  # printf reads \n escapes
            inner = f'printf "{fmt}" {redirect} ~/shared/shared-act.txt; echo rc=$?'
            out = _run(self.client, f"docker exec {container} bash -lc {shlex.quote(inner)}")
            if "rc=0" not in out:
                raise RuntimeError(f"{container} write failed: {out[:200]}")

        def size(container: str) -> int:
            out = _run(
                self.client,
                f"docker exec {container} bash -lc "
                "'wc -c < ~/shared/shared-act.txt 2>/dev/null || echo -1'",
            )
            try:
                return int(out.strip().splitlines()[-1])
            except ValueError:
                return -1

        def wait_size(container: str, want: int, timeout: int) -> int:
            # A fixed sleep raced the mounts twice on the fresh-box pass
            # (rclone's VFS cache is write-back, and the reader's view
            # lags by dir-cache-time): rc=0 proves the bytes hit the local
            # cache, not the bucket — so poll until the bytes come back.
            deadline = time.monotonic() + timeout
            seen = -1
            while time.monotonic() < deadline:
                seen = size(container)
                if seen == want:
                    return seen
                time.sleep(10)
            raise RuntimeError(
                f"{container}: ~/shared/shared-act.txt stuck at {seen}B, "
                f"expected {want}B after {timeout}s"
            )

        want_v1 = len(SHARED_ACT_V1)
        want_all = want_v1 + len(SHARED_ACT_V2)
        # Delete first so the file's version lineage starts clean: the
        # two rows the filex-versions frame shoots are then exactly the two
        # authors (an in-place truncation would stack churn rows on top and
        # muddy the two-person story).
        _run(self.client, f"docker exec {a} bash -lc 'rm -f ~/shared/shared-act.txt; echo rc=$?'")
        write(a, SHARED_ACT_V1, ">")
        # BOTH writers must see the fresh 70B base before the second author
        # appends. A truncation only proves anything once it reads back
        # (rclone's VFS cache is write-back, and a peer's cached file drops
        # on its remote-poll interval — box-measured: appending while demo's
        # mount still held the previous run's 134B cache wrote 198B).
        wait_size(a, want_v1, timeout=240)
        wait_size(b, want_v1, timeout=300)
        write(b, SHARED_ACT_V2, ">>")
        wait_size(b, want_all, timeout=240)
        # The decisive proof is the OTHER mount reading the merged bytes:
        # demo's own view comes from its write-back cache and is true even
        # when nothing left the container (box-measured — the append died
        # in cache when teardown removed the workspace, and the versions
        # pane never gained the second-author row). The deployer can only
        # see 134B once the server has it; dir-cache-time bounds the wait.
        wait_size(a, want_all, timeout=420)
        print(
            f"shared-act.txt: {want_all}B confirmed through BOTH mounts "
            f"(two version rows, two authors)"
        )

    def status(self) -> dict[str, list[str]]:
        token = self._coder_token()
        users = self.coder_users(token)
        tracked = _state_json(self.client, "gitea-identities.json").get("usernames", [])
        try:
            casdoor_rows = self.casdoor_usernames(self._casdoor_cookie())
        except (RuntimeError, ValueError):
            casdoor_rows = []
        return {
            "casdoor": casdoor_rows,
            "coder": [
                str(u.get("username")) for u in users if str(u.get("status") or "") != "deleted"
            ],
            "gitea": self.gitea_usernames(),
            "filex": self.filex_usernames(),
            "litellm": self.litellm_user_ids(),
            "ledger": [str(u) for u in tracked] if isinstance(tracked, list) else [],
        }

    def _coder_server_container(self) -> str:
        # The compose-task naming on the box: {stack}-{random}-{service}-1.
        # The two workspace containers also carry "coder" in their names,
        # so match the task suffix exactly (measured on the box).
        names = _run(self.client, "docker ps --format '{{.Names}}'").splitlines()
        for name in names:
            if name.endswith("-coder-1"):
                return name
        raise RuntimeError("no running Coder server container")

    def teardown(self) -> None:
        token = self._coder_token()
        demo = next(
            (
                u
                for u in self.coder_users(token)
                if str(u.get("username")) == DEMO_USER and str(u.get("status") or "") != "deleted"
            ),
            None,
        )
        if demo:
            ws_before = self.coder_workspace_names(token, DEMO_USER)
            container = self._coder_server_container()
            # Measured: this pin's `users delete` does NOT cascade
            # workspaces ("You cannot delete a user that has workspaces"),
            # so each workspace rides the product's own delete lane first.
            for ws in ws_before:
                out = _run(
                    self.client,
                    f"docker exec -e CODER_URL=http://127.0.0.1:3000 "
                    f"-e CODER_SESSION_TOKEN={token} {container} "
                    f"/opt/coder delete {ws} --yes 2>&1; echo EXIT=$?",
                )
                print(f"coder workspace '{ws}':\n{out}")
            out = _run(
                self.client,
                f"docker exec -e CODER_URL=http://127.0.0.1:3000 "
                f"-e CODER_SESSION_TOKEN={token} {container} "
                f"/opt/coder users delete {DEMO_USER} 2>&1; echo EXIT=$?",
            )
            # Measured: `users delete` rejects --yes ("unknown flag"); with no
            # TTY on docker exec the command runs straight through.
            print(f"coder user '{DEMO_USER}' (after {len(ws_before)} workspace(s)):\n{out}")
            ws_after = self.coder_workspace_names(token, DEMO_USER)
            if ws_after:
                print(f"WARNING: {len(ws_after)} demo workspace(s) still listed")
        else:
            print("coder: no live demo user")

        code, payload = self.gitea("DELETE", f"/api/v1/admin/users/{DEMO_USER}?purge=true")
        print(f"gitea user '{DEMO_USER}' (purged, repos cascade): HTTP {code} {payload[:160]}")

        code, payload = self.filex("GET", "/api/admin/users")
        demo_row = next(
            (
                r
                for r in (json.loads(payload) if code == 200 else [])
                if isinstance(r, dict) and r.get("username") == DEMO_USER
            ),
            None,
        )
        if demo_row:
            code, payload = self.filex("DELETE", f"/api/admin/users/{demo_row['id']}")
            print(f"filex user '{DEMO_USER}': HTTP {code} {payload[:160]}")
        else:
            print("filex: no demo user")

        key = self._litellm_key()
        raw = _run(
            self.client,
            f"curl -s -m 20 -X POST -H 'Authorization: Bearer {key}' "
            f"-H 'Content-Type: application/json' "
            f'-d \'{{"user_ids": ["{DEMO_USER}"]}}\' http://127.0.0.1:4000/user/delete',
        )
        print(f"litellm user '{DEMO_USER}': {raw[:200]}")

        # Casdoor row LAST: while the door row lives, every consumer lane
        # above can still drive its own APIs; deleting it is what takes the
        # person out of the org (and out of the next deprovision pass).
        try:
            code, payload = self.casdoor(
                "POST",
                "/api/delete-user",
                self._casdoor_cookie(),
                json.dumps({"owner": self.stack, "name": DEMO_USER}),
            )
            print(f"casdoor user '{DEMO_USER}': HTTP {code} {payload[:160]}")
        except RuntimeError as error:
            print(f"casdoor: removal did not run — check the console ({error})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["status", "seed", "seed-fixtures", "teardown"])
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--host", help="defaults to VPS_HOST in the env file")
    args = parser.parse_args()

    values: dict[str, str] = {}
    for line in args.env_file.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            values[k.strip()] = v.strip()
    host = args.host or values.get("VPS_HOST", "")
    if not host:
        parser.error("--host required (no VPS_HOST in the env file)")
    client = _ssh(host, values["VPS_ROOT_PASSWORD"])
    try:
        prop = DemoProp(
            client,
            values["ROOT_DOMAIN"],
            values["DOKPLOY_ADMIN_EMAIL"],
            values["DOKPLOY_ADMIN_PASSWORD"],
            stack=values.get("STACK_NAME", ""),
        )
        if args.action == "teardown":
            prop.teardown()
        elif args.action == "seed":
            prop.seed()
        elif args.action == "seed-fixtures":
            prop.seed_fixtures()
        print(json.dumps(prop.status(), indent=2))
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
