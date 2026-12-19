#!/usr/bin/env bash
# Génère les PDF de la documentation Theia (pandoc + typst)
# Usage : build.sh [dossier_du_repo]
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="${1:-$HOME/Téléchargements/Theia-main}"
cd "$REPO"
OUT="$REPO/pdf"; TMP="$(mktemp -d)"; mkdir -p "$OUT"
trap 'rm -rf "$TMP"' EXIT

FILES=(README.md docs/installation.md docs/configuration.md docs/services.md docs/api.md
       docs/interface.md docs/access-control.md docs/media-processing.md docs/ingest.md
       docs/observability.md docs/deployment.md docs/development.md)
VERSION="$(grep -m1 -oP '^version\s*=\s*"\K[^"]+' pyproject.toml 2>/dev/null || echo '')"
DATE="$(LC_ALL=fr_FR.UTF-8 date '+%-d %B %Y')"
COMMON=(-f markdown -t typst --template "$HERE/theia.typst" --lua-filter "$HERE/links.lua"
        -M version="$VERSION" -M date="$DATE" -M source=https://github.com/Vadort/Theia)

files_meta() { for f in "$@"; do printf -- '-M\nfiles=%s\n' "$f"; done; }

# 1. PDF complet
mapfile -t FM < <(files_meta "${FILES[@]}")
echo "" | pandoc "${COMMON[@]}" "${FM[@]}" -M pdfmode=combined \
  --toc --toc-depth=2 \
  -M title=Theia -M subtitle="Documentation technique" \
  -M description="Media Asset Management open source pour la télévision et la production audiovisuelle." \
  -o "$TMP/full.typ"
typst compile "$TMP/full.typ" "$OUT/Theia-documentation.pdf"
echo "✓ $OUT/Theia-documentation.pdf"

# 2. Un PDF par guide
for f in "${FILES[@]}"; do
  s="$(basename "$f" .md)"
  title="$(grep -m1 '^# ' "$f" | sed 's/^# //')"
  [[ $f == README.md ]] && title="Theia"
  echo "" | pandoc "${COMMON[@]}" -M files="$f" -M pdfmode=single \
    --toc --toc-depth=2 -M title="$title" -M subtitle="Documentation Theia" \
    -o "$TMP/$s.typ"
  typst compile "$TMP/$s.typ" "$OUT/$s.pdf"
  echo "✓ $OUT/$s.pdf"
done
