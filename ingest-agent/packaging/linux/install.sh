#!/bin/bash
# Installe ou met à jour Theia Ingest pour l'utilisateur courant, sans droits d'administrateur.
set -euo pipefail
[ "$(id -u)" -ne 0 ] || { echo "Lancez ce script avec votre compte habituel, sans sudo." >&2; exit 1; }
: "${HOME:?}"
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
app="$HOME/.local/opt/theia-ingest"
link="$HOME/.local/bin/theia-ingest"
units="$HOME/.config/systemd/user"
menu="$HOME/.local/share/applications"

"$here/app/theia-ingest" --version >/dev/null || { echo "Ce programme ne fonctionne pas sur ce système (glibc trop ancienne ?)." >&2; exit 1; }
if [ -e "$link" ] && [ "$(readlink "$link")" != "$app/theia-ingest" ]; then
  echo "$link existe déjà et ne vient pas de cet installeur : rien n'est modifié." >&2
  exit 1
fi
service=0
if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then service=1; fi

mkdir -p "$(dirname "$app")" "$(dirname "$link")" "$units" "$menu"
rm -rf "$app.new"
cp -a "$here/app" "$app.new"
cp "$here/uninstall.sh" "$app.new/"
# La copie en cours s'arrête ici et reprendra au même fichier.
if [ $service = 1 ]; then systemctl --user stop theia-ingest.service 2>/dev/null || true; fi
rm -rf "$app"
mv "$app.new" "$app"
ln -sfn "$app/theia-ingest" "$link"
cp "$here/theia-ingest.service" "$units/"
sed "s|@APP@|$app|" "$here/theia-ingest.desktop" > "$menu/theia-ingest.desktop"

if [ $service = 1 ]; then
  systemctl --user daemon-reload
  systemctl --user enable theia-ingest.service
  systemctl --user restart theia-ingest.service
  echo "Installé. L'agent démarre avec votre session."
else
  echo "Installé. Pas de systemd utilisateur ici : l'agent se lance en ouvrant « Theia Ingest »."
fi
echo "Ouvrez « Theia Ingest » dans le menu, ou http://127.0.0.1:8765"
