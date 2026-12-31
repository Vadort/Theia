#!/bin/bash
# Construit les paquets macOS bêta (Apple Silicon et Intel) sans Mac : dist/theia-ingest-VERSION-macos-ARCH-beta.tar.gz
# L'agent n'a aucune dépendance : une app minimale autour d'un Python autonome (python-build-standalone), vérifié par empreinte et non modifié.
# Le paquet complet (.pkg) se fait sur un Mac : build.sh.
set -euo pipefail
cd "$(dirname "$0")/../.."
python=${PYTHON:-python3}
version=$("$python" -c 'import theia_ingest; print(theia_ingest.__version__)')
release=20261215 cpython=3.13.18
mkdir -p build/python dist
package() {        # architecture, nom de l'archive Python, empreinte
  local name="theia-ingest-$version-macos-$1-beta" archive="build/python/$2-$release.tar.gz"
  local stage="build/$name" app="build/$name/Theia Ingest.app/Contents"
  [ -f "$archive" ] || curl -fsSL -o "$archive" "https://github.com/astral-sh/python-build-standalone/releases/download/$release/cpython-$cpython%2B$release-$2-install_only.tar.gz"
  echo "$3  $archive" | shasum -a 256 -c -s
  rm -rf "$stage"
  mkdir -p "$app/MacOS" "$app/Resources/agent"
  tar -xzf "$archive" -C "$app/Resources"                    # dossier python/
  local lib="$app/Resources/python/lib"
  # Parties de Python dont l'agent ne se sert pas (interface Tk, tests, pip, en-têtes).
  rm -rf "$lib"/python3.13/{test,idlelib,tkinter,turtledemo,ensurepip,site-packages,lib2to3,pydoc_data,config-3.13-*} "$app/Resources/python"/{include,share} \
    "$lib"/{tcl,tk,itcl,thread,pkgconfig}* "$lib"/libtcl* "$lib"/libtk* "$lib"/python3.13/lib-dynload/{_tkinter,_test}*
  find "$app/Resources/python/bin" -mindepth 1 ! -name 'python3*' -delete
  rm -f "$app/Resources/python/bin/"*config*
  find "$lib" -name __pycache__ -prune -exec rm -rf {} +
  cp -R theia_ingest "$app/Resources/agent/"
  find "$app/Resources/agent" -name __pycache__ -prune -exec rm -rf {} +
  install -m 644 packaging/macos/launcher.py "$app/Resources/agent/"
  install -m 755 packaging/macos/theia-ingest.sh "$app/MacOS/theia-ingest"
  sed "s/@VERSION@/$version/" packaging/macos/Info.plist > "$app/Info.plist"
  install -m 755 packaging/macos/install.sh packaging/macos/uninstall.sh "$stage/"
  install -m 644 packaging/macos/io.github.vadort.theia-ingest.plist LICENSE "$stage/"
  "$python" - "$stage" "dist/$name.tar.gz" <<'PY'             # même archive sous Linux et macOS
import sys, tarfile
def root(info):
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info
with tarfile.open(sys.argv[2], "w:gz") as t:
    t.add(sys.argv[1], arcname=sys.argv[1].split("/")[-1], filter=root)
PY
  echo "dist/$name.tar.gz"
}
if [ $# -gt 0 ]; then package "$@"; exit; fi                 # essai avec un autre Python
package arm64 aarch64-apple-darwin 181427362c2020b901e316118aecf7f1c8960a5cba34981c597e2dde35b01793
package x86_64 x86_64-apple-darwin 7acd7e68e2acfc14a3ef90b9b542083a098cd2a34372827cc3169482b7516391
