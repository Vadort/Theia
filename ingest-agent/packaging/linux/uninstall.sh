#!/bin/bash
# Retire Theia Ingest. Les copies, les réglages et l'historique sont gardés.
set -euo pipefail
: "${HOME:?}"
app="$HOME/.local/opt/theia-ingest"
link="$HOME/.local/bin/theia-ingest"
if command -v systemctl >/dev/null; then systemctl --user disable --now theia-ingest.service 2>/dev/null || true; fi
rm -f "$HOME/.config/systemd/user/theia-ingest.service" "$HOME/.local/share/applications/theia-ingest.desktop"
if [ "$(readlink "$link" 2>/dev/null)" = "$app/theia-ingest" ]; then rm -f "$link"; fi
rm -rf "$app"
if command -v systemctl >/dev/null; then systemctl --user daemon-reload 2>/dev/null || true; fi
echo "Retiré. Gardés : ~/.config/theia-ingest (réglages, token) et ~/.local/share/theia-ingest (historique)."
