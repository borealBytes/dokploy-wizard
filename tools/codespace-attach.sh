#!/usr/bin/env bash
# ADR 0040 clean-room pass — devcontainer.json's postAttachCommand, so it
# runs on EVERY attach: poke around, open five terminals, and the next time
# you open this codespace the installer link is the headline again. Hidden,
# never locked: one activity-bar click brings any view back. code --command
# needs VS Code >= 1.85; Codespaces always ships newer, and every call is
# failure-tolerant so an older CLI just skips.
#
# Web-editor reality, measured on the operator's browser codespaces
# (2026-12-18): a browser has no localhost, so a CLICKED localhost:8765 link
# is answered with a ?ew=true EDITOR window, not the app — and multi-port
# auto-forward opens made that a storm. The lane that works: ONE port (8765)
# on openBrowser (the attach auto-opens exactly one wizard tab, cookie-auth
# as the operator) plus this banner printing the FORWARDED app URL, which
# loads the wizard as a plain tab in both the web and the desktop editor.
# The terminal panel stays open so the banner is the first thing you read.
set -u

# let the ports panel settle before rearranging furniture
sleep 2

for cmd in \
    workbench.action.closeSidebar \
    workbench.action.closeAuxiliaryBar
do
    code --command "$cmd" 2>/dev/null || true
done

# the forwarded URL works wherever you are; desktop users can still click
# the localhost link the Ports panel offers
installer_url="https://${CODESPACE_NAME:-codespace}-8765.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-app.github.dev}/"

echo ""
echo "┌─ dokploy-wizard ──────────────────────────────────────────────────┐"
echo "│ the installer tab opened itself on attach — if it is ever gone,   │"
echo "│ open this instead (one click, one tab, either editor):            │"
echo "│   ${installer_url}"
echo "│ (GitHub signs the door with your codespace login; the wizard      │"
echo "│  writes your .install.env only when you press Save)               │"
echo "└────────────────────────────────────────────────────────────────────┘"
exit 0
