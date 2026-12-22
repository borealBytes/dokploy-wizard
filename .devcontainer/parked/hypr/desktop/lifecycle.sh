#!/usr/bin/env bash
# ADR 0042 — the lifecycle stages the hybrid lane CANNOT afford to fail
# silently (obituaries I-III in the ADR: box #1 reaped by its own exit 1;
# box #2 silent because the apt chain in postCreate stopped the lifecycle —
# the mcr base image carries no add-apt-repository; box #3 silent even on
# the evidence page, because updateContent died at `python3 -m pip` and
# THE BASE IMAGE HAS NO PYTHON3 AT ALL — measured: `python3: command not
# found` on mcr.microsoft.com/devcontainers/base:ubuntu-24.04, while the
# fluxbox trunk runs on devcontainers/python:3.12 (bookworm), which does.
# The mcr python family publishes NO ubuntu tags (measured against the mcr
# tag API: bookworm/bullseye/trixie only), and the PPA is Ubuntu-noble-only
# — so the image stays noble base and the python stack comes from PLAIN
# UBUNTU ARCHIVES here, before any exotic step, and the evidence server
# binds the instant python exists.)
#
# Every stage ends exit 0: the box survives every failure and serves its
# own transcript on :8766 (/tmp/dw-bootlog/build.log).
set -u
# the codespace filesystem splits uv's cache from the venv, so hardlinking
# fails noisily on every sync (measured box #4 transcript: "Failed to
# hardlink files; falling back to full copy") — copy mode is the honest
# shape there and keeps the transcript about REAL problems
export UV_LINK_MODE=copy
log() { printf '[hypr-life] %s\n' "$*"; }
mkdir -p /tmp/dw-bootlog
chmod 777 /tmp/dw-bootlog 2>/dev/null || true
exec >> /tmp/dw-bootlog/build.log 2>&1
ASROOT=""
[ "$(id -u)" != 0 ] && ASROOT="sudo -n"
# same venv escape hatch as boot.sh (DW_VENV): the local test container
# mounts the real worktree, whose .venv belongs to the HOST interpreter
VENV="${DW_VENV:-.venv}"
case "$VENV" in /*) VENV_ABS="$VENV";; *) VENV_ABS="$PWD/$VENV";; esac

bind_evidence() {
    command -v python3 >/dev/null 2>&1 || return 0
    curl -s -o /dev/null --max-time 1 http://127.0.0.1:8766/ 2>/dev/null && return 0
    # http.server prints access lines to STDERR, so both streams go to
    # the access file (build.log stays about real events)
    setsid nohup python3 -m http.server 8766 --bind 0.0.0.0 --directory /tmp/dw-bootlog \
        >> /tmp/dw-bootlog/access.log 2>&1 &
    log "evidence server bound (:8766 serves /tmp/dw-bootlog)"
}
bind_evidence  # if the image ever grows a python, the page is live NOW

case "${1:-}" in
    update-content)
        log "update-content (uid=$(id -u))"
        cd "$(dirname "$0")/../../../" || log "cannot reach the repo root"
        $ASROOT apt-get update -qq || log "apt update rc $?"
        # plain Ubuntu archives only — NO PPA before the evidence page lives
        $ASROOT apt-get install -y -qq --no-install-recommends \
            python3 python3-pip python3-venv ca-certificates curl \
            || log "apt python3 rc $? (everything below degrades loudly)"
        bind_evidence
        python3 -m pip install --user --break-system-packages 'uv>=0.5' \
            || curl -LsSf https://astral.sh/uv/install.sh | sh \
            || log "uv bootstrap failed"
        UV_PROJECT_ENVIRONMENT="$VENV_ABS" "$HOME/.local/bin/uv" sync \
            --extra dev --extra claim \
            || log "uv sync failed — the web daemon cannot run (see boot.sh pass)"
        # chromium's system libs as root (the sudo-HOME trap: browsers
        # install as the user LATER, self-repaired; only the libs come now)
        "$VENV_ABS/bin/python" -m playwright install-deps chromium \
            || log "install-deps skipped; doors self-repair on first use"
        ;;
    post-create)
        log "post-create (uid=$(id -u))"
        python3 -m pip install --user --break-system-packages 'uv>=0.5' \
            || log "pip uv rc $? (update-content already tried)"
        "$HOME/.local/bin/uv" tool install hypruse \
            || log "hypruse install skipped (non-fatal)"
        ;;
    *)
        log "unknown stage '${1:-}'; stages: update-content post-create"
        ;;
esac
log "stage '${1:-}' done"
exit 0
