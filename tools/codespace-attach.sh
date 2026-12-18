#!/usr/bin/env bash
# ADR 0040 attach banner — devcontainer.json's postAttachCommand, so it runs
# on EVERY attach and its output streams into the terminal the editor shows.
#
# Why no `code --command` calls live here (measured 12-18, correction 3):
# every workbench command needs a CLIENT WINDOW to execute in, and when the
# web client is still loading or sits under the trust dialog, the window
# router ANSWERS BY SPAWNING ONE — each call became an extra ?ew=true tab
# that never ran the command at all (the sidebar stayed open anyway). The
# clean room is therefore declarative (settings below) and this script is
# pure text: banners cannot open windows.
#
# The ports lane (same measurement): ONE port on openBrowser = exactly one
# auto-opened wizard tab per attach; the forwarded URL printed here is the
# manual second door, one click in either the web or the desktop editor.
set -u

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
