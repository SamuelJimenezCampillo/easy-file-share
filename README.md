# Easy file share

Compartir archivos grandes con un amigo sin cuentas ni instalaciones: un contenedor con dos
páginas, **subir** (reanudable, por trozos) y **descargar** (listado de una carpeta compartida).
Se enciende solo cuando hay algo que compartir y avisa por Telegram cuando una subida o una
descarga termina, así sabes cuándo apagarlo.

![Portada](docs/portada.png)

## Qué hace

- **Subir**: arrastrar y soltar, con progreso, velocidad y tiempo restante, pausa y reanudación
  exacta si se corta la conexión, sin límite de tamaño (salvo la red de seguridad de espacio
  libre) y sin sobrescribir archivos. Las subidas a medias caducan y se borran a las 24 h sin
  actividad (`PARTIAL_TTL_H`); los `.part` huérfanos (sin ficha) se borran siempre, y al parar el
  contenedor se borran todas las pendientes (`WIPE_PARTIALS_ON_STOP=0` para conservarlas; también
  se cambia desde Telegram con `/parciales`, que guarda la preferencia en `data/config.json`).
- **Descargar**: lista los archivos de una carpeta montada en solo lectura, con casillas para
  elegir varios. Soporta reanudación por rangos HTTP (`Accept-Ranges`).
- **Avisos**: mensaje de Telegram al terminar cada subida y cada descarga.
- **Credenciales aleatorias**: al primer arranque se generan usuario y contraseña aleatorios, se
  guardan en `data/creds.json` (600) (contraseña de 16 caracteres, con letras, números y símbolos
  como . ? ¿ ! * + _ -). La contraseña no se imprime en el log (solo el usuario): se consulta con
  `/credenciales` por Telegram, en el panel `/admin` si está encendido, o en `data/creds.json`.
- **Control por Telegram**: bot propio que responde a `/credenciales` (verlas), `/cambiar`
  (botones: nombre de usuario, contraseña, ambos aleatorios, cerrar) y, para ponerlas a mano,
  `/usuario <nombre>` y `/password <contraseña>`. Al cambiarlas se cierran las sesiones abiertas.
- **Panel de administración web (opcional)**: en `/admin`, con login propio, lo mismo que el bot
  de Telegram (ver y cambiar credenciales a mano o aleatorias, y `/parciales`), por si no quieres
  usar Telegram. Apagado por defecto: se enciende en el docker compose con
  `ADMIN_PANEL_ENABLED=1` y solo entonces hacen falta `ADMIN_USERNAME` y `ADMIN_PASSWORD`.
- **Login**: página propia (`/login`), sesión por cookie HttpOnly (Secure si hay HTTPS, 30 días,
  sobrevive reinicios) y enlace para salir. La API acepta también Basic Auth para scripts.
- **Seguro por defecto**: todo protegido salvo `/healthz` y `/login` (y `/admin` solo existe si
  se enciende), límite de intentos por
  IP, nombres saneados, descargas atrapadas dentro de la carpeta compartida, contenedor `read_only`
  sin capacidades ni socket de Docker, publicado solo en `127.0.0.1`.
- **Sin dependencias**: Python de la biblioteca estándar y HTML/CSS/JS sin librerías.

## Cómo se usa

### 1. Entrar

![Login](docs/login.png)

Cada quien recibe un usuario y una contraseña. Tras 10 intentos fallidos en 5 minutos desde la
misma IP, esa IP queda bloqueada temporalmente (`429`, o la página de login con el aviso).

### 2. Elegir qué hacer

![Portada](docs/portada.png)

### 3. Subir

La página de subida empieza vacía; se arrastra el archivo (o se pulsa para elegirlo):

![Subir](docs/subir.png)

Mientras sube se ve el porcentaje, cuánto falta y a qué velocidad va:

![Subiendo](docs/subiendo.png)

Se pueden elegir **varios archivos**: se suben de 3 en 3. Los que esperan muestran «En cola (n.º)»;
cada uno se puede pausar (deja su hueco libre) o quitar de la cola, y los botones de arriba
«Pausar todas», «Reanudar todas» y «Cancelar cola» actúan sobre toda la lista. Reanudar devuelve el
archivo al principio de la cola. Un archivo que falla libera su hueco y no para al resto.

Se puede **pausar** y continuar más tarde, incluso después de cerrar el navegador o reiniciar el
contenedor: el navegador identifica el archivo (nombre, tamaño y fecha de modificación) y el
servidor sigue desde el último byte confirmado.

![Pausa](docs/pausa.png)

Al terminar, el archivo queda en el NAS con su nombre (si ya existía uno igual, se guarda con un
nombre único, nunca se sobrescribe) y se avisa por Telegram:

![Subida completada](docs/subida-completada.png)

Cancelar una subida pide confirmación porque borra del NAS lo ya enviado:

![Cancelar](docs/cancelar.png)

### 4. Descargar

Los archivos que dejes en la carpeta compartida aparecen aquí; se pueden marcar varios y bajar a
la vez, y el navegador reanuda si se corta:

![Descargar](docs/descargar.png)

![Descargar selección](docs/descargar-seleccion.png)

## Puesta en marcha

```bash
cp .env.example .env          # rellena rutas, UID/GID, Telegram (opcional)
cp docker-compose.example.yml docker-compose.yml
docker compose pull           # baja la imagen publicada (ghcr.io)
docker compose up -d

# encender / apagar a demanda
docker compose up -d
docker compose stop
```

- Dirección: la que apuntes al proxy inverso (`reverse-proxy.example.conf`, con HTTPS y
  `TRUST_PROXY=1`). Sin proxy, escucha solo en `127.0.0.1:8095` y puedes entrar por un túnel SSH.
- Lo que se comparte para descargar se deja en la carpeta `SHARE_PATH` (se monta en solo lectura).
- Lo que suben cae en `UPLOAD_PATH`.
- Al parar el contenedor, el proxy devuelve una página de "servicio desactivado" en vez de un error.
  Con `restart: unless-stopped`, un reinicio del servidor no lo vuelve a encender.
- Versión y salud: `curl http://127.0.0.1:8095/healthz` responde `ok 1.3.1` sin pedir credenciales.
  El historial de cambios está en [CHANGELOG.md](CHANGELOG.md).

### Imagen publicada y actualización automática

Cada versión (tag `vX.Y.Z`) publica la imagen en GitHub Container Registry para `amd64` y `arm64`:

```bash
docker pull ghcr.io/samueljimenezcampillo/easy-file-share:latest
```

`docker-compose.example.yml` usa `:latest` por defecto; para quedarte en una versión concreta,
`TAG=1.3.1 docker compose up -d`. La imagen lleva las etiquetas OCI estándar (`version`,
`revision`, `created`, `source`…), así que Watchtower, Diun, Portainer o Docker Desktop ven qué
versión tienes y si hay otra.

Con **docker-controller-bot**, activa las actualizaciones automáticas de `easy-file-share`
(«Actualizaciones → Auto» en el contenedor): según su intervalo configurado comprueba el
registro y, cuando `:latest` cambia, baja la imagen y recrea el contenedor con los mismos volúmenes.
a medias sobreviven. A mano es `docker compose pull && docker compose up -d`.

Para construirla desde el código en vez de bajarla, añade `build: .` al compose y usa
`docker compose up -d --build`.

### Variables de entorno

| Variable | Por defecto | Para qué |
|---|---|---|
| `PUID` / `PGID` | `1000` | Usuario/grupo del host dueño de los ficheros (`id -u` / `id -g`) |
| `UPLOAD_PATH` | — | Carpeta del host donde caen las subidas (montada en `/destino`) |
| `SHARE_PATH` | — | Carpeta del host que se ofrece para descargar (montada en `/compartir`, solo lectura) |
| `TAG` | `latest` | Etiqueta de la imagen de GHCR (`1.3.1` para fijar una versión) |
| `MAX_FILE_GB` | `0` | Tamaño máximo de archivo; `0` = sin límite (`413` si se pasa) |
| `CHUNK_MAX_MB` | `32` | Tamaño máximo de un trozo (`PATCH`); la web manda trozos de 8 MB |
| `MIN_FREE_GB` | `100` | Espacio libre que se respeta siempre en el disco de subidas (`507` si no cabe) |
| `PARTIAL_TTL_H` | `24` | Horas sin actividad tras las que se borra una subida a medias |
| `WIPE_PARTIALS_ON_STOP` | `1` | `0` conserva las subidas a medias al parar el contenedor |
| `MAX_CONNS` | `64` | Conexiones atendidas a la vez; al llenarse, `503` inmediato |
| `MAX_CONNS_IP` | `16` | Cupo de conexiones simultáneas por IP; espera de cabeceras de 30 s (slowloris) |
| `TRUST_PROXY` | `0` | `1` si hay proxy delante: se cree `X-Forwarded-For`/`X-Forwarded-Proto` |
| `WEB_BASIC_AUTH` | `1` | `0` desactiva `Authorization: Basic` (la web con formulario y cookie sigue) |
| `ADMIN_PANEL_ENABLED` | `0` | `1` enciende el panel de administración web en `/admin`; con `0` la ruta no existe |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | — | Usuario y contraseña del panel `/admin`. Solo obligatorios si `ADMIN_PANEL_ENABLED=1` (si faltan, no arranca); quedan en claro en tu `.env`/compose, trátalos como un secreto y usa una contraseña distinta de la web |
| `TG_TOKEN` | — | Único bot de Telegram: avisos de subida/descarga y comandos de credenciales. El chat queda registrado cuando recibe `/start` en privado |
| `PUBLIC_URL` | — | Dirección que se muestra junto a las credenciales en Telegram |
| `PORT` / `TMP_DIR` / `DATA_DIR` | `8080` / `UPLOAD_PATH/.entrada-tmp` / `/data` | Solo si se ejecuta fuera de Docker; el compose ya los fija |

`TRUST_PROXY=1` solo debe ponerse si el puerto del contenedor no es accesible directamente: si no,
cualquiera podría falsear su IP con `X-Forwarded-For`.

## Panel de administración web (`/admin`)

Alternativa al bot de Telegram para quien no quiera usarlo. Está **apagado por defecto** y se
configura en el docker compose (o en `.env`, que el compose pasa al contenedor):

```yaml
environment:
  ADMIN_PANEL_ENABLED: "1"
  ADMIN_USERNAME: "tu-usuario-admin"
  ADMIN_PASSWORD: "una-contraseña-larga-y-distinta"
```

- Con `ADMIN_PANEL_ENABLED=0` (o sin ponerlo), `/admin` responde `404` y no hace falta rellenar
  usuario ni contraseña. Con `1`, ambos son obligatorios: si falta alguno, el contenedor no
  arranca y el log dice qué falta, sin imprimir ningún valor.
- El login del panel es independiente del acceso web: sesión propia (cookie `HttpOnly`,
  `SameSite=Strict`, `Secure` si hay HTTPS, 12 h, solo en memoria: reiniciar cierra el panel),
  límite de intentos por IP y token CSRF en cada acción.
- Desde el panel se hace lo mismo que con el bot: ver las credenciales web (`/credenciales`),
  generar usuario, contraseña o ambos aleatorios (`/cambiar`), ponerlos a mano con las mismas
  reglas (`/usuario`, `/password`) y decidir qué pasa con las subidas a medias al parar
  (`/parciales`). Al cambiar credenciales se cierran las sesiones web y las subidas reanudables
  anteriores se invalidan, igual que desde Telegram.
- Lo único que no se puede hacer desde el panel es registrar el chat de Telegram con `/start`:
  eso demuestra qué chat es el tuyo y solo puede hacerse desde Telegram. El panel sí muestra si
  Telegram está configurado y si el chat ya está registrado.
- La contraseña del panel queda en claro en tu `.env`/docker compose: protege ese fichero y no
  reutilices la contraseña del acceso web.

## Control por Telegram

Un solo bot con `TG_TOKEN` hace avisos y comandos. El primer chat personal (`private`) que le
mande `/start` queda registrado en `data/config.json` y pasa a ser el destino de los avisos y el
único chat autorizado; un mensaje suelto no lo reclama, en grupos no contesta y lo reenviado se ignora.
Al cambiar credenciales se cierran las sesiones y se invalidan las subidas reanudables anteriores
(van atadas a la credencial).

| Comando | Qué hace |
|---|---|
| `/credenciales` | Muestra usuario y contraseña actuales |
| `/cambiar` | Menú con botones: usuario, contraseña, ambos aleatorios, cerrar |
| `/usuario <nombre>` | Pone el usuario a mano (3-32: letras, números, `. _ -`) |
| `/password <contraseña>` | Pone la contraseña a mano (8-64, sin espacios) |
| `/parciales` | Decide si al parar el contenedor se borran o conservan las subidas a medias |

Telegram entrega los mensajes de un bot a una sola instancia: no reutilices este `TG_TOKEN` en
otra aplicación que haga `getUpdates` (si lo haces, en el log aparece `409` y el bot deja de
mandar `/start`). Hasta que el bot no recibe el primer `/start` no sabe a qué chat enviar
los avisos; en ese momento lo registra y lo muestra en el log.

## Qué pasa por dentro

| Ruta | Qué hace |
|---|---|
| `GET /login` · `POST /login` · `GET /logout` | Página de acceso, validación y cierre de sesión |
| `GET /` | Portada con las dos opciones |
| `GET /subir` · `GET /descargar` | Páginas de subida y descarga |
| `GET /api/me` | Límites de la sesión: `max_chunk`, `max_file`, `min_free` |
| `POST /api/init` | Abre una subida (o devuelve el offset de una ya empezada con la misma huella) |
| `PATCH /api/upload/<id>` + `X-Upload-Offset` | Añade un trozo; al completar, guarda con nombre único |
| `DELETE /api/file?name=<nombre>` | Borra una subida terminada (nunca si está en curso) |
| `GET /api/files` | Lista de archivos compartidos |
| `GET /api/download?f=<ruta>` | Descarga (200 o 206 por rango; un solo rango, multi se sirve entero) |
| `GET /admin` | Panel de administración (solo si `ADMIN_PANEL_ENABLED=1`; si no, `404`) |
| `POST /admin/api/login` · `POST /admin/api/logout` | Login y cierre de sesión del panel |
| `GET /admin/api/state` · `POST /admin/api/action` | Estado y acciones del panel (credenciales y parciales; CSRF) |
| `GET /healthz` | Salud, sin autenticación (`ok 1.3.1`) |
| `HEAD` en cualquier ruta | Como `GET` pero sin cuerpo |

El flujo de una subida es: `POST /api/init` con `{name, size, fingerprint}` → respuesta con `id`
y `offset` (si ya había una igual a medias, ese `offset` es por dónde seguir) → repetir
`PATCH /api/upload/<id>` con `X-Upload-Offset` y el trozo en el cuerpo hasta completar → `200`
con `{ok, id, offset, done, filename, name}` (si `done` es `true`, el archivo ya está en el NAS).
El servidor escribe en `UPLOAD_PATH/.entrada-tmp/<id>.part` y al terminar renombra dentro de la
misma carpeta (operación atómica; si `UPLOAD_PATH` y `DATA_DIR` están en discos distintos, copia).

```bash
# API con Basic Auth (scripts); guarda la cookie si prefieres el formulario
A="amistad-2022:CONTRASEÑA"
curl -u "$A" http://127.0.0.1:8095/api/files
ID=$(curl -s -u "$A" -H 'Content-Type: application/json' \
  -d '{"name":"foto.jpg","size":3,"fingerprint":"abc"}' \
  http://127.0.0.1:8095/api/init | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
printf 'hol' | curl -s -u "$A" -X PATCH -H "X-Upload-Offset: 0" --data-binary @- \
  "http://127.0.0.1:8095/api/upload/$ID" -o /dev/null -w '%{http_code}\n'
```

Las sesiones se guardan en `data/sessions.json` (600) para que un reinicio del contenedor no
cierre la sesión a quien ya entró; caducan tras 30 días completos aunque se sigan usando y van
atadas a la huella de las credenciales: si cambian, las guardadas dejan de valer (además de
borrarse de memoria). Las credenciales viven en `data/creds.json` (600) en claro a propósito: el
bot las muestra con `/credenciales` y la autenticación básica necesita compararlas, así que ese
fichero (y sus copias) debe tratarse como un secreto.

Los temporales van dentro de la carpeta de subidas (`.entrada-tmp`) para que el rename final no
cruce sistemas de ficheros.

## Operación

- **Datos** (volumen `./data`): `creds.json`, `sessions.json`, `config.json` (preferencias del
  bot), `meta/*.json` (fichas de subidas a medias) y los registros `uploads.jsonl` /
  `downloads.jsonl` (hora, nombre, tamaño, IP). Todo son ficheros de texto plano con permisos
  `0600`; los registros sirven para saber quién bajó qué.
- **Copia de seguridad**: basta con copiar `./data` y las carpetas compartidas. Al restaurar en
  otra máquina puedes copiar también las credenciales sin que se regeneren.
- **Actualizar**: automático con docker-controller-bot (ver arriba) o, a mano,
  `docker compose pull && docker compose up -d`. Las sesiones y las subidas a medias
  sobreviven; las fichas antiguas sin huella de credencial se adoptan para poder reanudarlas.
- **Apagar**: `docker compose stop` (o `down`). Primero cierra el puerto (las peticiones nuevas
  reciben `503`), deja terminar hasta 8 s lo que está en curso y luego borra los parciales si así
  está configurado.
- **Registros**: `docker compose logs -f` (arranque, credenciales, errores) y los dos `.jsonl`.

## Seguridad

- Cabeceras en todas las respuestas: `Content-Security-Policy` (sin scripts externos), `nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, `Permissions-Policy` sin cámara/micro/
  geolocalización y `Cache-Control: no-store` en lo dinámico.
- Contraseñas comparadas en tiempo constante; sesiones con caducidad deslizante y absoluta de 30
  días; `/logout` exige `Origin`/`Referer` del mismo host.
- Tope de intentos por IP (10 fallos en 5 minutos), de conexiones totales y por IP, y de tamaño de
  cabeceras; un cuerpo inesperado o `Transfer-Encoding` corta la conexión.
- Los nombres se sanean y nunca se sobrescribe un archivo; las rutas de descarga no pueden salir
  de `SHARE_PATH` (se normalizan y se comprueba que el destino resuelto siga dentro).
- Contenedor `read_only`, `cap_drop: ALL`, `no-new-privileges`, sin socket de Docker, y el puerto
  solo en `127.0.0.1` para que lo publique el proxy con TLS.

## Solución de problemas

- **No sé la contraseña**: pídela por Telegram con `/credenciales`, mírala en el panel `/admin`
  si está encendido (o mira `data/creds.json`).
- **Quiero cambiar el chat registrado**: con el contenedor parado, borra la clave `tg_chat` de
  `data/config.json` (o el fichero si solo tiene eso), arranca y manda `/start` al bot desde el chat
  nuevo. Solo el primer chat privado que manda `/start` queda registrado.
- **No llegan los avisos**: revisa `TG_TOKEN`; hasta que el bot no recibe un mensaje privado no
  conoce el chat (queda en `data/config.json` con la clave `tg_chat`). Si en el log aparece `409`,
  el mismo bot lo está leyendo otra aplicación. Errores internos se notifican una vez cada 5 min.
- **`507` al empezar**: `MIN_FREE_GB` está reservando espacio (o el disco está lleno). Bájalo o
  libera espacio.
- **Se queda en `503`**: se alcanzó `MAX_CONNS`/`MAX_CONNS_IP` o el contenedor está parándose.
- **No veo los archivos que esperaba**: tienen que estar en `SHARE_PATH` (no en `UPLOAD_PATH`) y
  el contenedor los ve en solo lectura; revisa permisos (`PUID`/`PGID`).
- **El proxy no envía la IP real**: pon `TRUST_PROXY=1` y asegúrate de que el proxy manda
  `X-Forwarded-For` y `X-Forwarded-Proto`.
- **La subida se corta y no reanuda**: debe ser el mismo archivo (mismo nombre, tamaño y fecha de
  modificación; si se edita o se copia cambia la fecha);
  si las credenciales cambiaron, las subidas anteriores dejan de reanudarse a propósito.

## Desarrollo

Sin dependencias externas: `python3 app.py` con `DEST_DIR`, `DATA_DIR`, `SHARE_DIR` y `PORT`
apuntando a carpetas de prueba. El código está en `app.py` (servidor y bot) y `static/`
(HTML/CSS/JS); la página de cortesía para el proxy, en `static/buzon-apagado.html`.
Pruebas del panel: `python3 -m unittest discover -s tests -v`.

## Licencia

MIT
