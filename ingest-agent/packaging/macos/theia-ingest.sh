#!/bin/sh
# Programme de l'app (paquet bêta) : lance l'agent avec le Python livré à côté.
resources="$(cd "$(dirname "$0")/../Resources" && pwd)" || exit 1
# Autorités de certification du système, pour https.
if [ -z "${SSL_CERT_FILE:-}" ] && [ -f /etc/ssl/cert.pem ]; then export SSL_CERT_FILE=/etc/ssl/cert.pem; fi
exec "$resources/python/bin/python3.13" -I -B -X utf8 "$resources/agent/launcher.py" "$@"
