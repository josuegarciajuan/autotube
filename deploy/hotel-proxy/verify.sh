#!/usr/bin/env bash
# Verifica de punta a punta el proxy SOCKS5 del hotel.
set -euo pipefail
EXPECTED_IP="2.136.194.192"
PROXY="127.0.0.1:1080"
fail=0
check() { # nombre, esperado, obtenido
  if [ "$2" = "$3" ]; then echo "OK   $1: $3"; else echo "FAIL $1: esperado=$2 obtenido=$3"; fail=1; fi
}

systemctl is-active --quiet autotube-proxy-hotel.service \
  && echo "OK   servicio autotube-proxy-hotel activo" \
  || { echo "FAIL servicio autotube-proxy-hotel inactivo"; exit 1; }

check "IP de salida (loopback)" "$EXPECTED_IP" \
  "$(curl -s -m 10 --socks5-hostname "$PROXY" https://api.ipify.org || true)"
check "IP de salida (tailnet)" "$EXPECTED_IP" \
  "$(curl -s -m 10 --socks5-hostname 100.76.30.118:1080 https://api.ipify.org || true)"
code=$(curl -s -m 10 --socks5-hostname "$PROXY" -o /dev/null -w '%{http_code}' https://www.youtube.com/ || true)
[ "$code" = "200" ] && echo "OK   youtube.com HTTP 200" || { echo "FAIL youtube.com HTTP $code"; fail=1; }
code=$(curl -s -m 10 --socks5-hostname "$PROXY" -o /dev/null -w '%{http_code}' https://www.googleapis.com/discovery/v1/apis/youtube/v3/rest || true)
[ "$code" = "200" ] && echo "OK   googleapis YouTube Data API HTTP 200" || { echo "FAIL googleapis HTTP $code"; fail=1; }

# El túnel del hotel no debe haberse visto afectado.
ss -tln | grep -q '127.0.0.1:2222 ' && echo "OK   túnel del hotel (2222) intacto" || { echo "FAIL túnel del hotel caído"; fail=1; }
exit $fail
