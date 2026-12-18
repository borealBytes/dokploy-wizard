#!/usr/bin/env bash
# ADR 0040 clean-room pass — devcontainer.json's postAttachCommand, so it
# runs on EVERY attach: poke around, open five terminals, and the next time
# you open this codespace the installer link is the headline again. Hidden,
# never locked: one activity-bar click brings any view back. code --command
# needs VS Code >= 1.85; Codespaces always ships newer, and every call is
# failure-tolerant so an older CLI just skips.
#
# Web-editor reality, measured on the operator's browser codespaces
# (2026-12-18): every auto-forward kind is a window.open there — LibreWolf
# ate the first, and allowing popups delivered a STORM of ?ew=true editor
# windows across re-attaches. So portsAttributes is "silent" and this script
# is the door. The terminal panel therefore STAYS OPEN (sidebar and chat
# fold away): the linkified localhost URL below is the one click that opens
# exactly one wizard tab — a click is a user gesture, so no popup blocker
# ever touches it, and nothing re-fires on reload.
set -u

# let the ports panel settle before rearranging furniture
sleep 2

for cmd in \
    workbench.action.closeSidebar \
    workbench.action.closeAuxiliaryBar
do
    code --command "$cmd" 2>/dev/null || true
done

echo ""
echo "┌─ dokploy-wizard ──────────────────────────────────────────────────┐"
echo "│ the installer lives below this terminal — click it once:          │"
echo "│   http://localhost:8765/                                          │"
echo "│ (GitHub signs the door with your codespace login; the wizard      │"
echo "│  writes your .install.env only when you press Save)               │"
echo "└────────────────────────────────────────────────────────────────────┘"
exit 0
