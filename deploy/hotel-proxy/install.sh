#!/usr/bin/env bash
# Instala en ESTE VPS (liveyourdre2) el proxy SOCKS5 residencial que sale por
# el nodo del hotel (cerraduras) reutilizando el túnel inverso existente.
#
# Requisitos previos (se hacen una sola vez, ver README.md):
#   1. /root/.ssh/id_ed25519_autotube_proxy existe.
#   2. Su .pub está en ~lock/.ssh/authorized_keys del hotel con prefijo
#      restrict,port-forwarding,command="/bin/false".
#   3. [127.0.0.1]:2222 está en /root/.ssh/known_hosts.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_DST=/etc/systemd/system/autotube-proxy-hotel.service

die() { echo "ERROR: $*" >&2; exit 1; }
[ -f /root/.ssh/id_ed25519_autotube_proxy ] || die "falta la clave /root/.ssh/id_ed25519_autotube_proxy"
ssh-keygen -F '[127.0.0.1]:2222' >/dev/null 2>&1 || die "falta [127.0.0.1]:2222 en known_hosts"
ss -tln | grep -q '127.0.0.1:2222 ' || die "el túnel del hotel no está activo (127.0.0.1:2222)"
if ss -tln | grep -q ':1080 '; then
  echo "AVISO: ya hay algo escuchando en el puerto 1080; revísalo antes de continuar." >&2
fi

install -m 0644 "$HERE/autotube-proxy-hotel.service" "$UNIT_DST"
systemctl daemon-reload
systemctl enable --now autotube-proxy-hotel.service
sleep 1
systemctl --no-pager --lines=0 status autotube-proxy-hotel.service
echo
echo "Proxy SOCKS5 listo: 127.0.0.1:1080 y 100.76.30.118:1080"
bash "$HERE/verify.sh"
