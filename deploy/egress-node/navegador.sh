#!/bin/sh
# Lanza Chromium con el perfil del canal y la política anti-fuga WebRTC.
# Usar SIEMPRE este lanzador para crear la cuenta / entrar en YouTube Studio.
# FAIL-CLOSED: sin proxy upstream explícito NO se abre el navegador.
set -eu

ACCOUNT="${GOOGLE_ACCOUNT:-${SLUG:-canal}}"
PROFILE="${TOKENS_DIR:-/data/tokens}/${ACCOUNT}_browser_profile"
CHROME="$(find /ms-playwright -maxdepth 3 -type f -name chrome | head -n 1)"

if [ -z "${EGRESS_PROXY_SERVER:-}" ]; then
    echo "EGRESS_PROXY_SERVER no definido: navegador BLOQUEADO (fail-closed)." >&2
    exit 1
fi
case "$EGRESS_PROXY_SERVER" in
    socks5://*|socks5h://*) ;;
    *) echo "EGRESS_PROXY_SERVER inválido: $EGRESS_PROXY_SERVER" >&2; exit 1 ;;
esac
if [ -z "${SLUG:-}" ]; then
    echo "SLUG no definido: no se puede aislar el perfil del canal." >&2
    exit 1
fi

if [ -z "$CHROME" ]; then
    echo "Chromium no encontrado en /ms-playwright" >&2
    exit 1
fi

mkdir -p "$PROFILE"

set -- \
    --no-sandbox \
    --disable-gpu \
    --disable-dev-shm-usage \
    --disable-blink-features=AutomationControlled \
    --disable-quic \
    --user-data-dir="$PROFILE" \
    --no-first-run \
    --no-default-browser-check \
    --force-webrtc-ip-handling-policy=disable_non_proxied_udp \
    --proxy-bypass-list='<-loopback>' \
    --proxy-server="$EGRESS_PROXY_SERVER" \
    "$@"

exec "$CHROME" "$@"
