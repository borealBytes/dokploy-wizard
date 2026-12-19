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
if true; then
    sudo -n modprobe vkms enable_overlay=1 2>/dev/null \
        || log "WARNING: vkms modprobe failed (needs cap SYS_MODULE + /lib/modules) — Hyprland will crash on backend"
    if [ -d /sys/class/drm ]; then
        sudo -n mkdir -p /dev/dri
        for d in /sys/class/drm/card* /sys/class/drm/renderD*; do
            [ -e "$d/dev" ] || continue
            nm=$(basename "$d")
            majmin=$(cat "$d/dev")
            sudo -n mknod "/dev/dri/$nm" c "${majmin%:*}" "${majmin#*:}" 2>/dev/null || true
            sudo -n chmod 666 "/dev/dri/$nm" 2>/dev/null || true
        done
    fi
    ls /dev/dri 2>/dev/null | sed 's/^/[hypr-boot] dri node: /' || true
fi

# $USER is an illusion in non-login shells (docker exec AND the devcontainer
# lifecycle both hand us a bare env — measured 12-18 first local boot:
# "USER: unbound variable" under set -u). id -un always answers.
RUNTIME_USER="$(id -un)"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/runtime-$RUNTIME_USER}"
mkdir -p "$XDG_RUNTIME_DIR" && chmod 700 "$XDG_RUNTIME_DIR"
export HYPRLAND_INSTANCE_SIGNATURE=hypr
# no GPU AND usually no /dev/dri in a container or a Codespaces VM: see the
# vkms block above (the DRM/GBM allocator wall — HYPRLAND_BACKEND is a no-op
# here, the headless-first ordering is compiled into 0.57.2).
# software GL: force llvmpipe everywhere and hide the logo nag
export LIBGL_ALWAYS_SOFTWARE=1 GALLIUM_DRIVER=llvmpipe

Hypr_conf="$REPO/.devcontainer/hypr/desktop/hyprland.conf"
# aquamarine opens DRM cards through libseat — and a container has no
# logind to answer (measured: "libseat: Couldn't open device" on every
# card even with 666 nodes). seatd answers; seatd-launch as a plain user
# cannot bind /run/seatd.sock (measured: "Could not bind socket: Permission
# denied"), so the daemon runs via sudo, group-accessible, and Hyprland
# joins by env. The container carries --group-add=video (runArgs).
if [ ! -S /run/seatd.sock ]; then
    # daemon stays ROOT (it opens DRM nodes on clients' behalf); only the
    # socket's access is widened — measured: 0660 root:video and docker-exec
    # sessions do not reliably carry the supplementary group.
    setsid nohup sudo -n seatd -g video > /tmp/hypr-seatd.log 2>&1 &
    for _ in 1 2 3 4 5; do [ -S /run/seatd.sock ] && break; sleep 1; done
    sudo -n chmod 666 /run/seatd.sock 2>/dev/null || true
fi
setsid nohup dbus-run-session -- env HYPRLAND_NO_SD_SESSION=1 LIBSEAT_BACKEND=seatd \
    Hyprland --config "$Hypr_conf" > /tmp/hypr-boot.log 2>&1 &

# wait for the compositor's own socket — bounded here (a dead Hyprland must
# fail LOUD into the creation log, not hang the lane forever)
SOCK=""
for _ in $(seq 1 60); do
    for cand in "$XDG_RUNTIME_DIR/wayland-1" "$XDG_RUNTIME_DIR/hypr/wayland-1"; do
        [ -S "$cand" ] && SOCK="$cand" && break 2
    done
    sleep 1
done
if [ -z "$SOCK" ]; then
    log "Hyprland never published a wayland socket — creation log follows:"
    tail -n 40 /tmp/hypr-boot.log || true
    exit 1
fi
# wayvnc resolves its parent through the env, not the path we probed
export WAYLAND_DISPLAY="$(basename "$SOCK")"
log "compositor up on $WAYLAND_DISPLAY"
# ground truth for the wayvnc output name (HEADLESS-1 vs VKMS-1 depends on
# which backend owns the headless monitor — this line settles it per boot)
command -v hyprctl >/dev/null 2>&1 && hyprctl monitors 2>&1 | sed 's/^/[hypr-boot] /' || true

# human view: wayvnc (no password — GitHub's private-port auth is the gate,
# ADR 0040's passwordless decision carries over) fronted by websockify on the
# SAME 6080 with the SAME /vnc.html path; -r renders the cursor server-side
# so noVNC viewers and hypruse screenshots agree on where it is. The output
# name is read from the compositor itself — HEADLESS-1 vs VKMS-1 depends on
# which backend owns it, and that spelling was a TODO-MEASURE.
OUT=$(hyprctl monitors 2>/dev/null | awk '/^Monitor/{print $2; exit}')
[ -n "$OUT" ] || OUT=HEADLESS-1
log "wayvnc output: $OUT"
setsid nohup wayvnc -r "$OUT" 127.0.0.1 5900 \
    > /tmp/hypr-wayvnc.log 2>&1 &
setsid nohup websockify 6080 127.0.0.1:5900 --web=/usr/share/novnc \
    > /tmp/hypr-websockify.log 2>&1 &

# handoff file for shells that must join the seat (hyprland.conf exec mints
# DISPLAY/XAUTHORITY from its own Xwayland child)
for _ in $(seq 1 30); do [ -f /tmp/hypr-xenv ] && break; sleep 1; done
if [ -f /tmp/hypr-xenv ]; then
    # shellcheck disable=SC1091
    . /tmp/hypr-xenv
    log "seat env: DISPLAY=${DISPLAY:-none}"
fi

# the installer daemon, on the seat so the doors run visible (setsid or the
# lifecycle runner's process-group kill eats it when postStart returns)
setsid nohup bash -c "cd '$REPO' && exec env DISPLAY='${DISPLAY:-}' XAUTHORITY='${XAUTHORITY:-}' \
    WAYLAND_DISPLAY='$WAYLAND_DISPLAY' HYPRLAND_INSTANCE_SIGNATURE='$HYPRLAND_INSTANCE_SIGNATURE' \
    .venv/bin/python -m dokploy_wizard web --env-file .install.env --port 8765 --bind 0.0.0.0" \
    > /tmp/hypr-web.log 2>&1 &

# kiosk: the unbounded waiter (ADR 0040 — a capped budget once painted a
# frozen error wall), then the project's own chromium on the compositor
setsid nohup bash -c "while ! curl -sf -o /dev/null http://127.0.0.1:8765/; do sleep 5; done; cd '$REPO' && exec .venv/bin/python .devcontainer/hypr/desktop/kiosk.py" \
    > /tmp/hypr-kiosk.log 2>&1 &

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
        "HYPRLAND_INSTANCE_SIGNATURE": "hypr",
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
echo "installer: https://${CODESPACE_NAME}-8765.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-app.github.dev}/"
echo "desktop:   https://${CODESPACE_NAME}-6080.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-app.github.dev}/ (noVNC on Hyprland, no password)"
exit 0
