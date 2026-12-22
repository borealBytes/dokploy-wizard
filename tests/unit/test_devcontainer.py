# ADR 0040: the Codespaces lane's shape, pinned. The devcontainer.json files
# are configuration nobody imports at test time — without this file they can
# rot silently (a renamed script, a dropped flag) and the first fork to try
# the lane discovers it. So the contract is asserted here instead.
#
# ADR 0042 (12-19) made the Wayland hybrid the default; ADR 0043 (12-22)
# rolled the sign-in doors back and with them the desktop: the DEFAULT is the
# headless installer again (python:3.12, one port, one tab), and BOTH desktop
# eras park two levels deep — .devcontainer/parked/hypr/ (Wayland, every
# measurement below is an obituary in ADR 0042) and
# .devcontainer/parked/fluxbox/ (X11, ADR 0040). The pins are NOT opinions:
# each one encodes a dead box.

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).parents[2]

IMAGE = "mcr.microsoft.com/devcontainers/python:3.12"
HYPR_IMAGE = "mcr.microsoft.com/devcontainers/base:ubuntu-24.04"
HYPR_DESKTOP = ".devcontainer/parked/hypr/desktop"


def _load(path: Path) -> dict[str, object]:
    # devcontainer.json is JSONC (line comments allowed); the lane's files
    # only use line comments, so a cheap stripper keeps the stdlib parse
    text = re.sub(r"^\s*//.*$", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE)
    loaded = json.loads(text)
    assert isinstance(loaded, dict)
    return loaded


def _attach_script() -> str:
    return (ROOT / "tools" / "codespace-attach.sh").read_text(encoding="utf-8")


def test_default_config_is_the_headless_installer() -> None:
    """ADR 0043 restated shape (the 12-17 headless twin, revived as the
    default): the box hosts the single-page installer and nothing else.
    Pins the whole contract — image, the sync that must survive a flaky
    apt, the detached daemon, the ONE auto-opened port."""
    cfg = _load(ROOT / ".devcontainer" / "devcontainer.json")
    assert cfg["name"] == "dokploy-wizard (installer)"
    assert cfg["image"] == IMAGE  # the python family ships a `codespace` user
    assert cfg["remoteUser"] == "vscode"
    # gh codespace ssh / logs need an in-container sshd (measured: the slim
    # python image has none; the error text itself recommends this feature —
    # and devcontainer-lock.json pins it).
    features = cfg["features"]
    assert isinstance(features, dict) and any("sshd" in name for name in features)
    # ADR 0043: Playwright still installs (--extra claim) — the Tailscale
    # claim's console browser runs here — but the libs step is guarded,
    # because on the python image it needs sudo and no door depends on it.
    update = str(cfg["updateContentCommand"])
    assert "uv>=0.5" in update and "--extra dev --extra claim" in update
    assert "install-deps chromium" in update and "||" in update
    post_start = str(cfg["postStartCommand"])
    # setsid, not just nohup (12-18: the runner kills the command's process
    # GROUP when postStart returns; nohup only ignores HUP)
    assert "setsid nohup" in post_start
    assert "-m dokploy_wizard web" in post_start
    assert "--port 8765" in post_start and "--bind 0.0.0.0" in post_start
    # the probe WAITS instead of sleeping flat: a first boot self-provisions
    # OpenCode BEFORE binding the port, and a flat sleep prints 000 on
    # exactly the boots that worked
    assert re.search(r"for . in [\d ]+; do sleep 5", post_start)
    assert "installer probe: $code" in post_start
    assert "https://${CODESPACE_NAME}-8765." in post_start
    assert str(cfg["postAttachCommand"]).endswith("tools/codespace-attach.sh")
    assert cfg["forwardPorts"] == [8765]
    ports = cfg["portsAttributes"]
    assert isinstance(ports, dict)
    lane = ports["8765"]
    assert isinstance(lane, dict)
    # openBrowser, and EXACTLY one port carries it (the tab storm, 12-18)
    assert lane["onAutoForward"] == "openBrowser"
    assert lane["visibility"] == "private"
    # the clean room is DECLARATIVE (correction 3): settings, not commands
    customs = cfg["customizations"]
    assert isinstance(customs, dict)
    settings = customs["vscode"]["settings"]
    assert settings["workbench.startupEditor"] == "none"
    # no desktop, no display server, no kernel-cap lane on the default
    assert "runArgs" not in cfg
    text = (ROOT / ".devcontainer" / "devcontainer.json").read_text(encoding="utf-8")
    assert "hyprland" not in text and "wayvnc" not in text


def test_the_parked_hypr_kiosk_keeps_the_adr_0042_shape() -> None:
    """The Wayland hybrid, park-confirmed: every pin below is a measured
    obituary from ADR 0042, and the set must stay buildable for the Coder
    workspace desktop this stack is the proven shape for."""
    lane = ROOT / ".devcontainer" / "parked" / "hypr" / "devcontainer.json"
    cfg = _load(lane)
    header = lane.read_text(encoding="utf-8")[:1500]
    assert "PARKED" in header  # the shelf label, so nobody mistakes it for dead
    # Ubuntu 24.04 because the PPA (slug measured against Launchpad; noble
    # published; hyprland 0.57.2 = the hyprmasq pin) carries hyprland there,
    # and the bookworm-based python image carries nothing
    assert cfg["image"] == HYPR_IMAGE
    assert cfg["remoteUser"] == "vscode"
    # The Python bootstrap ONLY — the desktop apt set lives in boot.sh.
    # (measured 12-18, box #2: the mcr base image lacks add-apt-repository,
    # and an apt failure in THIS lifecycle stage stops the lifecycle —
    # postStart never ran, the box served nothing, and the token-holding
    # operator could read no log. A stage that fails must be a stage whose
    # failure the lane can outlive.)
    # both stages DISPATCH to lifecycle.sh (obituary III: the base image has
    # no python3 AND no add-apt-repository; a lifecycle stage that dies
    # upstream of the evidence bind leaves the box silent again — so the
    # stages stay one-word dispatchers and the script owns the ordering)
    post_create = str(cfg["postCreateCommand"])
    update_content = str(cfg["updateContentCommand"])
    assert post_create == f"bash {HYPR_DESKTOP}/lifecycle.sh post-create"
    assert update_content == f"bash {HYPR_DESKTOP}/lifecycle.sh update-content"
    # vkms needs the module cap and the VM's module tree (see ADR 0042)
    run_args = cfg["runArgs"]
    assert isinstance(run_args, list)
    assert "--cap-add=SYS_MODULE" in run_args and "/lib/modules:/lib/modules:ro" in run_args
    # the device cgroup, not file perms, is what denies DRM opens (EPERM 666)
    assert "--device-cgroup-rule=c 226:* rwm" in run_args
    assert cfg["forwardPorts"] == [8765, 6080, 8766]
    ports = cfg["portsAttributes"]
    assert isinstance(ports, dict)
    assert ports["6080"]["onAutoForward"] == "openBrowser"
    assert ports["6080"]["visibility"] == "private"  # passwordless: GitHub IS the gate
    assert ports["8765"]["onAutoForward"] == "silent"
    assert ports["8766"]["onAutoForward"] == "silent"  # the evidence lane
    post_start = str(cfg["postStartCommand"])
    assert "boot.sh" in post_start
    # the wrapper's redirect names /tmp/dw-bootlog BEFORE boot.sh can mkdir
    # it — the ordering is pinned here because the failure is a silent
    # postStart death (bash: no such file), which is this whole file's genre
    assert "mkdir -p /tmp/dw-bootlog" in post_start
    # SYNCHRONOUS, and pinned as such (box #4): an earlier shape backgrounded
    # the wrapper (… &), and the runner's process-group kill on return ate
    # boot.sh before setsid detached it. Detaching is boot.sh's job.
    assert not re.search(r"boot\.sh[^;&]*&", post_start)
    assert f"bash {HYPR_DESKTOP}/boot.sh; }}" in post_start
    # dated heartbeat as the stage's first act: if the stage ran, the
    # evidence page proves it
    assert "[hypr-poststart]" in post_start
    assert str(cfg["postAttachCommand"]).endswith("tools/codespace-attach.sh")

    boot = (ROOT / HYPR_DESKTOP / "boot.sh").read_text(encoding="utf-8")
    life = (ROOT / HYPR_DESKTOP / "lifecycle.sh").read_text(encoding="utf-8")
    # the parked scripts carry their own repo root — two levels deeper than
    # the default lane was, and a silent ../ path is exactly this genre
    assert "$(dirname \"$0\")/../../../" in boot and "$(dirname \"$0\")/../../../" in life
    # the evidence bind is the script's FIRST ACT (retried the moment apt
    # delivers python3), and the python stack comes from plain archives —
    # the PPA may never touch a stage that can leave the box silent
    assert "http.server 8766" in life and "/tmp/dw-bootlog/build.log" in life
    # the server's own access lines go to access.log, never back into the
    # transcript they pollute (box #4: 90% of build.log was self-polling)
    assert "access.log" in life and "--access-log" not in life  # 3.12 has no flag
    assert "python3 python3-pip python3-venv" in life
    assert "uv>=0.5" in life and 'sync \\' in life
    assert "--extra dev --extra claim" in life
    assert "playwright install-deps chromium" in life
    # the same DW_VENV escape hatch boot.sh honors (the mounted-worktree
    # .venv belongs to the HOST interpreter — the 3.14/3.12 churn trap)
    assert 'VENV="${DW_VENV:-.venv}"' in life and "UV_PROJECT_ENVIRONMENT" in life
    assert not re.search(r"^\s*exit 1\s*$", life, re.MULTILINE)  # as a COMMAND
    assert '"$HOME/.local/bin/uv"' in life
    # every daemon detaches (the process-group kill lesson, ADR 0040)
    assert boot.count("setsid nohup") >= 4
    # $USER is unset in non-login shells (first local boot died on it)
    assert 'RUNTIME_USER="$(id -un)"' in boot and "runtime-$USER" not in boot
    assert "Hyprland --config" in boot
    # software GL: no GPU in the box or the container
    assert "LIBGL_ALWAYS_SOFTWARE=1" in boot and "GALLIUM_DRIVER=llvmpipe" in boot
    # the seat is libseat's NOOP backend: containers have no logind, and
    # seatd's seat is VT-bound — with no /dev/tty0 the client never becomes
    # active and EVERY device open answers EPERM from the daemon (measured)
    assert "LIBSEAT_BACKEND=noop" in boot and "sudo -n seatd" not in boot
    # a compositor that never publishes a socket is LOUD — and the lane
    # DEGRADES, it does not die: the first confirmation box exit-1'd here,
    # GitHub read the failed postStart as a provisioning failure, and the
    # box was gone before its creation log could be read (12-18). The
    # degraded daemon (no display env) still serves the installer.
    assert "DEGRADED: no wayland socket" in boot
    assert not re.search(r"^\s*exit 1\s*$", boot, re.MULTILINE)  # nothing kills the lane
    assert 'SEAT=0' in boot and 'if [ "$SEAT" = 1 ]' in boot
    # the desktop apt set, and ONLY it, moved into the script (idempotent by
    # the binary's presence); the VERIFIED PPA slug; the snap trap stands
    # (no chromium deb); no X server, no seat daemon (libseat noop + ozone;
    # seatd's VT-bound seat never activates without /dev/tty0)
    assert "add-apt-repository -y ppa:cppiber/hyprland" in boot
    for pkg in ("hyprland", "wayvnc", "novnc", "websockify", "kmod",
                "dbus-x11", "libgl1-mesa-dri"):
        assert pkg in boot
    # gone-words checked against the INSTALL WINDOWS (command text only —
    # the comments around them are where the lore lives)
    for block in boot.split("apt-get install")[1:]:
        window = block.split("|| log", 1)[0]
        for gone in ("chromium", "xwayland", "seatd"):
            assert gone not in window
    # the self-report lane: the whole transcript lands in a file served on
    # :8766 FROM THE FIRST SECOND — the truth is fetchable with only the
    # codespace token, whatever else the boot fails to do
    assert "http.server 8766" in boot and 'exec >> "$BUILDLOG"' in boot
    # no re-exec (obituary V) — checked against EXECUTABLE lines, since the
    # header comment must be allowed to name the dead pattern it replaced
    code = "\n".join(
        line for line in boot.splitlines() if not line.lstrip().startswith("#")
    )
    assert "seat_worker" in code and 'bash "$0"' not in code
    # kernel forensics come FIRST: the creation log is the only witness a
    # deleted box leaves, so it must carry the module-tree truth at the top
    assert 'log "kernel: $(uname -r)"' in boot and "modules tree" in boot
    assert "modinfo -n vkms" in boot  # names the missing module, if missing
    # the azure-kernel answer (box #5): NO vkms on the VM kernel — the
    # fallback exposes the VM's own DRM card and the compositor comes up on
    # the Hyper-V synthetic fb (Virtual-1). The fallback is the primary path
    # ON CODESPACES, so it must be in the script, not just in the ADR.
    assert "no vkms device" in boot and "renderD" in boot
    # the output name is READ from the compositor (HEADLESS-1 vs VKMS-1 was
    # a TODO-MEASURE) AND passed as -o: wayvnc 0.7.2 parses a bare
    # positional as the BIND ADDRESS (measured getaddrinfo failure)
    assert "hyprctl monitors" in boot and 'wayvnc -r -o "$OUT"' in boot
    # the output name is read through a READINESS LOOP (box #7: the IPC
    # socket lands a beat after the runtime dir, one hyprctl attempt raced
    # it, and the HEADLESS-1 fallback shipped a dead desktop — noVNC said
    # "Failed to connect"); the newest SIG is re-selected per pass so the
    # reuse path cannot pin a stale signature
    assert "readiness loop" in boot and 'for _ in $(seq 1 30); do' in boot
    assert 'wayvnc -r -o "$OUT"' in boot
    # vkms: the no-GPU DRM card the GBM allocator demands — and ONLY vkms
    # nodes get mknod-ed (a leaked host GPU makes EGL refuse llvmpipe)
    assert "modprobe vkms" in boot and "mknod \"/dev/dri/" in boot
    assert "vkms/drm/card" in boot
    assert "--web=/usr/share/novnc" in boot
    # the unbounded kiosk waiter carries over (ADR 0040 correction)
    assert "while ! curl" in boot
    # the X leg is gone: Wayland-only seat, no DISPLAY/XAUTHORITY anywhere
    assert "XAUTHORITY" not in boot
    assert "WAYLAND_DISPLAY" in boot
    # the web daemon joins the seat, and the parked kiosk path travels with
    # the folder (the day this revives, it must launch its OWN kiosk)
    assert "-m dokploy_wizard web" in boot
    assert f"{HYPR_DESKTOP}/kiosk.py" in boot
    assert "hypruse" in boot  # the MCP registration for the box-side agent
    # the signature is DISCOVERED (Hyprland 0.57 ignores a preset HIS) and
    # the handoff file is boot.sh's job, not a config-exec line
    assert "ls -t" in boot and "/tmp/hypr-xenv" in boot

    # HYPRLAND 0.57.2 PARSES CONFIGS WITH THE LUA LEXER (measured: hyprlang
    # syntax dies with "unexpected symbol near '#'"; the legacy conversion
    # lives in start-hyprland, which direct compositor launches bypass) —
    # so the lane config is native Lua (hl.* DSL).
    conf = (ROOT / HYPR_DESKTOP / "hyprland.lua").read_text(encoding="utf-8")
    assert "hl.monitor" in conf
    # measured output name (box #5: the azure VM's Hyper-V synthetic fb is
    # ALSO named Virtual-1 — the same monitor line serves the VM and the
    # local vkms container), not a guessed HEADLESS-1
    assert 'output   = "Virtual-1"' in conf
    assert 'mode     = "1920x1080@60"' in conf
    assert 'hl.bind("SUPER + SHIFT + BACKSPACE", hl.dsp.exit())' in conf  # panic bind

    kiosk = (ROOT / HYPR_DESKTOP / "kiosk.py").read_text(encoding="utf-8")
    # app mode, NOT --kiosk: measured on the seat (noVNC screenshot) that
    # the flag leaves the tab strip on Playwright's persistent-context window
    assert '--app=' in kiosk and '"--kiosk",' not in kiosk
    assert "launch_persistent_context" in kiosk  # the tick must survive restarts
    assert "kiosk-profile" in kiosk
    # the repo root resolves from the DEEPER parked path
    assert "parents[4]" in kiosk


def test_the_parked_twins_are_parked_where_nothing_discovers_them() -> None:
    """The shelving must be REAL: Codespaces discovers .devcontainer/
    devcontainer.json and FIRST-LEVEL .devcontainer/<id>/devcontainer.json —
    so the parked twins live two levels deep, where no picker lists it and
    no create builds it without an explicit --devcontainer-path."""
    for twin in ("fluxbox", "hypr"):
        parked = ROOT / ".devcontainer" / "parked" / twin / "devcontainer.json"
        rel = parked.relative_to(ROOT / ".devcontainer")
        assert rel.parts == ("parked", twin, "devcontainer.json")
        text = parked.read_text(encoding="utf-8")
        # the shelf label leads, and the revival command rides in the body:
        # a parked lane must say HOW to un-park it
        assert "PARKED" in text[:1500] and "--devcontainer-path" in text
    # exactly ONE discoverable config (the default at the root of
    # .devcontainer/) — a first-level folder would reappear in the picker as
    # a duplicate of the default
    first_level = [str(p) for p in (ROOT / ".devcontainer").glob("*/devcontainer.json")]
    assert first_level == []

    # the fluxbox twin keeps the ADR 0040 era's shape buildable: the X11
    # desktop with the passwordless noVNC on 6080 and the --kiosk waiter
    cfg = _load(ROOT / ".devcontainer" / "parked" / "fluxbox" / "devcontainer.json")
    assert cfg["image"] == IMAGE
    features = cfg["features"]
    assert isinstance(features, dict) and any("sshd" in name for name in features)
    desktop = next(opts for name, opts in features.items() if "desktop-lite" in name)
    assert isinstance(desktop, dict)
    assert str(desktop.get("webPort")) == "6080"
    # the operator rule (12-18): noVNC is PASSWORDLESS because GitHub's
    # private-port login is the gate — the feature default must be waived
    assert desktop.get("password") == "noPassword"
    assert "chromium" in str(cfg["postCreateCommand"])  # the feature ships no browser
    assert cfg["forwardPorts"] == [8765, 6080]
    ports = cfg["portsAttributes"]
    assert isinstance(ports, dict)
    assert ports["8765"]["onAutoForward"] == "silent"
    assert ports["6080"]["onAutoForward"] == "openBrowser"
    post_start = str(cfg["postStartCommand"])
    # setsid for BOTH daemons (ADR 0040: nohup alone rides the runner's
    # process group into its grave)
    assert post_start.count("setsid nohup") == 2
    assert ".venv/bin/python -m dokploy_wizard web" in post_start
    # the display export was load-bearing: headless-vs-headed follows the
    # WEB SERVER's environment (browser_profile.has_display)
    assert "setsid nohup env DISPLAY=:1 .venv/bin/python" in post_start
    assert "--kiosk" in post_start and "http://127.0.0.1:8765/" in post_start
    assert "while ! curl" in post_start  # the unbounded waiter, ADR 0040
    assert "https://${CODESPACE_NAME}-8765." in post_start
    assert "https://${CODESPACE_NAME}-6080." in post_start


def test_attach_script_is_pure_text_the_command_lane_was_the_window_storm() -> None:
    script = _attach_script()
    # regression pin for correction 3 (12-18): `code --command` on the web
    # client routes the command into a CLIENT WINDOW, and when none is ready
    # (first load, trust dialog) the router SPAWNS ONE — every call an extra
    # ?ew=true tab, and the layout change never lands (sidebar stayed open
    # through every attempt). The clean room is settings-only now. (The
    # ban is on EXECUTABLE lines; the header comment explains the history.)
    executable = "\n".join(
        line for line in script.splitlines() if not line.lstrip().startswith("#")
    )
    assert "code --command" not in executable
    assert "workbench.action" not in executable
    # the banner is still the documented second door, forwarded URL and all:
    # a browser editor has no localhost, so a clicked localhost link opens an
    # ?ew editor window, not the wizard (12-18 final)
    assert "app.github.dev" in script
    assert "CODESPACE_NAME" in script
    assert "Save" in script  # the write-your-own-terms promise
    # hidden, never locked: the script closes views, it never touches
    # activityBar.location or disables the workbench UI
    assert "activityBar.location" not in script


def test_web_verb_parses_the_codespace_flags() -> None:
    from dokploy_wizard.cli import build_parser

    args = build_parser().parse_args(
        ["web", "--env-file", ".install.env", "--bind", "0.0.0.0",
         "--allow-host", "installer.example", "--allow-host", "other.example"]
    )
    assert args.bind == "0.0.0.0"
    assert args.allow_host == ["installer.example", "other.example"]
    default = build_parser().parse_args(["web"])
    assert default.bind == "127.0.0.1"
    assert default.allow_host == []
