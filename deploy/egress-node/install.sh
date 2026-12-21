#!/bin/sh
# Instala un gateway egress por canal en un nodo (contenedor + systemd + VNC).
#
# Uso (root, en el nodo):
#   ./install.sh --slug canal6 --agent-port 9106 --vnc-port 5956 \
#                --expected-ip 151.80.142.93 --google-account cuenta@gmail.com \
#                [--proxy-url socks5h://100.76.30.118:1080]
#
# Requisitos: docker, systemd, openssl. La imagen debe existir en el nodo
# (ver deploy/egress-node/README.md → build/transfer).
set -eu

SLUG=""
AGENT_PORT="9101"
VNC_PORT="5950"
BIND_IP="auto"
EXPECTED_IP=""
GOOGLE_ACCOUNT=""
EGRESS_LABEL=""
EGRESS_GROUP=""
PROXY_URL=""
IMAGE="${IMAGE:-autotube-egress:1}"
BASE_DIR="${BASE_DIR:-/opt/autotube-egress}"
# Límites de cgroup OPCIONALES: hay nodos (Debian 8 / kernel 4.9) cuyo cgroup
# no expone memory/cpu/pids, así que docker los descarta y el contenedor no
# arranca con --cpus. La protección real en esos nodos es del agente:
# turno único de Chromium (flock) + guardia de RAM disponible.
MEM_MB="${MEM_MB:-}"
CPUS="${CPUS:-}"
PIDS_LIMIT="${PIDS_LIMIT:-}"
MIN_AVAILABLE_MB="${MIN_AVAILABLE_MB:-600}"
RESOURCE_ARGS=""
[ -n "$MEM_MB" ] && RESOURCE_ARGS="$RESOURCE_ARGS --memory=${MEM_MB}m --memory-swap=${MEM_MB}m"
[ -n "$CPUS" ] && RESOURCE_ARGS="$RESOURCE_ARGS --cpus=$CPUS"
[ -n "$PIDS_LIMIT" ] && RESOURCE_ARGS="$RESOURCE_ARGS --pids-limit=$PIDS_LIMIT"

while [ $# -gt 0 ]; do
  case "$1" in
    --slug) SLUG=${2:-}; shift 2 ;;
    --agent-port) AGENT_PORT=${2:-}; shift 2 ;;
    --vnc-port) VNC_PORT=${2:-}; shift 2 ;;
    --bind-ip) BIND_IP=${2:-}; shift 2 ;;
    --expected-ip) EXPECTED_IP=${2:-}; shift 2 ;;
    --google-account) GOOGLE_ACCOUNT=${2:-}; shift 2 ;;
    --egress-label) EGRESS_LABEL=${2:-}; shift 2 ;;
    --egress-group) EGRESS_GROUP=${2:-}; shift 2 ;;
    --proxy-url) PROXY_URL=${2:-}; shift 2 ;;
    --mem-mb) MEM_MB=${2:-}; shift 2 ;;
    --cpus) CPUS=${2:-}; shift 2 ;;
    --image) IMAGE=${2:-}; shift 2 ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "Argumento desconocido: $1" >&2; exit 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "Ejecutar como root" >&2; exit 1; }
case "$SLUG" in
  ""|*[!a-z0-9_-]*) echo "--slug obligatorio (minúsculas, números, _ -)" >&2; exit 2 ;;
  canal2|canal3|canal4|canal5|test)
    echo "--slug '$SLUG' es legacy local y no puede tener gateway aislado" >&2; exit 2 ;;
esac
[ -n "$GOOGLE_ACCOUNT" ] || { echo "--google-account obligatorio" >&2; exit 2; }
[ -n "$EGRESS_GROUP" ] || { echo "--egress-group obligatorio" >&2; exit 2; }
case "$EGRESS_GROUP" in
  ""|legacy) echo "--egress-group no puede ser vacío ni 'legacy'" >&2; exit 2 ;;
esac
case "$PROXY_URL" in
  socks5://*|socks5h://*) ;;
  *) echo "--proxy-url obligatorio y debe ser socks5:// o socks5h:// (recibido: ${PROXY_URL:-<vacío>})" >&2; exit 2 ;;
esac
PROXY_HOST_PORT=${PROXY_URL#*://}
PROXY_HOST=${PROXY_HOST_PORT%%:*}
PROXY_PORT=${PROXY_HOST_PORT##*:}
case "$PROXY_HOST" in ""|*/*) echo "--proxy-url inválido: falta host" >&2; exit 2 ;; esac
case "$PROXY_PORT" in ""|*[!0-9]*) echo "--proxy-url inválido: puerto no numérico" >&2; exit 2 ;; esac
[ "$PROXY_PORT" -ge 1 ] && [ "$PROXY_PORT" -le 65535 ] || {
  echo "--proxy-url inválido: puerto fuera de rango" >&2; exit 2; }

command -v docker >/dev/null 2>&1 || { echo "docker no instalado" >&2; exit 1; }
command -v systemctl >/dev/null 2>&1 || { echo "systemd no disponible" >&2; exit 1; }
command -v openssl >/dev/null 2>&1 || { echo "openssl no instalado" >&2; exit 1; }

docker image inspect "$IMAGE" >/dev/null 2>&1 || {
  echo "La imagen '$IMAGE' no existe en este nodo. Construir/transferir primero." >&2
  exit 1
}

if [ "$BIND_IP" = "auto" ]; then
  BIND_IP=$(command -v tailscale >/dev/null 2>&1 && tailscale ip -4 2>/dev/null | head -n1 || true)
  [ -n "$BIND_IP" ] || BIND_IP="127.0.0.1"
fi
if [ -z "$EXPECTED_IP" ]; then
  EXPECTED_IP=$(curl -4 -fsS --max-time 10 https://api.ipify.org 2>/dev/null || true)
fi
[ -n "$EXPECTED_IP" ] || {
  echo "No se pudo detectar la IP de egress. Pasa --expected-ip." >&2
  exit 1
}
# La IP esperada debe ser la del proxy, nunca la IP directa del nodo.
NODE_IP=$(curl -4 -fsS --max-time 10 https://api.ipify.org 2>/dev/null || true)
if [ -n "$NODE_IP" ] && [ "$EXPECTED_IP" = "$NODE_IP" ]; then
  echo "La IP esperada ($EXPECTED_IP) es la IP directa del nodo: aislamiento falso" >&2
  exit 1
fi
PROXY_TEST_IP=$(curl -4 -fsS --max-time 15 --proxy "$PROXY_URL" https://api.ipify.org 2>/dev/null || true)
[ -n "$PROXY_TEST_IP" ] || {
  echo "El proxy upstream $PROXY_URL no responde" >&2; exit 1;
}
[ "$PROXY_TEST_IP" = "$EXPECTED_IP" ] || {
  echo "El proxy sale por $PROXY_TEST_IP, no por la IP esperada $EXPECTED_IP" >&2; exit 1;
}
[ -n "$EGRESS_LABEL" ] || EGRESS_LABEL="$(hostname)-$EXPECTED_IP"

FREE_GB=$(df -Pk / | awk 'NR==2 {printf "%.0f", $4/1024/1024}')
if [ "$FREE_GB" -lt 8 ]; then
  echo "⚠️  Solo ${FREE_GB} GB libres en /. Se recomiendan >= 8 GB (staging + perfiles)." >&2
fi

# Turno compartido de Chromium: un nodo de 2 cores no sostiene dos navegadores
# a la vez. El flock vive en un volumen común a todos los gateways del nodo.
SHARED_DIR="$BASE_DIR/_shared"
mkdir -p "$SHARED_DIR"
chmod 775 "$SHARED_DIR"
chown 1000:1000 "$SHARED_DIR"

DIR="$BASE_DIR/$SLUG"
mkdir -p "$DIR/tokens" "$DIR/staging" "$DIR/home"
chmod 700 "$DIR"
chown -R 1000:1000 "$DIR"

# Token del agente (se copia al registro del servidor principal).
AGENT_TOKEN=$(openssl rand -hex 32)
# Password VNC (se usa por túnel SSH; nunca se expone el puerto a Internet).
VNC_PASS=$(openssl rand -base64 16 | tr -d '/+=' | cut -c1-12)

docker run --rm --entrypoint sh -v "$DIR:/data" "$IMAGE" \
  -c "x11vnc -storepasswd '$VNC_PASS' /data/vnc.pass" >/dev/null 2>&1 || {
    echo "No se pudo generar /data/vnc.pass" >&2; exit 1;
  }

cat > "$DIR/agent_config.json" <<EOF
{
  "slug": "$SLUG",
  "google_account": "$GOOGLE_ACCOUNT",
  "egress_label": "$EGRESS_LABEL",
  "egress_group": "$EGRESS_GROUP",
  "auth_token": "$AGENT_TOKEN",
  "expected_ip": "$EXPECTED_IP",
  "egress_verify": true,
  "project_root": "/app",
  "client_secret_path": "/data/client_secret_$SLUG.json",
  "token_pickle_path": "/data/tokens/$SLUG.pickle",
  "browser_profile_dir": "/data/tokens/${GOOGLE_ACCOUNT:-$SLUG}_browser_profile",
  "browser_session_path": "/data/tokens/${GOOGLE_ACCOUNT:-$SLUG}_browser_session.json",
  "host": "0.0.0.0",
  "port": 9101,
  "max_body_mb": 4096,
  "staging_dir": "/data/staging",
  "staging_max_gb": 5,
  "staging_ttl_hours": 6,
  "min_free_gb": 2,
  "chromium_lock_path": "/shared/chromium.lock",
  "chromium_lock_timeout_s": 900,
  "min_available_mb": $MIN_AVAILABLE_MB,
  "playwright_proxy": {},
  "upstream_proxy": "$PROXY_URL"
}
EOF
chmod 600 "$DIR/agent_config.json" "$DIR/vnc.pass"
chown 1000:1000 "$DIR/agent_config.json" "$DIR/vnc.pass"

PROXY_ENV=""
if [ -n "$PROXY_URL" ]; then
    # Proxy upstream: el agente exporta HTTP(S)_PROXY/PROXY_* al arrancar; aquí
    # además se pasan al contenedor para que el navegador manual (navegador.sh)
    # y cualquier comando de la terminal VNC usen el mismo proxy.
    PROXY_SERVER=$(printf '%s' "$PROXY_URL" | sed 's#^socks5h://#socks5://#')
    PROXY_ENV="-e EGRESS_PROXY_SERVER=$PROXY_SERVER -e HTTP_PROXY=$PROXY_URL -e HTTPS_PROXY=$PROXY_URL -e ALL_PROXY=$PROXY_URL -e http_proxy=$PROXY_URL -e https_proxy=$PROXY_URL -e all_proxy=$PROXY_URL -e NO_PROXY=localhost,127.0.0.1,::1 -e no_proxy=localhost,127.0.0.1,::1"
fi

UNIT="/etc/systemd/system/egress-$SLUG.service"
cat > "$UNIT" <<EOF
[Unit]
Description=Autotube egress gateway ($SLUG)
After=docker.service network-online.target
Requires=docker.service

[Service]
Restart=always
RestartSec=10
TimeoutStopSec=30
ExecStartPre=-/usr/bin/docker rm -f egress-$SLUG
ExecStart=/usr/bin/docker run --rm --name egress-$SLUG --user 1000:1000 --shm-size=1g \\
  $RESOURCE_ARGS \\
  -p $BIND_IP:$AGENT_PORT:9101 -p 127.0.0.1:$VNC_PORT:5900 \\
  -v $DIR:/data -v $SHARED_DIR:/shared \\
  -e TZ=Europe/Madrid -e SLUG=$SLUG -e GOOGLE_ACCOUNT=$GOOGLE_ACCOUNT \\
  $PROXY_ENV \\
  $IMAGE
ExecStop=/usr/bin/docker stop -t 20 egress-$SLUG

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "egress-$SLUG.service"
systemctl restart "egress-$SLUG.service"
sleep 4

CHECK_HOST="$BIND_IP"
[ "$CHECK_HOST" = "0.0.0.0" ] && CHECK_HOST="127.0.0.1"
echo ""
echo "✅ Gateway '$SLUG' instalado y arrancado."
echo "   Agente:  http://$BIND_IP:$AGENT_PORT  (token en el snippet de abajo)"
echo "   IP esperada: $EXPECTED_IP"
echo "   Datos:   $DIR"
echo ""
echo "── Copia esta entrada en config/egress_agents.json del servidor principal ──"
cat <<EOF
  "$SLUG": {
    "url": "http://$BIND_IP:$AGENT_PORT",
    "token": "$AGENT_TOKEN",
    "expected_ip": "$EXPECTED_IP",
    "egress_label": "$EGRESS_LABEL",
    "group": "$EGRESS_GROUP",
    "google_account": "$GOOGLE_ACCOUNT"
  }
EOF
echo ""
echo "── TightVNC (desde tu máquina; túnel SSH) ──"
echo "   ssh -L $VNC_PORT:127.0.0.1:$VNC_PORT root@$(hostname -I | awk '{print $1}')"
echo "   TightVNC Viewer → localhost:$VNC_PORT   (password: $VNC_PASS)"
echo "   Dentro del escritorio: /app/deploy/egress-node/navegador.sh"
echo ""
echo "── Comprobación local ──"
echo "   curl -s http://$CHECK_HOST:$AGENT_PORT/ping"
echo "   curl -s http://$CHECK_HOST:$AGENT_PORT/healthz"
