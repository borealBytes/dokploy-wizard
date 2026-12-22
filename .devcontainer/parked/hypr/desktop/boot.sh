#!/usr/bin/env bash
# ADR 0042 — boot the hybrid desktop: Hyprland (vkms output, software GL)
# + wayvnc + websockify/noVNC for the human, and the installer web daemon on
# the seat so the sign-in doors run VISIBLE (rung 4 of the ADR 0041 ladder).
# The kiosk browser is the project's own Playwright chromium — Ubuntu's
# `chromium` deb is a snap stub that cannot run in a container.
#
# DEGRADE, NEVER DIE (measured 12-18: the first confirmation box exit-1'd at
# the compositor wait, GitHub read the failed postStart as a provisioning
# failure and DELETED a box whose installer would otherwise have served;
# the second box stayed alive but SILENT — the lifecycle's postCreate apt
# chain died on the base image's missing add-apt-repository and postStart
# never ran at all, and NO log was fetchable from a plain token). So: the
# desktop apt set moved INTO this script (the lifecycle keeps only the
# Python bootstrap, which the default branch proves healthy), this script
# always exits 0, and its whole transcript lands in /tmp/dw-bootlog/
# build.log SERVED ON :8766 from the first second — the creation-log truth
# is now fetchable with nothing but the codespace token, from any state the
# rest of the lane ends up in.
#
# ONE ACT, run inline (obituary V, box #6 12-19): an earlier shape detached
# a seat worker as `setsid nohup bash "$0" --seat` and returned — the worker
# printed NOTHING on the real Codespaces runner (it lived under a plain
# `bash -c` locally; the detached re-exec of the script's own path died at
# birth there and the transcript never learned why, while the python server
# detached one line earlier survived its probes for 35 minutes). Every
# long-lived child here is an inline `bash -c` setsid detach that needs no
# script path at all, so the whole re-exec class is structurally gone: the
# script runs the seat itself (apt minutes included — Codespaces tolerates
# minutes-long lifecycle commands), and dies happy when done.
set -u
log() { printf '[hypr-boot] %s\n' "$*"; }

REPO="$(cd "$(dirname "$0")/../../../" && pwd)"
# the venv can live outside the repo (DW_VENV) — the local test container
# mounts the real worktree, and a second interpreter would fight the host's
# .venv (measured: host uv rebuilt it to 3.14 and the noble 3.12 side lost
# its binary). Codespaces leaves the default: repo .venv.
VENV="${DW_VENV:-.venv}"
case "$VENV" in /*) VENV_ABS="$VENV";; *) VENV_ABS="$REPO/$VENV";; esac

# $USER is an illusion in non-login shells (docker exec AND the devcontainer
# lifecycle both hand us a bare env — measured 12-18 first local boot:
# "USER: unbound variable" under set -u). id -un always answers.
RUNTIME_USER="$(id -un)"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/runtime-$RUNTIME_USER}"
mkdir -p "$XDG_RUNTIME_DIR" && chmod 700 "$XDG_RUNTIME_DIR"
# software GL: no GPU in the VM, llvmpipe everywhere, hide the logo nag
export LIBGL_ALWAYS_SOFTWARE=1 GALLIUM_DRIVER=llvmpipe
BUILDLOG_DIR=/tmp/dw-bootlog
BUILDLOG="$BUILDLOG_DIR/build.log"

forensics() {
    # Kernel truth FIRST: the local container proved vkms rode a HOST-loaded
    # module (kernel 7.0.0-48 vs /lib/modules trees 6.11-6.14) — a Codespaces
    # VM loads its own kernel's modules and may simply not carry vkms.
    log "kernel: $(uname -r)"
    ls /lib/modules 2>/dev/null | sed "s/^/$PREFIX modules tree: /" \
        || log "no /lib/modules (runArgs -v missing?)"
    if ! sudo -n modprobe vkms enable_overlay=1 2>/dev/null; then
        log "WARNING: vkms modprobe failed (cap SYS_MODULE + /lib/modules); modinfo: $(modinfo -n vkms 2>&1 | head -1)"
    fi
    # udev never runs in a container, so the nodes are mknod-ed by hand —
    # UNCONDITIONALLY and idempotently (measured: a gated pass skipped and
    # the later vkms card had no node). EEXIST skips; no udevd owns
    # permissions, so nodes go 666. ONLY vkms nodes: a LOCAL container
    # leaks the host GPU into sysfs, aquamarine prefers it, and EGL then
    # refuses llvmpipe outright ("Not allowed to force software rendering
    # when API explicitly selects a hardware device", measured). No node,
    # no KMS temptation — deterministic on any host. If vkms did not load,
    # fall back to every card (a real GPU box should use its GPU).
    sudo -n mkdir -p /dev/dri
    VKMS_NODES=$(find /sys/devices -maxdepth 6 -path "*vkms/drm/card*" -name dev 2>/dev/null || true)
    if [ -n "$VKMS_NODES" ]; then
        NODES="$VKMS_NODES $(find /sys/devices -maxdepth 6 -path '*vkms/drm/renderD*' -name dev 2>/dev/null || true)"
    else
        log "no vkms device — exposing host DRM nodes instead"
        NODES="$(ls /sys/class/drm/card*/dev /sys/class/drm/renderD*/dev 2>/dev/null || true)"
    fi
    for dev in $NODES; do
        nm=$(basename "$(dirname "$dev")")
        majmin=$(cat "$dev")
        sudo -n mknod "/dev/dri/$nm" c "${majmin%:*}" "${majmin#*:}" 2>/dev/null || true
        sudo -n chmod 666 "/dev/dri/$nm" 2>/dev/null || true
    done
    ls /dev/dri 2>/dev/null | sed "s/^/$PREFIX dri node: /" || true
}
PREFIX='[hypr-boot]'

apt_desktop_set() {
    # The desktop set lives HERE, not in postCreateCommand: the base image
    # lacks add-apt-repository (measured: `command -v` empty on
    # mcr.microsoft.com/devcontainers/base:ubuntu-24.04), and an apt chain
    # in the lifecycle stage that fails STOPS the lifecycle — box #2's
    # postStart never ran and the box served nothing.
    # Idempotent by the binary's own presence; first boot pays minutes.
    command -v Hyprland >/dev/null 2>&1 && return 0
    log "desktop set missing — apt (first boot; minutes)"
    sudo -n apt-get update -qq || log "apt update rc $?"
    sudo -n apt-get install -y -qq --no-install-recommends \
        software-properties-common python3-pip python3-venv \
        || log "apt prereqs rc $?"
    sudo -n add-apt-repository -y ppa:cppiber/hyprland \
        || log "PPA add failed — hyprland will not resolve"
    sudo -n apt-get update -qq || log "apt update (ppa) rc $?"
    # NO chromium (snap stub on noble), NO xwayland, NO seatd: the seat runs
    # libseat's noop backend and the browsers run Wayland-native (measured:
    # seatd's VT-bound seat never activates without /dev/tty0)
    sudo -n apt-get install -y -qq --no-install-recommends \
        hyprland wayvnc novnc websockify kmod dbus dbus-x11 \
        libgl1-mesa-dri mesa-utils fonts-dejavu-core \
        || log "apt desktop set rc $?"
}

seat_worker() {
    PREFIX='[hypr-seat]'
    log "seat pass up (inline)"
    # kernel truth BEFORE anything that can eat minutes (doctrine: the
    # transcript must carry the verdict even if the next command dies)
    log "kernel: $(uname -r) (pre-apt; module trees follow the apt pass)"
    apt_desktop_set
    forensics

    Hypr_conf="$REPO/.devcontainer/parked/hypr/desktop/hyprland.lua"
    # aquamarine opens DRM cards through libseat. A container has no logind,
    # and seatd is a dead end HERE (measured 12-18): its seat is VT-bound,
    # there is no /dev/tty0, so the client can never become ACTIVE and every
    # device open answers "client is not active". libseat's NOOP backend is
    # the container answer — direct opens (the device-cgroup rule is the
    # guard, not seat arbitration). Wall chain, all measured: allocator
    # (vkms) -> cgroup (226 rule) -> seat (noop) -> socket probe -> output
    # name (hyprctl). Idempotent for reruns: a running compositor is REUSED.
    if pgrep -x Hyprland >/dev/null 2>&1; then
        log "Hyprland already running — reusing it"
    elif command -v Hyprland >/dev/null 2>&1; then
        setsid nohup dbus-run-session -- env HYPRLAND_NO_SD_SESSION=1 LIBSEAT_BACKEND=noop \
            Hyprland --config "$Hypr_conf" > /tmp/hypr-boot.log 2>&1 &
    fi
    SEAT=1
    SOCK=""
    for _ in $(seq 1 60); do
        for cand in "$XDG_RUNTIME_DIR/wayland-1" "$XDG_RUNTIME_DIR/hypr/wayland-1"; do
            [ -S "$cand" ] && SOCK="$cand" && break 2
        done
        sleep 1
    done
    if [ -z "$SOCK" ]; then
        SEAT=0
        log "DEGRADED: no wayland socket — boot log follows:"
        tail -n 40 /tmp/hypr-boot.log 2>/dev/null || true
        CRASH=$(ls -t "${HOME:-/tmp}"/.cache/hyprland/hyprlandCrashReport*.txt 2>/dev/null | head -1 || true)
        if [ -n "$CRASH" ]; then
            log "crash report $CRASH:"
            grep -E 'ERR|CRIT' "$CRASH" | head -12 || true
        fi
    fi
    # Handoff for later shells (postStart inherits nothing; any operator
    # shell sources this). Written on EVERY verdict — degraded carries an
    # empty WAYLAND_DISPLAY, the honest value, so sourcing is always safe.
    # X variables are gone on purpose: the seat is Wayland-only and the
    # browsers go native ozone (Xwayland is lazy/untriggered, and config
    # exec with single quotes dies in Hyprland's parser — both measured).
    if [ "$SEAT" = 1 ]; then
        # wayvnc resolves its parent through the env, not the path we probed
        export WAYLAND_DISPLAY="$(basename "$SOCK")"
        log "compositor up on $WAYLAND_DISPLAY"
        # The IPC socket lives under the signature Hyprland MINTED for
        # itself (a preset HYPRLAND_INSTANCE_SIGNATURE is ignored at 0.57.2)
        # — newest dir in $XDG_RUNTIME_DIR/hypr.
        SIG=""
        if [ -d "$XDG_RUNTIME_DIR/hypr" ]; then
            SIG="$(ls -t "$XDG_RUNTIME_DIR/hypr" | head -1)"
        fi
        [ -n "$SIG" ] && export HYPRLAND_INSTANCE_SIGNATURE="$SIG"
        command -v hyprctl >/dev/null 2>&1 && hyprctl monitors 2>&1 | sed "s/^/$PREFIX /" || true
    fi
    umask 077
    printf 'export XDG_RUNTIME_DIR=%s WAYLAND_DISPLAY=%s HYPRLAND_INSTANCE_SIGNATURE=%s\n' \
        "$XDG_RUNTIME_DIR" "${WAYLAND_DISPLAY:-}" "${HYPRLAND_INSTANCE_SIGNATURE:-}" > "$BUILDLOG_DIR/xenv"
    cp "$BUILDLOG_DIR/xenv" /tmp/hypr-xenv
    umask 022
    [ "$SEAT" = 1 ] || log "DEGRADED: serving headless doors; noVNC offline this boot"

    # The installer daemon — the worker starts it AFTER the seat verdict so
    # the doors inherit the right display env (visible rung-4 windows when
    # the compositor is up; headless fallback via
    # browser_profile.has_display when it is not). The :8766 build server
    # carries the page-truth gap while apt and Hyprland take their minutes.
    SEAT_ENV=""
    if [ "$SEAT" = 1 ]; then
        SEAT_ENV="WAYLAND_DISPLAY='$WAYLAND_DISPLAY' HYPRLAND_INSTANCE_SIGNATURE='${HYPRLAND_INSTANCE_SIGNATURE:-}'"
    fi
    setsid nohup bash -c "cd '$REPO' && exec env $SEAT_ENV \
        '$VENV_ABS/bin/python' -m dokploy_wizard web --env-file .install.env --port 8765 --bind 0.0.0.0" \
        > /tmp/hypr-web.log 2>&1 &
    [ "$SEAT" = 1 ] || return 0

    # human view: wayvnc (no password — GitHub's private-port auth is the
    # gate, ADR 0040 carries over) fronted by websockify on 6080 with the
    # noVNC client; -r renders the cursor server-side. NOTE the 0.7.2
    # (noble) CLI shape: the output is -o, NOT a positional — a bare "$OUT"
    # parses as the BIND ADDRESS (measured getaddrinfo failure).
    # The OUTPUT NAME needs a readiness loop: the IPC socket appears a beat
    # AFTER the runtime dir Hyprland creates, and one hyprctl attempt raced
    # it (box #7: "Couldn't connect … .socket.sock (4)" → fallback
    # HEADLESS-1 → wayvnc exited on a name the compositor never had → noVNC
    # "Failed to connect"). The fallback stays for a compositor with no
    # aquamarine at all — it must not paper over THIS race, hence the wait.
    OUT=""
    for _ in $(seq 1 30); do
        # re-select the newest signature each pass too: the REUSE path (a
        # compositor already up) must not trust a SIG minted before it
        if [ -d "$XDG_RUNTIME_DIR/hypr" ]; then
            SIG2=$(ls -t "$XDG_RUNTIME_DIR/hypr" | head -1)
            [ -n "$SIG2" ] && export HYPRLAND_INSTANCE_SIGNATURE="$SIG2"
        fi
        OUT=$(hyprctl monitors 2>/dev/null | awk '/^Monitor/{print $2; exit}')
        [ -n "$OUT" ] && break
        sleep 1
    done
    [ -n "$OUT" ] || OUT=HEADLESS-1
    log "wayvnc output: $OUT"
    setsid nohup wayvnc -r -o "$OUT" 127.0.0.1 5900 \
        > /tmp/hypr-wayvnc.log 2>&1 &
    setsid nohup websockify 6080 127.0.0.1:5900 --web=/usr/share/novnc \
        > /tmp/hypr-websockify.log 2>&1 &

    # kiosk: the unbounded waiter (ADR 0040 — a capped budget once painted a
    # frozen error wall), then the project's own chromium on the compositor
    setsid nohup bash -c "while ! curl -sf -o /dev/null http://127.0.0.1:8765/; do sleep 5; done; cd '$REPO' && exec '$VENV_ABS/bin/python' .devcontainer/parked/hypr/desktop/kiosk.py" \
        > /tmp/hypr-kiosk.log 2>&1 &

    # register hypruse for the box-side opencode (the binary lands from
    # postCreate's uv tool; the env rides the fresh handoff)
    python3 - <<'PY' || log "hypruse registration skipped (non-fatal)"
import json, os, pathlib, shutil

tool = shutil.which("hypruse") or str(pathlib.Path.home() / ".local/bin/hypruse")
cfg_dir = pathlib.Path.home() / ".config" / "opencode"
cfg = cfg_dir / "opencode.json"
data = {}
if cfg.exists():
    try:
        data = json.loads(cfg.read_text())
    except json.JSONDecodeError:
        pass  # a broken file is not ours to parse; overwrite the entry only
data.setdefault("mcp", {})["hypruse"] = {
    "type": "local",
    "command": [tool],
    "environment": {
        "WAYLAND_DISPLAY": os.environ.get("WAYLAND_DISPLAY", ""),
        "HYPRLAND_INSTANCE_SIGNATURE": os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", ""),
        "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", ""),
    },
    "enabled": True,
}
cfg_dir.mkdir(parents=True, exist_ok=True)
tmp = cfg.with_suffix(".json.tmp")
tmp.write_text(json.dumps(data, indent=2) + "\n")
os.replace(tmp, cfg)
print(f"hypruse mcp registered -> {tool}")
PY
}

# ---------------- postStart proper (INLINE — no re-exec, obituary V) ----------------
mkdir -p "$BUILDLOG_DIR"
if ! curl -s -o /dev/null --max-time 1 http://127.0.0.1:8766/ 2>/dev/null; then
    # the page-truth server, bound BEFORE anything else can die. Plain
    # stdlib http on /tmp/dw-bootlog: build.log, xenv, access.log — whatever
    # the lane knows, the token-holding operator can fetch.
    setsid nohup python3 -m http.server 8766 --bind 0.0.0.0 --directory "$BUILDLOG_DIR" \
        >> "$BUILDLOG_DIR/access.log" 2>&1 &
fi
exec >> "$BUILDLOG" 2>&1
log "boot up (evidence bound; seat pass inline)"
seat_worker
if [ "${SEAT:-0}" = 0 ]; then
    echo "DEGRADED: no compositor this boot — the installer serves and the"
    echo "  claim doors run HEADLESS; noVNC is offline. Kernel/vkms forensics"
    echo "  are in the transcript above (this file)."
fi

CS="${CODESPACE_NAME:-local}-8765.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-app.github.dev}"
VNC="${CODESPACE_NAME:-local}-6080.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-app.github.dev}"
EVD="${CODESPACE_NAME:-local}-8766.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-app.github.dev}"
echo "installer: https://$CS/ (kiosk paints it when the seat comes up)"
echo "desktop:   https://$VNC/vnc.html (noVNC on Hyprland, no password)"
echo "evidence:  https://$EVD/build.log (this transcript, fetchable in ANY state)"
exit 0
