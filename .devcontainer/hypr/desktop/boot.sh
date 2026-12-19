#!/usr/bin/env bash
# ADR 0042 — boot the hybrid desktop: Hyprland (headless output, software GL)
# + wayvnc + websockify/noVNC for the human, and the installer web daemon
# carrying the compositor's DISPLAY so the sign-in doors run VISIBLE (rung 4
# of the ADR 0041 ladder). The kiosk browser is the project's own Playwright
# chromium — Ubuntu's `chromium` deb is a snap stub that cannot run in a
# container (measured on the distro), and the doors already manage this one
# binary. Everything detaches with setsid: the lifecycle runner kills the
# postStart process GROUP on return (ADR 0040, measured).
set -u
log() { printf '[hypr-boot] %s\n' "$*"; }

REPO="$(cd "$(dirname "$0")/../../.." && pwd)"
# the venv can live outside the repo (DW_VENV) — the local test container
# mounts the real worktree, and a second interpreter would fight the host's
# .venv (measured: host uv rebuilt it to 3.14 and the noble 3.12 side lost
# its binary). Codespaces leaves the default: repo .venv.
VENV="${DW_VENV:-.venv}"
case "$VENV" in /*) VENV_ABS="$VENV";; *) VENV_ABS="$REPO/$VENV";; esac

# ---- DRM for the allocator: no GPU, no /dev/dri ----
# Measured (aquamarine 0.16 source + local boot): CBackend needs a GBM
# allocator, GBM needs a DRM fd, and the headless backend has no render node
# to offer — "Cannot open backend: no allocator available" kills Hyprland
# even before the headless monitor gets to exist. The kernel's vkms is the
# no-GPU answer: a virtual card + llvmpipe renders everything. The lane
# therefore carries runArgs --cap-add=SYS_MODULE and the VM's /lib/modules
# (ro); udev never runs in a container, so the nodes are mknod-ed by hand —
# UNCONDITIONALLY and idempotently (measured: when /dev already carried
# stale cards the gated pass skipped, and the vkms card0 that appeared
# later had no node — "Couldn't open device /dev/dri/card0"). EEXIST
# skips; no udevd owns permissions, so nodes go 666.
# THIRD local wall (measured): a LOCAL container leaks the host's real GPU
# into sysfs (a card at pci id 10de:2786), aquamarine prefers it, and EGL
# refuses llvmpipe once a hardware device is selected ("Not allowed to
# force software rendering when API explicitly selects a hardware device").
# A Codespaces VM has no GPU so it never trips — but the lane mknods ONLY
# the vkms nodes anyway: no node for the leaked card means no KMS device
# for aquamarine, so the software stack is deterministic on any host. If
# vkms did not load, fall back to exposing every card (a real GPU box
# should use its GPU).
# Kernel forensics FIRST (measured 12-18: the first Codespaces confirmation
# box died with exactly this much ambiguity — the VM kernel may not carry
# vkms at all, and these lines settle which wall we are at; log() lands in
# the creation log).
log "kernel: $(uname -r)"
ls /lib/modules 2>/dev/null | sed 's/^/[hypr-boot] modules tree: /' \
    || log "no /lib/modules (runArgs -v missing?)"
if ! sudo -n modprobe vkms enable_overlay=1 2>/dev/null; then
    log "WARNING: vkms modprobe failed (cap SYS_MODULE + /lib/modules); modinfo: $(modinfo -n vkms 2>&1 | head -1)"
fi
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
ls /dev/dri 2>/dev/null | sed 's/^/[hypr-boot] dri node: /' || true

# $USER is an illusion in non-login shells (docker exec AND the devcontainer
# lifecycle both hand us a bare env — measured 12-18 first local boot:
# "USER: unbound variable" under set -u). id -un always answers.
RUNTIME_USER="$(id -un)"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/runtime-$RUNTIME_USER}"
mkdir -p "$XDG_RUNTIME_DIR" && chmod 700 "$XDG_RUNTIME_DIR"
# HYPRLAND_INSTANCE_SIGNATURE is NOT preset: measured 12-18, Hyprland 0.57.2
# ignores an inherited value and mints its own hash signature — discovered
# from the socket dir below instead (hyprctl/wayvnc/kiosk all need the real
# value).
# no GPU AND usually no /dev/dri in a container or a Codespaces VM: see the
# vkms block above (the DRM/GBM allocator wall — HYPRLAND_BACKEND is a no-op
# here, the headless-first ordering is compiled into 0.57.2).
# software GL: force llvmpipe everywhere and hide the logo nag
export LIBGL_ALWAYS_SOFTWARE=1 GALLIUM_DRIVER=llvmpipe

Hypr_conf="$REPO/.devcontainer/hypr/desktop/hyprland.lua"
# aquamarine opens DRM cards through libseat. A container has no logind, and
# seatd is a dead end HERE (measured 12-18): its seat is VT-bound, there is
# no /dev/tty0 in a container, so the client can never become ACTIVE and
# every device open answers "client is not active". libseat's NOOP backend
# is the container answer — direct opens (the device-cgroup rule is what
# guards them, not seat arbitration). Seat wall chain, all measured:
# allocator (vkms) -> cgroup (226 rule) -> seat (noop, not seatd VT).
# Idempotent for reruns (the local test loop re-runs this step against a
# live container): a compositor that already runs is REUSED, not stacked.
if pgrep -x Hyprland >/dev/null 2>&1; then
    log "Hyprland already running — reusing it"
else
    setsid nohup dbus-run-session -- env HYPRLAND_NO_SD_SESSION=1 LIBSEAT_BACKEND=noop \
        Hyprland --config "$Hypr_conf" > /tmp/hypr-boot.log 2>&1 &
fi

# wait for the compositor's own socket — bounded, LOUD, and NON-FATAL
# (measured 12-18: the first confirmation box exit-1'd at this very wait,
# GitHub read the postStart failure as a provisioning failure and DELETED a
# box whose installer would otherwise have served — the seat is a nicety,
# the daemon must outlive it). Degraded: installer serves, doors run
# headless (browser_profile.has_display answers the call), noVNC waits for
# a good boot.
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
    log "DEGRADED: Hyprland never published a wayland socket — boot log follows:"
    tail -n 40 /tmp/hypr-boot.log || true
    CRASH=$(ls -t "${HOME:-/tmp}"/.cache/hyprland/hyprlandCrashReport*.txt 2>/dev/null | head -1 || true)
    if [ -n "$CRASH" ]; then
        log "crash report $CRASH:"
        grep -E 'ERR|CRIT' "$CRASH" | head -12 || true
    fi
fi
if [ "$SEAT" = 1 ]; then
# wayvnc resolves its parent through the env, not the path we probed
export WAYLAND_DISPLAY="$(basename "$SOCK")"
log "compositor up on $WAYLAND_DISPLAY"
# The IPC socket (and everything hyprctl needs) lives under the signature
# Hyprland minted for itself — newest dir in $XDG_RUNTIME_DIR/hypr. Measured
# socket layout 12-18: wayland socket at $XDG_RUNTIME_DIR/wayland-1, IPC at
# $XDG_RUNTIME_DIR/hypr/<sig>/.socket.sock.
SIG=""
if [ -d "$XDG_RUNTIME_DIR/hypr" ]; then
    SIG="$(ls -t "$XDG_RUNTIME_DIR/hypr" | head -1)"
fi
[ -n "$SIG" ] && export HYPRLAND_INSTANCE_SIGNATURE="$SIG"
# ground truth for the wayvnc output name (HEADLESS-1 vs VKMS-1 depends on
# which backend owns the headless monitor — this line settles it per boot)
command -v hyprctl >/dev/null 2>&1 && hyprctl monitors 2>&1 | sed 's/^/[hypr-boot] /' || true

# human view: wayvnc (no password — GitHub's private-port auth is the gate,
# ADR 0040's passwordless decision carries over) fronted by websockify on the
# SAME 6080 with the SAME /vnc.html path; -r renders the cursor server-side
# so noVNC viewers and hypruse screenshots agree on where it is. NOTE the
# 0.7.2 (noble) CLI shape: the output is -o, NOT a positional — a bare
# "$OUT" was parsed as the BIND ADDRESS ("Failed to get address info"
# for HEADLESS-1, measured; newer wayvnc takes it positionally).
OUT=$(hyprctl monitors 2>/dev/null | awk '/^Monitor/{print $2; exit}')
[ -n "$OUT" ] || OUT=HEADLESS-1
log "wayvnc output: $OUT"
setsid nohup wayvnc -r -o "$OUT" 127.0.0.1 5900 \
    > /tmp/hypr-wayvnc.log 2>&1 &
setsid nohup websockify 6080 127.0.0.1:5900 --web=/usr/share/novnc \
    > /tmp/hypr-websockify.log 2>&1 &
fi

# Seat handoff for later shells (postStart inherits nothing; the daemon's
# children and any operator docker-exec source this file). X variables are
# gone on purpose — the seat is Wayland-only and the browsers go native
# ozone (Xwayland is lazy and untriggered; a config exec with single quotes
# dies in Hyprland's own parser, both measured 12-18).
umask 077
printf 'export XDG_RUNTIME_DIR=%s WAYLAND_DISPLAY=%s HYPRLAND_INSTANCE_SIGNATURE=%s\n' \
    "$XDG_RUNTIME_DIR" "${WAYLAND_DISPLAY:-}" "${HYPRLAND_INSTANCE_SIGNATURE:-}" > /tmp/hypr-xenv
umask 022

# (a degraded boot writes the same file with an empty WAYLAND_DISPLAY, so
# sourcing it is always safe)
# the installer daemon — ALWAYS starts (the degrade rule). On the seat the
# doors run visible; with no seat the daemon carries no display env and the
# doors fall back to headless (ADR 0041's ladder). setsid or the lifecycle
# runner's process-group kill eats it when postStart returns.
SEAT_ENV=""
if [ "$SEAT" = 1 ]; then
    SEAT_ENV="WAYLAND_DISPLAY='$WAYLAND_DISPLAY' HYPRLAND_INSTANCE_SIGNATURE='${HYPRLAND_INSTANCE_SIGNATURE:-}'"
fi
setsid nohup bash -c "cd '$REPO' && exec env $SEAT_ENV \
    '$VENV_ABS/bin/python' -m dokploy_wizard web --env-file .install.env --port 8765 --bind 0.0.0.0" \
    > /tmp/hypr-web.log 2>&1 &

# kiosk: the unbounded waiter (ADR 0040 — a capped budget once painted a
# frozen error wall), then the project's own chromium on the compositor.
# Seat-only: a windowed browser with no compositor is a crash loop.
if [ "$SEAT" = 1 ]; then
    setsid nohup bash -c "while ! curl -sf -o /dev/null http://127.0.0.1:8765/; do sleep 5; done; cd '$REPO' && exec '$VENV_ABS/bin/python' .devcontainer/hypr/desktop/kiosk.py" \
        > /tmp/hypr-kiosk.log 2>&1 &
fi

# register hypruse for the box-side opencode (pip-tools of this repo already
# ship uv; the binary lives in ~/.local/bin from postCreate)
python3 - <<'PY' || log "hypruse registration skipped (non-fatal)"
import json, os, pathlib, shutil

tool = shutil.which("hypruse") or str(pathlib.Path.home() / ".local/bin/hypruse")
cfg_dir = pathlib.Path.home() / ".config/opencode"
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
        "WAYLAND_DISPLAY": os.environ.get("WAYLAND_DISPLAY", "wayland-1"),
        "HYPRLAND_INSTANCE_SIGNATURE": os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", ""),
        "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/tmp/runtime-{os.getlogin()}"),
    },
    "enabled": True,
}
cfg_dir.mkdir(parents=True, exist_ok=True)
tmp = cfg.with_suffix(".json.tmp")
tmp.write_text(json.dumps(data, indent=2) + "\n")
os.replace(tmp, cfg)
print(f"hypruse mcp registered -> {tool}")
PY

# creation-log banner (capped probe, informational — the waiter is real)
code=000
for _ in 1 2 3 4 5 6; do
    sleep 5
    code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8765/ || true)
    [ "$code" != 000 ] && break
done
echo "installer probe: $code (kiosk waiter starts the browser whenever it binds)"
if [ "$SEAT" = 0 ]; then
    echo "DEGRADED: no compositor this boot — installer serves and doors run HEADLESS;"
    echo "  noVNC/seat offline. Kernel/vkms forensics are at the top of this log."
fi
echo "installer: https://${CODESPACE_NAME}-8765.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-app.github.dev}/"
echo "desktop:   https://${CODESPACE_NAME}-6080.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-app.github.dev}/ (noVNC on Hyprland, no password)"
exit 0
