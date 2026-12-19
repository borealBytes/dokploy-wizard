# ADR 0040: the Codespaces lane's shape, pinned. The devcontainer.json files
# are configuration nobody imports at test time — without this file they can
# rot silently (a renamed script, a dropped flag) and the first fork to try
# the lane discovers it. So the contract is asserted here instead.
#
# ADR 0042 (12-19 inversion): the DEFAULT lane is the Wayland hybrid; the
# X11 (fluxbox) and headless twins are PARKED two levels deep. The image and
# user pins below are NOT opinions: the first codespace drives died on
# "recovery mode: container error" (base:ubuntu-24.04 carries no python3
# and no `codespace` user) and on reaped provisioning (an `exit 1` in
# postStart) — every measurement the pins encode is an obituary in ADR 0042.

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).parents[2]

IMAGE = "mcr.microsoft.com/devcontainers/python:3.12"
HYPR_IMAGE = "mcr.microsoft.com/devcontainers/base:ubuntu-24.04"


def _load(path: Path) -> dict[str, object]:
    # devcontainer.json is JSONC (line comments allowed); the lane's files
    # only use line comments, so a cheap stripper keeps the stdlib parse
    text = re.sub(r"^\s*//.*$", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE)
    loaded = json.loads(text)
    assert isinstance(loaded, dict)
    return loaded


def _attach_script() -> str:
    return (ROOT / "tools" / "codespace-attach.sh").read_text(encoding="utf-8")


def test_default_config_is_the_wayland_hybrid_kiosk() -> None:
    """ADR 0042, default since the 12-19 box-#5 confirmation: Hyprland +
    wayvnc/noVNC + the self-instrumented boot. Pins the shape five boxes
    paid for — the first boot can least afford to get these wrong."""
    lane = ROOT / ".devcontainer" / "devcontainer.json"
    cfg = _load(lane)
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
    assert post_create == "bash .devcontainer/desktop/lifecycle.sh post-create"
    assert update_content == "bash .devcontainer/desktop/lifecycle.sh update-content"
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
    assert "bash .devcontainer/desktop/boot.sh; }" in post_start
    # dated heartbeat as the stage's first act: if the stage ran, the
    # evidence page proves it
    assert "[hypr-poststart]" in post_start
    assert str(cfg["postAttachCommand"]).endswith("tools/codespace-attach.sh")

    boot = (ROOT / ".devcontainer" / "desktop" / "boot.sh").read_text(encoding="utf-8")
    life = (ROOT / ".devcontainer" / "desktop" / "lifecycle.sh").read_text(encoding="utf-8")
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
    # degraded daemon (no display env) still serves the installer, and the
    # doors fall back to headless via browser_profile.has_display.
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
    # the web daemon joins the seat — the doors' visibility depends on it
    assert "-m dokploy_wizard web" in boot
    assert "hypruse" in boot  # the MCP registration for the box-side agent
    # the signature is DISCOVERED (Hyprland 0.57 ignores a preset HIS) and
    # the handoff file is boot.sh's job, not a config-exec line
    assert "ls -t" in boot and "/tmp/hypr-xenv" in boot

    # HYPRLAND 0.57.2 PARSES CONFIGS WITH THE LUA LEXER (measured: hyprlang
    # syntax dies with "unexpected symbol near '#'"; the legacy conversion
    # lives in start-hyprland, which direct compositor launches bypass) —
    # so the lane config is native Lua (hl.* DSL).
    conf = (ROOT / ".devcontainer" / "desktop" / "hyprland.lua").read_text(encoding="utf-8")
    assert "hl.monitor" in conf
    # measured output name (box #5: the azure VM's Hyper-V synthetic fb is
    # ALSO named Virtual-1 — the same monitor line serves the VM and the
    # local vkms container), not a guessed HEADLESS-1
    assert 'output   = "Virtual-1"' in conf
    assert 'mode     = "1920x1080@60"' in conf
    assert 'hl.bind("SUPER + SHIFT + BACKSPACE", hl.dsp.exit())' in conf  # panic bind

    kiosk = (ROOT / ".devcontainer" / "desktop" / "kiosk.py").read_text(encoding="utf-8")
    # app mode, NOT --kiosk: measured on the seat (noVNC screenshot) that
    # the flag leaves the tab strip on Playwright's persistent-context window
    assert '--app=' in kiosk and '"--kiosk",' not in kiosk
    assert "launch_persistent_context" in kiosk  # the tick must survive restarts
    assert "kiosk-profile" in kiosk


def test_the_parked_twins_are_parked_where_nothing_discovers_them() -> None:
    """The shelving must be REAL: Codespaces discovers .devcontainer/
    devcontainer.json and FIRST-LEVEL .devcontainer/<id>/devcontainer.json —
    so the parked twins live two levels deep, where no picker lists it and
    no create builds it without an explicit --devcontainer-path."""
    for twin in ("headless", "fluxbox"):
        parked = ROOT / ".devcontainer" / "parked" / twin / "devcontainer.json"
        rel = parked.relative_to(ROOT / ".devcontainer")
        assert rel.parts == ("parked", twin, "devcontainer.json")
        header = parked.read_text(encoding="utf-8")[:1500]
        assert "PARKED" in header and "devcontainer.json" in header
    # the old kiosk SIBLING and the hypr OPT-IN folder are gone — one-level
    # folders reappear in the picker as duplicates of the default
    assert not (ROOT / ".devcontainer" / "kiosk").exists()
    assert not (ROOT / ".devcontainer" / "hypr").exists()

    # the headless twin, pinned intact for the day it revives: the app
    # itself is the auto-opened tab, no desktop in between
    parked = ROOT / ".devcontainer" / "parked" / "headless" / "devcontainer.json"
    cfg = _load(parked)
    assert cfg["image"] == IMAGE
    assert cfg["remoteUser"] == "vscode"
    update = str(cfg["updateContentCommand"])
    assert "--extra claim" in update and "install-deps chromium" in update
    ports = cfg["portsAttributes"]
    assert isinstance(ports, dict)
    lane = ports["8765"]
    assert isinstance(lane, dict) and lane["onAutoForward"] == "openBrowser"
    assert cfg["forwardPorts"] == [8765]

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
