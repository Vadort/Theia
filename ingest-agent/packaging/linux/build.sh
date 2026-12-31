#!/bin/bash
# Construit dist/theia-ingest-VERSION-linux-ARCH.tar.gz. Prérequis : pip install -r packaging/requirements.txt
# À lancer sur la plus ancienne distribution visée : le programme demande une glibc au moins aussi récente.
set -euo pipefail
cd "$(dirname "$0")/../.."
python=${PYTHON:-python3}
version=$("$python" -c 'import theia_ingest; print(theia_ingest.__version__)')
name="theia-ingest-$version-linux-$(uname -m)"
"$python" -m PyInstaller --noconfirm --clean --distpath build/pyinstaller --workpath build/work packaging/theia-ingest.spec
stage="build/$name"
rm -rf "$stage"
mkdir -p "$stage" dist
cp -a build/pyinstaller/theia-ingest "$stage/app"
install -m 755 packaging/linux/install.sh packaging/linux/uninstall.sh "$stage/"
install -m 644 packaging/linux/theia-ingest.service packaging/linux/theia-ingest.desktop LICENSE "$stage/"
"$stage/app/theia-ingest" --version
tar --owner=0 --group=0 -C build -czf "dist/$name.tar.gz" "$name"
echo "dist/$name.tar.gz"
