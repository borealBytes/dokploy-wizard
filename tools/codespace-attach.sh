#!/usr/bin/env bash
# ADR 0040 clean-room pass — devcontainer.json's postAttachCommand, so it
# runs on EVERY attach: poke around, open five terminals, and the next time
# you open this codespace the installer link is the headline again. Hidden,
# never locked: one activity-bar click brings any view back. code --command
# needs VS Code >= 1.85; Codespaces always ships newer, and every call is
# failure-tolerant so an older CLI just skips.
#
# Web-editor reality, measured on the operator's browser codespace
# (2026-12-18): simpleBrowser.show is a POPUP there — LibreWolf ate it, and
# allowing it produced another ?ew=true EDITOR window, not the app. So the
# tab-opening lane is gone from this script entirely. The two doors that
# work: portsAttributes onAutoForward "openBrowser" (real tab, needs the
# site's popups allowed once), and the linkified localhost URL below —
# Codespaces turns terminal localhost:PORT text into a forwarding link, and
# a click is a user gesture, so no popup blocker ever touches it.
set -u

# let the ports panel settle before rearranging furniture
sleep 2

for cmd in \
    workbench.action.closeSidebar \
    workbench.action.closePanel \
    workbench.action.closeAuxiliaryBar
do
    code --command "$cmd" 2>/dev/null || true
done

echo ""
echo "dokploy-wizard installer: http://localhost:8765/  <- click; it forwards and opens the installer"
exit 0
