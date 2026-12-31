#!/bin/sh
# Retire Theia Ingest (bêta macOS). Les copies, les réglages et l'historique sont gardés.
set -eu
: "${HOME:?}"
label=io.github.vadort.theia-ingest
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/$label.plist"
rm -rf "$HOME/Applications/Theia Ingest.app"
echo "Retiré. Gardés : ~/.config/theia-ingest (réglages, token) et ~/.local/share/theia-ingest (historique)."
