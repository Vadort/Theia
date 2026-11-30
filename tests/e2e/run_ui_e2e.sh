#!/usr/bin/env bash
# Tests de bout en bout de l'interface : serveur de démonstration + Firefox sans affichage.
# Prérequis : .venv (dépendances de dev), ffmpeg, bmx (raw2bmx, mxf2raw : PATH ou BMX_BIN_DIR), node ≥ 22, firefox. Captures : $MAM_E2E_SHOTS ou dossier temporaire.
set -euo pipefail
cd "$(dirname "$0")/../.."
WORK=$(mktemp -d)
SHOTS=${MAM_E2E_SHOTS:-$WORK/shots}
API_PORT=${MAM_E2E_PORT:-8765}
BIDI_PORT=${MAM_E2E_BIDI_PORT:-9222}
mkdir -p "$SHOTS" "$WORK/profile"
cleanup() {
  kill "${FF_PID:-}" "${SERVER_PID:-}" 2>/dev/null || true; rm -rf "$WORK/profile"
  [ -n "${LDAP_NAME:-}" ] && .venv/bin/python tests/e2e/ldap_fixture.py stop "$LDAP_NAME" || true
}
trap cleanup EXIT

ffmpeg -v error -y -f lavfi -i testsrc=duration=3:size=640x360:rate=25 -f lavfi -i sine=duration=3 \
  -shortest -pix_fmt yuv420p "$WORK/sample.mp4"
# Mire légale 720p50 + son stéréo (« Send to » PAD : transcodage direct conforme). Outils bmx : BMX_BIN_DIR ou PATH.
ffmpeg -v error -y -f lavfi -i smptehdbars=size=1280x720:rate=50:duration=4 -f lavfi -i "sine=f=1000:duration=4:sample_rate=48000,volume=-8dB" \
  -filter_complex "[1:a]pan=stereo|c0=c0|c1=c0[a]" -map 0:v -map "[a]" -pix_fmt yuv420p -c:v libx264 -c:a aac "$WORK/bars.mp4"
# Annuaire OpenLDAP réel (LDAPS/StartTLS) pour le parcours « Annuaire AD/LDAP », si Docker et l'image sont là.
LDAP_NAME=$(.venv/bin/python tests/e2e/ldap_fixture.py start "$WORK" | grep '^mam-ldap-' || true)
MAM_E2E_DIR="$WORK" .venv/bin/python tests/e2e/ui_demo_server.py "$API_PORT" >"$WORK/server.log" 2>&1 &
SERVER_PID=$!
firefox --headless --no-remote --profile "$WORK/profile" --remote-debugging-port "$BIDI_PORT" about:blank >"$WORK/firefox.log" 2>&1 &
FF_PID=$!
for _ in $(seq 60); do
  curl -fsS "http://127.0.0.1:$API_PORT/health" >/dev/null 2>&1 && grep -q "BiDi listening" "$WORK/firefox.log" && break
  sleep 0.5
done
MAM_E2E_LDAP_JSON="$WORK/ldap.json" node tests/e2e/ui.e2e.mjs "$BIDI_PORT" "http://127.0.0.1:$API_PORT/ui" "$SHOTS" "$SERVER_PID"
echo "Captures : $SHOTS"
