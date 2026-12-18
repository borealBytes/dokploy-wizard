#!/usr/bin/env bash
# ADR 0040 clean-room pass — devcontainer.json's postAttachCommand, so it
# runs on EVERY attach: poke around, open five terminals, and the next time
# you open this codespace the installer preview tab is the only thing on
# screen again. Hidden, never locked: one activity-bar click brings any view
# back (that is the "minimized, click to restore" contract the operator
# asked for). code --command needs VS Code >= 1.85; Codespaces always ships
# newer, and every call is failure-tolerant so an older CLI just skips.
set -u

# let auto-forward and the openPreview tab land before rearranging furniture
sleep 2

for cmd in \
    workbench.action.closeSidebar \
    workbench.action.closePanel \
    workbench.action.closeAuxiliaryBar
do
    code --command "$cmd" 2>/dev/null || true
done

# fallback lane: if the openPreview auto-forward has not happened yet (the
# server was still booting when the Ports panel looked), open the preview
# ourselves — same Simple Browser tab, explicit URL. GitHub routes codespace
# ports on the plain github.dev parent (measured 2026-12-17).
name="${CODESPACE_NAME:-}"
if [ -n "$name" ]; then
    url="https://${name}-8765.github.dev/"
    code --command simpleBrowser.show "[\"${url}\"]" 2>/dev/null \
        || code --command openPreview "[\"${url}\"]" 2>/dev/null || true
fi
exit 0
