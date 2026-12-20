# Proxy SOCKS5 residencial del hotel (cerraduras) — `autotube-proxy-hotel`

Proxy de salida con **IP residencial española** para la creación y operación de
canales nuevos. Reutiliza el nodo Ubuntu del hotel de cerraduras
(`lock@cerraduras`, sin IP pública) a través del **túnel SSH inverso que ya
existe** hacia este VPS (`liveyourdre2`, `127.0.0.1:2222`). No se instala nada
en el hotel ni se toca su firewall, docker, Zigbee2MQTT ni Mosquitto.

| Dato | Valor |
|---|---|
| IP de salida | `2.136.194.192` (Valencia, ES, AS3352 Telefónica) |
| Escucha | `127.0.0.1:1080` y `100.76.30.118:1080` (solo tailnet, nunca pública) |
| Servicio systemd | `autotube-proxy-hotel.service` (`Restart=always`) |
| Clave SSH | `/root/.ssh/id_ed25519_autotube_proxy` (dedicada y restringida) |
| Ancho de banda | ~25 Mbps (tope real del túnel hotel→VPS, compartido con la red del hotel) |
| Dependencia | Si cae el túnel del hotel (`zigbee-reverse-tunnel`), el proxy cae y **no hay fallback** |

## Uso

```bash
# curl / tools con SOCKS5 (DNS también por el proxy)
curl --socks5-hostname 127.0.0.1:1080 https://api.ipify.org     # -> 2.136.194.192

# variable estándar para procesos que soportan socks5h
export ALL_PROXY=socks5h://127.0.0.1:1080
```

Autotube ya tiene `PROXY_TYPE=socks5 PROXY_HOST=127.0.0.1 PROXY_PORT=1080` en
`config/settings.py`, pero ese interruptor global (`PROXY_ENABLED`) afecta
también a los canales legacy; **no activarlo** para los canales legacy.

**Canales nuevos (canal6-9):** los gateways del nodo `vps649560` usan este proxy
como `upstream_proxy` (`socks5h://100.76.30.118:1080`): todo su tráfico (API,
yt-dlp, Playwright y navegador VNC) sale por `2.136.194.192`. El agente exporta
`HTTP(S)_PROXY`/`PROXY_*` al arrancar y `expected_ip` de cada canal es la IP
del hotel. Si el proxy cae, los gateways quedan fail-closed (no caen a la IP
del datacenter).

## Instalación (hecha en liveyourdre2)

```bash
# 1) clave dedicada (sin passphrase, la usa systemd)
ssh-keygen -t ed25519 -N "" -C "autotube-proxy-hotel" -f /root/.ssh/id_ed25519_autotube_proxy

# 2) alta en el hotel: clave restringida a SOLO forwarding, sin shell
PUB=$(cat /root/.ssh/id_ed25519_autotube_proxy.pub)
ssh -i /root/.ssh/id_ed25519_cerraduras -p 2222 lock@127.0.0.1 \
  "printf '%s\n' 'restrict,port-forwarding,command=\"/bin/false\" $PUB' >> ~/.ssh/authorized_keys"

# 3) instalar y arrancar el servicio en el VPS
bash deploy/hotel-proxy/install.sh
```

La clave del proxy **no permite shell** en el hotel: solo túneles de reenvío.
El acceso administrativo existente (`id_ed25519_cerraduras`) no se modifica.

## Operación

```bash
systemctl status autotube-proxy-hotel
journalctl -u autotube-proxy-hotel -n 50 --no-pager
bash deploy/hotel-proxy/verify.sh
```

## Límites y riesgos

- **Tope ~25 Mbps** en el tramo hotel→VPS (medido). No hace falta shaping: el
  propio túnel limita. No satura la línea del hotel (58/27 MB/s medidas).
- **Hubo que descartar `trickle`**: su shaping en espacio de usuario degradaba
  SSH a ~0,4 MB/s y provocaba errores 502.
- Una sola IP para todos los canales que lo usen: Google puede correlacionarlos.
  Asignar como máximo un grupo de cuentas por IP.
- Si se necesita cortar el acceso: `systemctl stop autotube-proxy-hotel` y
  quitar la línea `autotube-proxy-hotel` de `~/.ssh/authorized_keys` del hotel
  (hay copias `authorized_keys.bak.*`).
