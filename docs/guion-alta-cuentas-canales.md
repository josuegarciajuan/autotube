# Guion de alta: 2 cuentas Google + 4 canales de YouTube

> **Uso**: seguir los pasos en el mismo orden para cada cuenta y cada canal.
> Un canal = un gateway = un perfil de navegador = un proyecto GCP = un token.
> Nunca improvisar ni saltarse pasos: la identidad de salida de una cuenta se
> fija el día que se crea y no se puede cambiar después sin riesgo.

## Reparto

| Cuenta Google | Canales | Gateway (contenedor) | VNC (túnel) | Perfil de navegador |
|---|---|---|---|---|
| `cuenta-A` (SIM 1) | canal6, canal7 | `egress-canal6` :9106 / `egress-canal7` :9107 | 5956 / 5957 | `cuenta-A_browser_profile` |
| `cuenta-B` (SIM 2) | canal8, canal9 | `egress-canal8` :9108 / `egress-canal9` :9109 | 5958 / 5959 | `cuenta-B_browser_profile` |

- Nodo: `vps649560` (IP de salida **151.80.142.93**, tailnet `100.90.30.60`).
- Cada canal tiene su propio contenedor y su propio perfil: el segundo canal de
  la misma cuenta se crea desde el navegador de SU contenedor, no del otro.
- **Nunca** abrir dos navegadores a la vez en el nodo: el turno de Chromium es
  único (`/opt/autotube-egress/_shared/chromium.lock`).

## ⛔ Estado (2 dic 2026): alta PARADA — la IP del nodo no sirve para crear cuentas

Primer intento real con `cuenta-A` desde el Chromium de `egress-canal6`: **la
cuenta NO se creó**. Google exige verificación por teléfono y rechaza el número;
la única alternativa que ofrece es escanear un QR con un móvil con cuenta Google.
No se escaneó (vincularía la cuenta nueva con las cuentas del operador).

**Causa raíz: la IP de salida es de datacenter (OVH, Roubaix, Francia).**

Evidencias recogidas en el intento:

1. El campo "Dirección de correo o número de teléfono" **no tiene selector de
   país**: Google deduce el país por la IP. Al teclear los 9 dígitos nacionales
   los interpretó como número **francés** y guardó `06 85 79 64 41`
   (`+33 685796441`, con el 0 de tronco francés). El SMS se envió a un número
   francés inexistente: nunca llega.
2. Al anteponer `34`, `+34` o `0034` el propio campo responde
   **"No se puede utilizar este número de teléfono para la verificación"**: la
   cuenta se está creando con país Francia (por IP) y el número español no
   encaja.
3. Sin teléfono, el enlace "¿No tienes una dirección de correo o un número de
   teléfono?" deja continuar, pero el flujo termina pidiendo el **QR**.
4. El alta ofrece además la variante "usar una dirección de correo existente";
   si se elige, Google envía un correo de confirmación a una dirección que puede
   no existir. **Nunca usar un correo que no controlemos como identificador ni
   como recuperación.**

**Conclusión operativa:** no repetir el alta desde el nodo. Un alta creada desde
una IP de datacenter no solo falla en el registro: si se consiguiera, el canal
quedaría marcado y las subidas desde esa IP son el escenario que ya produjo los
strikes de agosto de 2026.

**Requisito nuevo (bloqueante):** el alta debe salir por **IP residencial
española**. Camino previsto: túnel SOCKS del nodo a `oficina`
(`93.176.170.12`, residencial) y Chromium del contenedor con
`--proxy-server=socks5://<host>:1080`, de modo que el perfil y el contenedor
sigan en el nodo pero Google vea la IP española. `oficina` no tiene
`openssh-server` instalado (solo Tailscale SSH, que no permite túneles): hay que
instalarlo antes de retomar.

Pendiente de decidir al retomar: si la **operación** del canal (subidas) también
debe salir por IP residencial. Es lo recomendable por confianza de YouTube;
implica que el equipo de salida esté encendido o un proxy residencial estable.

## 0. Antes de tocar nada (una vez por sesión)

1. Abrir el túnel SSH al nodo (en tu máquina):
   ```sh
   ssh -L 5956:127.0.0.1:5956 -L 5957:127.0.0.1:5957 \
       -L 5958:127.0.0.1:5958 -L 5959:127.0.0.1:5959 root@100.90.30.60
   ```
2. Conectar el visor VNC a `localhost:XXXX` (5956 = canal6, 5957 = canal7,
   5958 = canal8, 5959 = canal9) con la contraseña VNC del gateway.
3. En el escritorio del contenedor, abrir el navegador con el lanzador oficial
   (si no está abierto ya) en español y, si se usa proxy residencial, con
   `EGRESS_PROXY_SERVER`:
   ```sh
   docker exec -u 1000 -e DISPLAY=:10 -e HOME=/data/home \
     -e LANG=es_ES.UTF-8 -e LANGUAGE=es \
     -e GOOGLE_ACCOUNT=cuenta-A -e SLUG=canal6 \
     -e EGRESS_PROXY_SERVER=socks5://172.17.0.1:1080 \
     egress-canal6 nohup sh /app/deploy/egress-node/navegador.sh \
     --lang=es-ES --accept-lang=es-ES,es --start-maximized \
     "https://accounts.google.com/signup?gl=ES&hl=es" >/tmp/chrome.log 2>&1 &
   ```
   Sin `--lang`/`--accept-lang` la interfaz de Google sale en inglés aunque el
   escritorio esté en español.
4. **Comprobar la IP de salida antes de escribir ningún dato**: abrir
   `https://api.ipify.org`. Debe devolver una **IP residencial española**
   (con proxy: `93.176.170.12`). Si devuelve `151.80.142.93` (OVH Francia,
   datacenter) **PARAR**: el alta fallará en la verificación por teléfono.

## 1. Crear la cuenta Google (por cuenta, una sola vez)

Cuenta `cuenta-A` desde el navegador de `canal6`; `cuenta-B` desde `canal8`.

1. `accounts.google.com` → *Crear cuenta* → *Para uso personal*.
2. Datos reales y coherentes (nombre y apellidos normales, fecha de nacimiento
   de adulto). Idioma y zona horaria ya vienen en `es-ES` / `Europe/Madrid`.
3. Verificar con la SIM asignada. **No** cambiar de red, ni de ventana, ni de
   país durante el proceso.
4. Guardar en el gestor de contraseñas: correo, contraseña, teléfono de
   recuperación y respuestas. Anotar la fecha de creación.
5. Dejar la cuenta creada y con la sesión iniciada en ese navegador.
6. **Esperar** antes de crear la segunda cuenta: no crear las dos el mismo día
   ni desde la misma franja horaria.

## 2. Crear el canal de YouTube (por canal)

Repetir para canal6, canal7, canal8 y canal9 (cada uno en su contenedor).

1. Con la sesión de la cuenta iniciada, ir a `youtube.com`.
2. *Crear un canal* → nombre del canal según el estudio de mercado.
   - Conservar el handle propuesto o fijar uno acorde al nicho.
3. Subir avatar y banner (están en `output/thumbnails/<slug>/`), rellenar la
   descripción del canal (`CHANNEL_ABOUT_SECTION` de su config).
4. En YouTube Studio → *Personalización* → país e idioma del canal.
5. Si la cuenta ya tenía un canal y hay que crear el segundo: menú de cuenta →
   *Cambiar de cuenta* → *Crear un canal*. **Cada canal se crea desde el
   navegador del contenedor que le corresponde.**

## 3. Proyecto GCP + OAuth (uno por canal)

1. `console.cloud.google.com` con la misma cuenta.
2. Crear proyecto nuevo. Nombre: `autotube-<slug>`.
3. *APIs y servicios* → habilitar:
   - `YouTube Data API v3`
   - `YouTube Analytics API`
4. *Pantalla de consentimiento OAuth*: tipo **Externo**, nombre de la app
   `autotube-<slug>`, correo de asistencia, y **añadir la propia cuenta como
   usuario de prueba**.
5. *Credenciales* → *Crear credenciales* → *ID de cliente OAuth* → aplicación
   de tipo **Escritorio**. Descargar el JSON.
6. Copiar el JSON al nodo:
   ```sh
   scp client_secret_<slug>.json root@100.90.30.60:/opt/autotube-egress/<slug>/client_secret_<slug>.json
   ssh root@100.90.30.60 'chown 1000:1000 /opt/autotube-egress/<slug>/client_secret_<slug>.json && chmod 600 /opt/autotube-egress/<slug>/client_secret_<slug>.json'
   ```
   Ruta que espera el agente: `/data/client_secret_<slug>.json`
   (→ host `/opt/autotube-egress/<slug>/client_secret_<slug>.json`).

## 4. Token OAuth del canal (por canal)

Desde el panel de autotube (`/api/channels/{id}/auth-start` y `auth-code`) o con
el agente. El token queda **solo** en el nodo (`/data/tokens/<slug>.pickle`).

1. `POST /api/channels/<id>/auth-start` → devuelve la URL de consentimiento.
2. Abrirla en el navegador del contenedor con la sesión de la cuenta correcta y
   **elegir el canal** que corresponde a ese proyecto/token.
3. Pegar el código en `POST /api/channels/<id>/auth-code`.
4. Verificar: `GET /api/channels/<id>/auth-status` → autenticado, y
   `python3 scripts/verify_egress.py --slug <slug>` sin errores.

## 5. Dejar el canal listo para operar

1. YouTube Studio: comprobar que se puede entrar y que el canal correcto está
   seleccionado (esquina superior).
2. Verificar el ciclo completo desde el servidor:
   ```sh
   python3 scripts/verify_egress.py --slug <slug> --deep
   ```
   Debe confirmar: IP 151.80.142.93 = `expected_ip`, navegador sin fugas WebRTC,
   `get_channel_info` correcto y **sin credenciales locales** de ese canal en el
   servidor principal.
3. Cerrar el navegador del contenedor y desconectar el VNC.
4. Activar el canal en el panel (`active=1`) con cadencia baja los primeros días.

## 6. Checklist por canal

- [ ] Cuenta Google creada y verificada con su SIM (2 cuentas en total).
- [ ] Canal de YouTube creado con nombre, handle, avatar, banner y descripción.
- [ ] Proyecto GCP propio con Data API + Analytics habilitadas.
- [ ] `client_secret_<slug>.json` solo en el nodo.
- [ ] Token OAuth del canal emitido y guardado solo en el nodo.
- [ ] `verify_egress --deep` en verde.
- [ ] Sin credenciales ni perfiles de ese canal en el servidor principal.
- [ ] Navegador cerrado y VNC desconectado.
- [ ] Canal activado con pacing bajo.

## Reglas duras (no negociables)

1. **Una cuenta = una SIM = una salida.** Nunca crear dos cuentas el mismo día.
2. **Un canal = un proyecto GCP = un token.** Compartir proyecto agota la cuota
   (1.600 unidades por subida sobre 10.000 diarias).
3. **Nunca** iniciar sesión de un canal nuevo desde el servidor principal ni
   desde el navegador de otro contenedor.
4. **Nunca** dos navegadores a la vez en el nodo.
5. Si algo falla a mitad (captcha, verificación, cierre de sesión): parar, avisar
   y repetir el paso. No improvisar con datos falsos ni cambiar de IP.
6. El `client_secret`, el token y el perfil **solo** viven en el nodo, dentro de
   `/opt/autotube-egress/<slug>/`.
7. **Comprobar la IP antes de escribir nada.** Un alta hecha desde IP de
   datacenter se rechaza o queda marcada. Verificar en `api.ipify.org` que la
   salida es residencial española; si no, parar.
8. **El teléfono se intenta una sola vez al día.** Tras 2-3 rechazos Google
   bloquea el número entre 24 y 72 h; insistir solo alarga el bloqueo.
9. **Nunca escanear el QR del alta con el móvil del operador.** El QR se
   completa con un móvil con sesión de Google y eso vincula la cuenta nueva con
   las existentes, que es justo lo que este proyecto evita.
10. **Nunca usar un correo que no controlemos** como identificador de la cuenta
    ni como correo de recuperación.
