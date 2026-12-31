#!/bin/bash
# Construit dist/theia-ingest-VERSION-macos-ARCH.pkg, sur un Mac. Prérequis : pip install -r packaging/requirements.txt
# Signature facultative : CODESIGN_APP="Developer ID Application: …" CODESIGN_PKG="Developer ID Installer: …"
set -euo pipefail
cd "$(dirname "$0")/../.."
python=${PYTHON:-python3}
version=$("$python" -c 'import theia_ingest; print(theia_ingest.__version__)')
pkg="dist/theia-ingest-$version-macos-$(uname -m).pkg"
"$python" -m PyInstaller --noconfirm --clean --distpath build/pyinstaller --workpath build/work packaging/theia-ingest.spec
app="build/pyinstaller/Theia Ingest.app"
if [ -n "${CODESIGN_APP:-}" ]; then
  codesign --force --deep --options runtime --timestamp --entitlements packaging/macos/entitlements.plist --sign "$CODESIGN_APP" "$app"
fi
"$app/Contents/MacOS/theia-ingest" --version
root=build/pkgroot
rm -rf "$root"
mkdir -p "$root/Applications" "$root/Library/LaunchAgents" dist
ditto "$app" "$root/Applications/Theia Ingest.app"
install -m 644 packaging/macos/io.github.vadort.theia-ingest.plist "$root/Library/LaunchAgents/"
# Sans ce réglage, macOS met à jour une copie de l'app trouvée ailleurs au lieu d'installer dans Applications.
pkgbuild --analyze --root "$root" build/components.plist
plutil -replace 0.BundleIsRelocatable -bool NO build/components.plist
sign=()
if [ -n "${CODESIGN_PKG:-}" ]; then sign=(--sign "$CODESIGN_PKG"); fi
pkgbuild --root "$root" --component-plist build/components.plist --scripts packaging/macos/scripts \
  --identifier io.github.vadort.theia-ingest --version "$version" --ownership recommended ${sign[@]+"${sign[@]}"} "$pkg"
echo "$pkg"
