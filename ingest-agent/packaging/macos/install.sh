#!/bin/sh
# Installe ou met à jour Theia Ingest (bêta macOS) pour l'utilisateur courant, sans droits d'administrateur. Dans Terminal : sh install.sh
set -eu
[ "$(id -u)" -ne 0 ] || { echo "Lancez ce script avec votre compte habituel, sans sudo." >&2; exit 1; }
: "${HOME:?}"
here=$(cd "$(dirname "$0")" && pwd)
label=io.github.vadort.theia-ingest
app="$HOME/Applications/Theia Ingest.app"
agents="$HOME/Library/LaunchAgents"
mkdir -p "$HOME/Applications" "$agents"
rm -rf "$app.new"
cp -R "$here/Theia Ingest.app" "$app.new"
cp "$here/uninstall.sh" "$app.new/Contents/Resources/"
# L'app n'est pas signée par un compte Apple. Vous venez de choisir de l'installer : sans cette ligne, macOS bloquerait chacun de ses fichiers.
xattr -dr com.apple.quarantine "$app.new" 2>/dev/null || true
"$app.new/Contents/MacOS/theia-ingest" --version >/dev/null || { rm -rf "$app.new"; echo "Ce programme ne fonctionne pas sur ce Mac : est-ce le bon paquet (Apple Silicon : arm64, Intel : x86_64) ?" >&2; exit 1; }
# La copie en cours s'arrête ici et reprendra au même fichier.
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
rm -rf "$app"
mv "$app.new" "$app"
sed "s|/Applications/Theia Ingest.app|$app|" "$here/$label.plist" > "$agents/$label.plist"
# launchd finit d'arrêter l'ancien agent un instant après bootout.
n=0
until launchctl bootstrap "gui/$(id -u)" "$agents/$label.plist" 2>/dev/null; do
  n=$((n + 1))
  [ $n -lt 10 ] || { echo "Installé, mais l'agent n'a pas démarré : fermez puis rouvrez votre session." >&2; exit 1; }
  sleep 1
done
echo "Installé dans votre dossier Applications. L'agent démarre avec votre session."
echo "Ouvrez « Theia Ingest », ou http://127.0.0.1:8765"
